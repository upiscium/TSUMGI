"""Real-hardware audio verification harness (scratch stack, 127.0.0.1 only, in-memory Control).

Real parts: Worker daemon (real preflights), manifests, managed runtimes, owned child processes,
Gateway routers, spool channels. Not real: PostgreSQL (in-memory repository), uvicorn health
server (stubbed like the repo tests), network transport (ASGI).
Phases:  tts   - VOICEVOX CPU only, writes clips
         stt   - faster-whisper-ja on the GPU, transcribes the clips (+ optional extras)
Only sizes, statuses, timings and error codes are written to the result file, never text.
"""
from __future__ import annotations

import asyncio, hashlib, json, os, struct, sys, time, audioop, wave, io, subprocess, threading, resource
from dataclasses import asdict
from pathlib import Path

import httpx

from tsumgi.audio import ArtifactSpool
from tsumgi.audio.input_channel import AudioInputChannel
from tsumgi.audio.output_channel import AudioOutputChannel
from tsumgi.audio.disk_floor import DiskFloor
from tsumgi.control import InMemoryControlRepository
from tsumgi.control.api import create_app
from tsumgi.gateway.audio import (
    AudioGatewayProfile, AudioProfileCatalog, LogicalServingProfile, VoiceAlias, resolve_profile,
)
from tsumgi.gateway.audio_ingress import AudioIngressLimits
from tsumgi.gateway.audio_speech_api import AudioSpeechLimits, create_audio_speech_router
from tsumgi.gateway.audio_transcriptions_api import (
    AudioTranscriptionsLimits, create_audio_transcriptions_router,
)
from tsumgi.runtime.deployment import RuntimeDeploymentSpec
from tsumgi.runtime.providers import faster_whisper_manifest as fwm
from tsumgi.runtime.providers import voicevox_manifest as vvm
from tsumgi.runtime.providers import style_bert_vits2_manifest as sbm, jvnv_assets
from tsumgi.worker import daemon
from tsumgi.worker.client import ControlClient

R = Path(os.environ.get("VERIFY_ROOT", "/var/lib/tsumgi-audio-verify"))
RUN = R / "run"
RIGHTS = "sha256:070e1a11839b8cfb5570c2b7118e548547e3dd0b6e52d64ae69e656266e85e9f"
EVIDENCE = "sha256:4c9f0db3659e271ba3ed5cee984d4550d29341156777d7561f082aeaa0f91938"
SENTENCES = [
    "今日はいい天気ですね。", "明日の朝、公園を散歩します。", "三本の鉛筆を買いました。",
    "駅まで歩いて十分ほどかかります。", "この本はとても面白かったです。", "会議は午後三時に始まります。",
    "彼女は毎朝コーヒーを飲みます。", "来週の金曜日に旅行へ行く予定です。",
    "猫が窓の外を静かに見ています。", "夕食にはカレーライスを作りました。",
]
MODEL_ID = {"tts": "voicevox-zundamon", "jvnv": "jvnv-f1"}
VOICE_ID = {"tts": "zundamon-normal", "jvnv": "jvnv-f1-neutral"}
OUT = {"phase": None, "events": []}


def log(event, **kw):
    kw["t"] = round(time.time() - T0, 3)
    OUT["events"].append({"event": event, **kw})
    print(json.dumps({"event": event, **kw}, ensure_ascii=False), flush=True)


def sha(path):
    return "sha256:" + hashlib.sha256(Path(path).read_bytes()).hexdigest()


def wjson(path, obj):
    path.write_text(json.dumps(obj), encoding="utf-8")
    return str(path)


def gpu_uuid():
    out = subprocess.run(["nvidia-smi", "-L"], capture_output=True, text=True).stdout
    return out.split("UUID: ")[1].split(")")[0]


def resample16(wav_bytes):
    with wave.open(io.BytesIO(wav_bytes)) as w:
        ch, sw, fr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
        pcm = w.readframes(n)
    if ch != 1 or sw != 2:
        raise ValueError("unexpected source wav")
    pcm, _ = audioop.ratecv(pcm, 2, 1, fr, 16000, None)
    return (b"RIFF" + struct.pack("<I", 36 + len(pcm)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, 16000, 32000, 2, 16)
            + b"data" + struct.pack("<I", len(pcm)) + pcm)


