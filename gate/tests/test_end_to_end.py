"""The gate in front of the real llama-swap, with stand-ins for the models.

Skipped when llama-swap or ffmpeg is not installed; set LLAMA_SWAP to name the binary.
"""
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from tsumgi_gate.auth import hash_password

LLAMA_SWAP = os.environ.get("LLAMA_SWAP") or shutil.which("llama-swap")
pytestmark = pytest.mark.skipif(not LLAMA_SWAP or not shutil.which("ffmpeg"), reason="needs llama-swap and ffmpeg")
HERE = Path(__file__).parent
ADMIN = ("me", "a long enough password")
KEY = "only-the-gate-knows"
SIGNED = {"authorization": f"Bearer {KEY}"}
SMI = '''#!/usr/bin/env python3
import sys, time
fields = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--query-gpu=")), "").split(",")
def show():
    for i in range(3):
        v = {"index": i, "name": "NVIDIA GeForce GTX 1080 Ti", "uuid": f"GPU-{i}", "pci.bus_id": f"00000000:0{i+1}:00.0", "temperature.gpu": 41,
             "utilization.gpu": 0, "memory.used": 1024 * i, "memory.total": 11264}
        print(", ".join(str(v.get(f, "[N/A]")) for f in fields), flush=True)
show()
while "--loop" in sys.argv: time.sleep(1); show()
'''


def port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def until(check, seconds=20.0):
    end = time.time() + seconds
    while time.time() < end:
        try:
            if value := check():
                return value
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError("it did not happen in time")


class Stack:
    first = "coder"

    def models(self) -> dict:
        engine = f"{sys.executable} {HERE / 'fake_engine.py'} ${{PORT}}"
        both = {"kind": "chat", "gpus": [0, 1]}
        return {
            "coder": {"cmd": engine, "name": "コードを書く", "aliases": ["coder-old"], "metadata": {**both, "limits": {"input_tokens": 131072}}},
            "broken": {"cmd": "false ${PORT}", "metadata": {"kind": "chat", "gpus": [2]}},
            "embed": {"cmd": engine, "ttl": 2, "metadata": {"kind": "embedding", "gpus": [2], "prefix": {"query": "query: "}}},
            "voicevox": {"cmd": engine, "metadata": {"kind": "speech", "engine": "voicevox", "voices": {"zunda": {"style": 3, "credit": "VOICEVOX:ずんだもん"}}}},
            "jvnv": {"cmd": engine, "metadata": {"kind": "speech", "voices": {"f1": {}}}},
            "stt": {"cmd": engine, "metadata": {"kind": "transcription", "gpus": [2]}},
        }

    def __init__(self, folder: Path) -> None:
        self.folder, self.log = folder, folder / "engine.log"
        (folder / "bin").mkdir()
        (folder / "bin/nvidia-smi").write_text(SMI)
        (folder / "bin/nvidia-smi").chmod(0o755)
        self.swap_port, self.gate_port, models = port(), port(), self.models()
        (folder / "swap.json").write_text(json.dumps({
            "apiKeys": ["${env.LLAMA_SWAP_KEY}"], "captureBuffer": 0, "startPort": port(), "healthCheckTimeout": 30,
            "models": models, "groups": {"all": {"swap": self.first != "coder", "exclusive": False, "members": list(models)}},
        }))
        (folder / "gate.toml").write_text(f'''
port = {self.gate_port}
database = "{folder}/usage.sqlite3"
poll_seconds = 0.5
[admin]
user = "{ADMIN[0]}"
password_hash = "{hash_password(ADMIN[1])}"
[[machines]]
name = "gpu-1"
url = "http://127.0.0.1:{self.swap_port}"
token_file = "{folder}/gpu-1.key"
''')
        (folder / "gpu-1.key").write_text(KEY + "\n")
        self.env = {**os.environ, "PATH": f"{folder / 'bin'}:{os.environ['PATH']}", "FAKE_LOG": str(self.log), "PYTHONPATH": str(HERE.parent),
                    "NO_PROXY": "127.0.0.1", "LLAMA_SWAP_KEY": KEY}
        self.swap = self.start_swap()
        self.gate = self.start([sys.executable, "-m", "tsumgi_gate", "serve", str(folder / "gate.toml")], "gate.log")
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.gate_port}", timeout=60, trust_env=False)
        until(lambda: self.function(f"chat:{self.first}")["state"] == "ready")

    def start(self, command, log):
        return subprocess.Popen(command, env=self.env, stdout=open(self.folder / log, "a"), stderr=subprocess.STDOUT)

    def start_swap(self):
        return self.start([LLAMA_SWAP, "-config", str(self.folder / "swap.json"), "-listen", f"127.0.0.1:{self.swap_port}"], "swap.log")

    def machine(self, path, headers=SIGNED, **body):
        """Straight to llama-swap, past the gate."""
        return httpx.request("POST" if body else "GET", f"http://127.0.0.1:{self.swap_port}{path}", headers=headers,
                             json=body or None, timeout=60, trust_env=False)

    def loaded(self):
        return [r["model"] for r in self.machine("/running").json()["running"]]

    def overview(self):
        response = self.http.get("/admin/api/overview", auth=ADMIN)
        assert response.status_code == 200
        return response.json()

    def function(self, name):
        return next((f for f in self.overview()["functions"] if f["id"] == name), {"state": None})

    def admin(self, action, **body):
        response = self.http.post(f"/admin/api/{action}", json=body, auth=ADMIN)
        assert response.status_code == 200, response.text
        return response.json()

    def chat(self, text, client=None, **more):
        return self.http.post("/v1/chat/completions", json={"model": self.first, "messages": [{"role": "user", "content": text}], **more},
                              headers={"x-tsumgi-client": client} if client else {})

    def stop(self):
        for process in (self.gate, self.swap):
            process.terminate()
            process.wait(20)