def multipart(model, data, filename="clip.wav"):
    parts = [b'--b\r\nContent-Disposition: form-data; name="model"\r\n\r\n' + model.encode() + b"\r\n",
             b'--b\r\nContent-Disposition: form-data; name="response_format"\r\n\r\n' + b"json\r\n",
             b'--b\r\nContent-Disposition: form-data; name="language"\r\n\r\n' + b"ja\r\n",
             b'--b\r\nContent-Disposition: form-data; name="file"; filename="' + filename.encode()
             + b'"\r\nContent-Type: audio/wav\r\n\r\n' + data + b"\r\n", b"--b--\r\n"]
    return b"".join(parts)


def cer(ref, hyp):
    import unicodedata, re
    n = lambda s: re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", s).lower())
    a, b = n(ref), n(hyp)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] / max(1, len(a))


class GpuSampler(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.peak = 0
        self.stop = False

    def run(self):
        while not self.stop:
            try:
                v = int(subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                       capture_output=True, text=True).stdout.strip())
                self.peak = max(self.peak, v)
            except Exception:
                pass
            time.sleep(0.25)


async def stack(kind):
    repo = InMemoryControlRepository(lease_seconds=60)
    workers = []
    inp = AudioInputChannel(repo, ArtifactSpool(RUN / "spool-in", max_bytes=1 << 20, max_total_bytes=64 << 20,
                                                max_artifacts=64, ttl_seconds=300),
                            max_bytes=1 << 20, max_decoded_bytes=960000, max_duration_seconds=30)
    spool_out = Path(os.environ.get("SPOOL_OUT", str(RUN / "spool-out")))
    floor = (DiskFloor(str(spool_out), int(os.environ["OUT_FLOOR"])) if os.environ.get("OUT_FLOOR") else None)
    out = AudioOutputChannel(repo, ArtifactSpool(spool_out, max_bytes=4 << 20, max_total_bytes=64 << 20,
                                                 max_artifacts=64, ttl_seconds=300), max_bytes=4 << 20, disk_floor=floor)
    app = create_app(repo, client_token="client-token-x", worker_token="worker-token-x",
                     audio_input_channel=inp, audio_output_channel=out)
    ingress = AudioIngressLimits(request_bytes=2 << 20, input_bytes=1 << 20, file_bytes=1 << 20, metadata_bytes=4096,
                                 part_header_bytes=4096, total_header_bytes=8192, receive_events=64,
                                 idle_timeout_seconds=5, total_timeout_seconds=30)
    profiles = {}
    if kind == "tts":
        home = RUN / "home-vv"
        cfg = vvm.VoicevoxProviderConfig(enabled=True, engine_root=str(R / "vv/x/linux-cpu-x64"),
                                         private_home=str(home), port=50121, archive_sha256=vvm.ARCHIVE_SHA256,
                                         rights_review_sha256=RIGHTS, validation_evidence_sha256=EVIDENCE)
        decl = cfg.serving_declaration()
        dep = RuntimeDeploymentSpec(provider_id=vvm.VOICEVOX_PROVIDER_ID, provider_config=asdict(cfg), demand=vvm._DEMAND)
        rp, sp = wjson(RUN / "vv-runtime.json", dep.to_dict()), wjson(RUN / "vv-serving.json", decl.to_dict())
        toml = RUN / "vv.toml"
        toml.write_text('[worker]\nid = "spica-vv"\nclass = "cpu"\ncontrol_url = "http://127.0.0.1:18080"\n'
                        'capabilities = ["audio.synthesize"]\ngpu_count = 0\ngpu_uuids = []\nmax_concurrency = 1\n'
                        'telemetry_interval_seconds = 0\npoll_interval_seconds = 0.2\nheartbeat_interval_seconds = 5\n'
                        f'[runtime]\nmanifest = "{rp}"\nstartup_timeout_seconds = 150\n[serving]\nmanifest = "{sp}"\n')
        c = decl.contracts[0]
        logical = LogicalServingProfile("voicevox-zundamon", decl.deployment.revision, c.revision, c.capability, c.operation_schema)
        voice = VoiceAlias("zundamon-normal", "388f246b-8c41-4ac1-8e2d-5d79f3ff56d9", "3", "ja", "voicevox-zundamon", "VOICEVOX:ずんだもん")
        profiles["tts"] = AudioGatewayProfile(resolve_profile(logical, c, decl.deployment), "voicevox", (voice,))
        app.include_router(create_audio_speech_router(
            AudioProfileCatalog((profiles["tts"],)), repo, out, client_auth="bearer", client_token="audio-token-xxxx",
            ingress_limits=ingress, limits=AudioSpeechLimits(output_bytes=4 << 20, request_timeout_seconds=60,
                                                            max_pending_admissions=int(os.environ.get("MAX_PENDING", "1")), poll_interval_seconds=0.05,
                                                            queue_depth=int(os.environ.get("QUEUE_DEPTH", "0")))))
        toml_path = toml
    elif kind == "jvnv":
        home = RUN / "home-jvnv"
        cfg = sbm.StyleBertManifestConfig(
            enabled=True, model_directory=str(R / "assets/jvnv-F1-jp"), interpreter_path=str(R / "venv/bin/python"),
            dependency_lock_path=str(R / "lock.txt"), dictionary_directory=str(R / "assets/dictionary"),
            dictionary_sha256=jvnv_assets.dictionary_inventory_sha256(str(R / "assets/dictionary")),
            private_home=str(home), rights_review_sha256=RIGHTS, validation_evidence_sha256=EVIDENCE)
        decl = cfg.serving_declaration()
        dep = RuntimeDeploymentSpec(provider_id=sbm._ID, provider_config=asdict(cfg), demand=sbm._DEMAND)
        rp, sp = wjson(RUN / "jv-runtime.json", dep.to_dict()), wjson(RUN / "jv-serving.json", decl.to_dict())
        toml = RUN / "jv.toml"
        toml.write_text('[worker]\nid = "verify-jv"\nclass = "cpu"\ncontrol_url = "http://127.0.0.1:18080"\n'
                        'capabilities = ["audio.synthesize"]\ngpu_count = 0\ngpu_uuids = []\nmax_concurrency = 1\n'
                        'telemetry_interval_seconds = 0\npoll_interval_seconds = 0.2\nheartbeat_interval_seconds = 5\n'
                        f'[runtime]\nmanifest = "{rp}"\nstartup_timeout_seconds = 180\n[serving]\nmanifest = "{sp}"\n')
        c = decl.contracts[0]
        logical = LogicalServingProfile("jvnv-f1", decl.deployment.revision, c.revision, c.capability, c.operation_schema)
        profiles["tts"] = AudioGatewayProfile(resolve_profile(logical, c, decl.deployment), "model-tts", (sbm._VOICE,))
        app.include_router(create_audio_speech_router(
            AudioProfileCatalog((profiles["tts"],)), repo, out, client_auth="bearer", client_token="audio-token-xxxx",
            ingress_limits=ingress, limits=AudioSpeechLimits(output_bytes=4 << 20, request_timeout_seconds=150,
                                                            max_pending_admissions=int(os.environ.get("MAX_PENDING", "1")), poll_interval_seconds=0.05,
                                                            queue_depth=int(os.environ.get("QUEUE_DEPTH", "0")))))
        toml_path = toml
    else:
        home = RUN / "home-stt"
        uuid = gpu_uuid()
        cfg = fwm.FasterWhisperManifestConfig(
            enabled=True, model_dir=str(R / "model"), interpreter_path=str(R / "venv/bin/python"),
            base_python_root=str(R / "base"), dependency_lock_path=str(R / "lock.txt"), private_home=str(home),
            gpu_uuid=uuid, interpreter_sha256=sha(R / "venv/bin/python"), dependency_lock_sha256=sha(R / "lock.txt"),
            rights_review_sha256=RIGHTS, validation_evidence_sha256=EVIDENCE)
        decl = cfg.serving_declaration()
        dep = RuntimeDeploymentSpec(provider_id=fwm.PROVIDER_ID, provider_config=asdict(cfg), demand=fwm.DEMAND)
        rp, sp = wjson(RUN / "fw-runtime.json", dep.to_dict()), wjson(RUN / "fw-serving.json", decl.to_dict())
        toml = RUN / "fw.toml"
        toml.write_text('[worker]\nid = "spica-fw"\nclass = "gpu"\ncontrol_url = "http://127.0.0.1:18080"\n'
                        'capabilities = ["audio.transcribe"]\ngpu_count = 1\n'
                        f'gpu_uuids = ["{uuid}"]\ntotal_vram_mb = 11264\nmax_single_gpu_vram_mb = 11264\n'
                        'max_concurrency = 1\ngpu_preflight = true\ntelemetry_interval_seconds = 0\n'
                        'poll_interval_seconds = 0.2\nheartbeat_interval_seconds = 5\n'
                        f'[runtime]\nmanifest = "{rp}"\nstartup_timeout_seconds = 200\n[serving]\nmanifest = "{sp}"\n')
        c = decl.contracts[0]
        logical = LogicalServingProfile("stt-fw-ja", decl.deployment.revision, c.revision, c.capability, c.operation_schema)
        profiles["stt"] = AudioGatewayProfile(resolve_profile(logical, c, decl.deployment), "model-stt", ())
        app.include_router(create_audio_transcriptions_router(
            AudioProfileCatalog((profiles["stt"],)), repo, inp, client_auth="bearer", client_token="audio-token-xxxx",
            ingress_limits=ingress, limits=AudioTranscriptionsLimits(
                text_bytes=16384, request_timeout_seconds=60, max_pending_admissions=int(os.environ.get("MAX_PENDING", "1")), poll_interval_seconds=0.05,
                                                            queue_depth=int(os.environ.get("QUEUE_DEPTH", "0")))))
        toml_path = toml
    reg = []

    async def observe(scope, receive, send):
        async def cap(m):
            if scope.get("path") == "/v1/workers/register" and m["type"] == "http.response.start":
                reg.append((time.time() - T0, m["status"]))
            await send(m)
        await app(scope, receive, cap)

    daemon.ControlClient = lambda *a, **kw: ControlClient(*a, **kw, transport=httpx.ASGITransport(app=observe))

    class H:  # health server stub, as in the repo tests
        should_exit = False
        async def serve(self):
            while not self.should_exit:
                await asyncio.sleep(0.05)
    daemon.uvicorn.Config = lambda *a, **k: object()
    daemon.uvicorn.Server = lambda c: H()
    os.environ["TSUMGI_WORKER_TOKEN"] = "worker-token-x"
    return repo, app, profiles, toml_path, reg


async def main(kind):
    OUT["phase"] = kind
    repo, app, profiles, toml, reg = await stack(kind)
    sampler = GpuSampler()
    sampler.start()
    t_start = time.time() - T0
    log("worker_launch")
    task = asyncio.create_task(daemon.run_worker(str(toml)))
    hdr = {"Authorization": "Bearer audio-token-xxxx"}
    async with httpx.AsyncClient(base_url="http://asgi", transport=httpx.ASGITransport(app=app), timeout=120) as cl:
        while not reg:
            if task.done():
                await task
            await asyncio.sleep(0.05)
        log("worker_registered", status=reg[0][1], boot_seconds=round(reg[0][0] - t_start, 2),
            rss_mib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, gpu_peak_mib=sampler.peak)
        clips = RUN / "clips"
        clips.mkdir(exist_ok=True)
        lat = []
        if kind in ("tts", "jvnv"):
            for i, text in enumerate(SENTENCES * int(os.environ.get("REPEAT", "1"))):
                t = time.time()
                r = await cl.post("/v1/audio/speech", headers=hdr, json={
                    "model": MODEL_ID[kind], "voice": VOICE_ID[kind], "input": text, "response_format": "wav"})
                dt = time.time() - t
                ok = r.status_code == 200
                if ok and i < len(SENTENCES):
                    (clips / f"{kind}-s{i}.wav").write_bytes(r.content)
                lat.append(dt)
                log("tts", i=i, status=r.status_code, bytes=len(r.content), seconds=round(dt, 3),
                    credit=bool(r.headers.get("x-tsumgi-credit")))
        else:
            cers, rtf_n, rtf_d = [], 0.0, 0.0
            for rep in range(int(os.environ.get("REPEAT", "1"))):
                for i, text in enumerate(SENTENCES):
                    p = clips / f"{os.environ.get('CLIP_KIND', 'tts')}-s{i}.wav"
                    if not p.exists():
                        continue
                    data = resample16(p.read_bytes())
                    dur = (len(data) - 44) / 32000
                    t = time.time()
                    r = await cl.post("/v1/audio/transcriptions", headers={**hdr, "Content-Type": "multipart/form-data; boundary=b"},
                                      content=multipart("stt-fw-ja", data))
                    dt = time.time() - t
                    c = cer(text, r.json().get("text", "")) if r.status_code == 200 else None
                    if c is not None:
                        cers.append(c)
                    lat.append(dt)
                    rtf_n += dt
                    rtf_d += dur
                    log("stt", rep=rep, i=i, status=r.status_code, audio_seconds=round(dur, 2), seconds=round(dt, 3),
                        cer=None if c is None else round(c, 3), exact=(c == 0.0), gpu_peak_mib=sampler.peak)
            OUT["cer_mean"] = round(sum(cers) / max(1, len(cers)), 4)
            OUT["rtf"] = round(rtf_n / max(1e-9, rtf_d), 4)
        if os.environ.get("CONCURRENT") and kind in ("tts", "jvnv"):
            n = int(os.environ["CONCURRENT"])
            body = {"model": MODEL_ID[kind], "voice": VOICE_ID[kind], "response_format": "wav",
                    "input": SENTENCES[int(os.environ.get("CONCURRENT_SENTENCE", "7"))]}
            t0 = time.time()
            starts, ends = {}, {}

            async def one(i):
                await asyncio.sleep(i * 0.15)  # staggered, so the arrival order is known
                starts[i] = time.time() - t0
                r = await cl.post("/v1/audio/speech", headers=hdr, json=body)
                ends[i] = time.time() - t0
                return i, r.status_code, r.headers.get("retry-after")

            results = await asyncio.gather(*(one(i) for i in range(n)))
            ok = sorted((i for i, st, _ in results if st == 200), key=lambda i: ends[i])
            log("concurrent", n=n, statuses=[st for _, st, _ in results],
                completion_order_of_200=ok, in_arrival_order=ok == sorted(ok),
                seconds=[round(ends[i], 1) for i in range(n)],
                retry_after=[ra for _, st, ra in results if st == 429][:1])
        if os.environ.get("WORST_CASE") and kind in ("tts", "jvnv"):
            n = int(os.environ.get("WORST_ASCII", "128"))
            cases = ((f"ascii{n}", ("hello world " * 12)[:n]), ("jp42", ("今日はいい天気ですね。明日の朝、公園を散歩します。" * 3)[:42]))
            for label, text in cases:
                t = time.time()
                r = await cl.post("/v1/audio/speech", headers=hdr, json={
                    "model": MODEL_ID[kind], "voice": VOICE_ID[kind], "input": text, "response_format": "wav"})
                log("worst_case", label=label, bytes=len(text.encode()), status=r.status_code,
                    seconds=round(time.time() - t, 2), audio_bytes=len(r.content))
                for _ in range(120):  # allow a recovery between cases
                    probe = await cl.post("/v1/audio/speech", headers=hdr, json={
                        "model": MODEL_ID[kind], "voice": VOICE_ID[kind], "input": SENTENCES[0], "response_format": "wav"})
                    if probe.status_code == 200:
                        break
                    await asyncio.sleep(1)
        if os.environ.get("PROBE_CANCEL") and kind in ("tts", "jvnv"):
            body = {"model": MODEL_ID[kind], "voice": VOICE_ID[kind], "response_format": "wav"}
            for rnd in range(int(os.environ["PROBE_CANCEL"])):
                t0 = time.time()
                task2 = asyncio.create_task(cl.post("/v1/audio/speech", headers=hdr, json={**body, "input": SENTENCES[7]}))
                await asyncio.sleep(1.5)
                task2.cancel()  # a client that gives up mid-inference
                await asyncio.gather(task2, return_exceptions=True)
                log("cancel_sent", round=rnd)
                recovered = None
                for attempt in range(120):
                    r = await cl.post("/v1/audio/speech", headers=hdr, json={**body, "input": SENTENCES[0]})
                    if r.status_code == 200:
                        recovered = round(time.time() - t0, 2)
                        break
                    await asyncio.sleep(1)
                log("after_cancel", round=rnd, recovered_seconds=recovered, attempts=attempt + 1,
                    last_status=r.status_code)
        lat.sort()
        if lat:
            OUT["latency_p50"] = round(lat[len(lat) // 2], 3)
            OUT["latency_max"] = round(lat[-1], 3)
        OUT["gpu_peak_mib"] = sampler.peak
        OUT["rss_mib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
        sampler.stop = True
        if os.environ.get("HOLD"):
            log("hold", seconds=int(os.environ["HOLD"]))
            await asyncio.sleep(int(os.environ["HOLD"]))
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    log("done")


if __name__ == "__main__":
    T0 = time.time()
    try:
        asyncio.run(main(sys.argv[1]))
    finally:
        (RUN / f"result-{sys.argv[1]}.json").write_text(json.dumps(OUT, ensure_ascii=False, indent=1))