@pytest.fixture(scope="module")
def stack(tmp_path_factory):
    stack = Stack(tmp_path_factory.mktemp("stack"))
    yield stack
    stack.stop()


def test_models_come_from_llama_swap(stack):
    ids = [m["id"] for m in stack.http.get("/v1/models").json()["data"]]
    assert ids == ["broken", "coder", "embed", "jvnv", "stt", "voicevox"]


def test_a_machine_answers_only_the_gate(stack):
    ask = {"model": "coder", "messages": [{"role": "user", "content": "hello"}]}
    for headers in ({}, {"authorization": "Bearer guess"}):
        assert stack.machine("/v1/chat/completions", headers, **ask).status_code == 401
        assert stack.machine("/api/models/unload/coder", headers, x=1).status_code == 401
        for path in ("/v1/models", "/running", "/metrics", "/logs", "/upstream/coder/health"):
            assert stack.machine(path, headers).status_code == 401, path
    assert stack.chat("hello").status_code == 200


def test_long_json_and_tools_pass_through(stack):
    long = stack.chat("あ" * 400_000, client="long-reader", response_format={"type": "json_object"})
    assert long.status_code == 200
    assert long.json()["choices"][0]["message"]["content"] == "400000 characters, format={'type': 'json_object'}"
    tool = {"type": "function", "function": {"name": "remove", "parameters": {"type": "object", "properties": {"force": {"type": "boolean"}}}}}
    answer = stack.chat("use it", tools=[tool], model="coder-old").json()["choices"][0]["message"]
    assert json.loads(answer["tool_calls"][0]["function"]["arguments"]) == {"force": True}


def test_a_stream_arrives_piece_by_piece(stack):
    times = []
    with stack.http.stream("POST", "/v1/chat/completions", json={"model": "coder", "stream": True, "messages": [{"role": "user", "content": "slow 2"}]}) as r:
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = [line for line in r.iter_lines() if line and not times.append(time.time())]
    assert lines[-1] == "data: [DONE]" and len(lines) == 6
    assert times[-1] - times[0] > 1.2


@pytest.mark.parametrize("stream", [True, False])
def test_hanging_up_stops_the_engine_and_is_recorded(stack, stream):
    body = {"model": "coder", "stream": stream, "messages": [{"role": "user", "content": "slow 20"}]}
    name = f"gives-up-{stream}".lower()
    with pytest.raises(httpx.ReadTimeout):
        with stack.http.stream("POST", "/v1/chat/completions", json=body, headers={"x-tsumgi-client": name}, timeout=1) as r:
            r.read()
    assert until(lambda: [u for u in stack.overview()["usage"]["d7"] if u.get("client") == name and u["by"][0].get("cancelled") == 1], 5)
    if stream:
        until(lambda: "caller gone" in stack.log.read_text())
    until(lambda: "running" not in stack.function("chat:coder"))


def test_failures_reach_the_caller_and_the_page(stack):
    assert stack.chat("fail", client="unlucky").status_code == 500
    assert stack.http.post("/v1/chat/completions", json={"model": "broken", "messages": []}).status_code >= 500
    cut = stack.chat("break", client="cut-off", stream=True).text
    assert "[DONE]" not in cut and '"code": "cut_off"' in cut
    usage = {u.get("client"): u for u in stack.overview()["usage"]["d7"]}
    assert usage["unlucky"]["last_error"] == "モデルが失敗を返した"
    assert usage["cut-off"]["last_error"] == "答えが途中で切れた"
    assert any(a["kind"] == "failures" and a["label"] == "コードを書く" for a in stack.overview()["alerts"])
    unknown = stack.http.post("/v1/chat/completions", json={"model": "nope", "messages": []})
    assert unknown.status_code == 404 and "coder" in unknown.json()["error"]["message"]


def test_embeddings_and_the_prefix(stack):
    ask = lambda **body: stack.http.post("/v1/embeddings", json={"model": "embed", **body}).json()["seen"]
    assert ask(input=["a", "b"], x_tsumgi_input_type="query") == ["query: a", "query: b"]
    assert ask(input="a") == "a"
    until(lambda: stack.function("embedding")["loaded"])
    until(lambda: not stack.function("embedding")["loaded"])  # ttl


def test_speech_both_ways(stack, tmp_path):
    sound = stack.http.post("/v1/audio/speech", json={"model": "voicevox", "voice": "zunda", "input": "こんにちは & さようなら", "response_format": "wav"})
    assert sound.headers["content-type"] == "audio/wav" and b"speaker=3" in sound.content and b"%26" in sound.content
    assert sound.headers["x-tsumgi-credit"].startswith("VOICEVOX:")
    assert stack.http.post("/v1/audio/speech", json={"model": "jvnv", "voice": "f1", "input": "x"}).content == b"RIFFsbv2x"
    wrong = stack.http.post("/v1/audio/speech", json={"model": "voicevox", "voice": "no", "input": "x"})
    assert wrong.status_code == 400 and "zunda" in wrong.json()["error"]["message"]
    assert [v["alias"] for v in stack.http.get("/v1/audio/voices?model=voicevox").json()["data"]] == ["zunda"]
    for name in ("a.mp3", "a.m4a", "a.webm", "a.ogg", "a.flac", "a.wav"):
        subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1:sample_rate=44100", "-ac", "2", tmp_path / name], check=True)
        heard = stack.http.post("/v1/audio/transcriptions", data={"model": "stt"}, files={"file": (tmp_path / name).open("rb")})
        assert heard.json() == {"text": "channels=1 rate=16000"}, name
    for bad in (b"not sound", b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n", b"ffconcat version 1.0\nfile /etc/hostname\n"):
        assert stack.http.post("/v1/audio/transcriptions", data={"model": "stt"}, files={"file": bad}).status_code == 400


def test_lending_waits_then_frees_then_comes_back(stack):
    stack.chat("warm")
    result = {}
    slow = threading.Thread(target=lambda: result.update(r=stack.chat("slow 3", client="patient")))
    slow.start()
    until(lambda: stack.function("chat:coder")["state"] == "busy")
    page = stack.admin("lend", machine="gpu-1", gpus=[0])
    gpu = page["machines"][0]["gpus"][0]
    assert gpu["lent"]["state"] == "leaving" and gpu["lent"]["waiting"] == 1
    refused = stack.chat("hello", client="late")
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "gpu_lent" and refused.headers["retry-after"]
    slow.join()
    assert result["r"].status_code == 200  # the running call was not cut
    until(lambda: stack.overview()["machines"][0]["gpus"][0]["lent"]["state"] == "free")
    assert stack.function("chat:coder")["state"] == "lent" and stack.function("chat:coder")["refused"] == 1
    assert "coder" not in stack.loaded()
    # Somebody with the key loads it behind the gate's back: it is put out again, on a slow machine even
    # before it is up, and then this call ends in an error.
    assert stack.machine("/upstream/coder/health").status_code != 401
    until(lambda: "coder" not in stack.loaded())
    assert stack.http.post("/v1/embeddings", json={"model": "embed", "input": "a"}).status_code == 200  # another GPU still works
    stack.admin("return", machine="gpu-1", gpus=[0])
    assert stack.chat("hello").status_code == 200


def test_a_lost_machine_shows_and_recovers_and_a_restart_forgets_nothing(stack):
    stack.admin("lend", machine="gpu-1", gpus=[2])
    stack.swap.terminate()
    stack.swap.wait(20)
    lost = until(lambda: (f := stack.function("chat:coder"))["state"] == "stopped" and f)
    assert lost["since"] and "gpu-1" in lost["reason"]
    assert stack.chat("hello").status_code == 503
    stack.gate.terminate()
    stack.gate.wait(20)
    stack.gate = stack.start([sys.executable, "-m", "tsumgi_gate", "serve", str(stack.folder / "gate.toml")], "gate.log")
    until(lambda: stack.function("chat:coder")["state"] == "stopped")  # still known, though the machine never answered
    assert stack.function("embedding")["state"] == "lent"
    stack.swap = stack.start_swap()
    until(lambda: stack.function("chat:coder")["state"] == "ready")
    assert stack.chat("hello").status_code == 200
    stack.admin("return", machine="gpu-1", gpus=[2])


def test_nothing_a_caller_wrote_is_kept(stack):
    secret = "ひみつの本文 zq81"
    stack.chat(secret, client="private")
    for file in stack.folder.glob("usage.sqlite3*"):
        assert "zq81".encode() not in file.read_bytes()
    assert "zq81" not in (stack.folder / "gate.log").read_text() + (stack.folder / "swap.log").read_text()


def test_the_examples_work_and_keep_what_voicevox_prints_out_of_the_log(tmp_path):
    """The files in ``examples/`` as they are, except for addresses, paths of secrets and the password."""
    (tmp_path / "bin").mkdir()
    for name, text in (("nvidia-smi", SMI), ("voicevox-engine", f"""#!/bin/sh
echo 'GET /audio_query?text=zq82'; echo 'zq82' >&2
exec {sys.executable} {HERE / 'fake_engine.py'} "$4"
"""), ("llama-server", f"""#!/bin/sh
echo 'embed says hello'
exec {sys.executable} {HERE / 'fake_engine.py'} "$2"
""")):
        (tmp_path / "bin" / name).write_text(text)
        (tmp_path / "bin" / name).chmod(0o755)
    examples, swap_port, gate_port = HERE.parent / "examples", port(), port()
    (tmp_path / "key").write_text(KEY)
    settings = (examples / "gate.toml").read_text()
    for old, new in (("port = 9000", f"port = {gate_port}"), ("/var/lib/tsumgi-gate/", f"{tmp_path}/"), ("/etc/tsumgi-gate/gpu-1.key", str(tmp_path / "key")),
                     ("http://gpu-1.example:8080", f"http://127.0.0.1:{swap_port}"), ("http://old.example:9000", f"http://127.0.0.1:{port()}"),
                     ("PASTE_THE_HASH_HERE", hash_password(ADMIN[1]))):
        assert old in settings, old
        settings = settings.replace(old, new)
    (tmp_path / "gate.toml").write_text(settings)
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "PYTHONPATH": str(HERE.parent), "NO_PROXY": "127.0.0.1", "LLAMA_SWAP_KEY": KEY}
    log = (tmp_path / "log").open("w")
    commands = ([LLAMA_SWAP, "-config", str(examples / "llama-swap.yaml"), "-listen", f"127.0.0.1:{swap_port}"],
                [sys.executable, "-m", "tsumgi_gate", "serve", str(tmp_path / "gate.toml")])
    running = [subprocess.Popen(c, env=env, stdout=log, stderr=subprocess.STDOUT) for c in commands]
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{gate_port}", timeout=60, trust_env=False) as http:
            ids = until(lambda: [m["id"] for m in http.get("/v1/models").json()["data"]])
            assert ids == ["coder", "embed", "jvnv-f1", "stt", "voicevox-zundamon"]  # nobody plays the old server
            sound = http.post("/v1/audio/speech", json={"model": "voicevox-zundamon", "voice": "zundamon-normal", "input": "zq83"})
            assert sound.status_code == 200 and b"zq83" in sound.content
            assert http.post("/v1/embeddings", json={"model": "embed", "input": "a"}).status_code == 200
        kept = b""
        with contextlib.suppress(httpx.ReadTimeout), httpx.stream(  # what llama-swap keeps of it, then nothing until it prints more
                "GET", f"http://127.0.0.1:{swap_port}/logs/stream/upstream", headers=SIGNED, timeout=2, trust_env=False) as stream:
            for piece in stream.iter_raw():
                kept += piece
        assert b"embed says hello" in kept  # so this is where VOICEVOX's words would be
        assert b"zq8" not in kept + (tmp_path / "log").read_bytes()
    finally:
        for process in running:
            process.terminate()
            process.wait(20)
