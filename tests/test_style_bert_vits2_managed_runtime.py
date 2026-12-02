"""#216 B5c: actual disposable stdlib child; no native Style-Bert model/GPU."""

import asyncio
import os
import sys
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from test_style_bert_vits2_provider import FakeMedia, job
from test_style_bert_vits2_provider import config as adapter_config

from tsumgi.contracts import ResourceShape, WorkerSpec
from tsumgi.execution import JobExecutionError
from tsumgi.runtime.contracts import RuntimeHealthState, RuntimeHostFacts
from tsumgi.runtime.lifecycle import RuntimeLifecycleManager
from tsumgi.runtime.providers.style_bert_vits2 import StyleBertVits2ModelPin
from tsumgi.runtime.providers.style_bert_vits2_managed import (
    StyleBertOwnedManagedRuntime,
    StyleBertOwnedRuntimeSpec,
    StyleBertRuntimeFailure,
)
from tsumgi.serving import (
    DeploymentIdentity,
    ServingContract,
    ServingDeploymentDeclaration,
)
from tsumgi.worker.runtime import require_executor_serving_features
from tsumgi.worker.supervision import RuntimeHealthSupervisor


def digest(body: bytes) -> str:
    return sha256(body).hexdigest()


# A *synthetic* child protocol server, never an engine and never imported by TSUMGI.
# The only sound inference claim is that sync sleep occurs in a separate process.
STUB = r"""
import json
import struct
import sys
import time
FAULT = __FAULT__
def read():
    inp = sys.stdin.buffer
    length = struct.unpack(">I", inp.read(4))[0]
    return json.loads(inp.read(length))
def send(obj):
    raw = json.dumps(obj, separators=(",",":")).encode()
    sys.stdout.buffer.write(struct.pack(">I",len(raw)) + raw)
    sys.stdout.buffer.flush()
def wav():
    samples = b"\x00\x00" * 32
    rate = 24000
    return (b"RIFF" + struct.pack("<I",len(samples)+36) + b"WAVEfmt "
        + struct.pack("<IHHIIHH",16,1,1,rate,rate*2,2,16)
        + b"data" + struct.pack("<I",len(samples)) + samples)
request = read()
if FAULT == "boot_exit":
    sys.exit(5)
if FAULT == "boot_delay":
    time.sleep(2)
reply = {k:v for k,v in request.items() if k not in ("op", "artifact_paths")}
reply["op"] = "ready"
reply["probe_status"] = "synthesized"
reply["probe_pcm16"] = True
if FAULT == "wrong_epoch": reply["epoch"] = "stale"
if FAULT == "wrong_pid": reply["pid"] = 42
if FAULT == "wrong_model": reply["model_hashes"]["weight"] = "other"
if FAULT == "wrong_voices": reply["voices"] = []
if FAULT == "unqualified_probe": reply["probe_pcm16"] = False
if FAULT == "large_boot_frame":
    sys.stdout.buffer.write(struct.pack(">I",9999999))
    sys.stdout.buffer.flush()
    sys.exit(0)
send(reply)
while True:
    try:
        request = read()
    except (EOFError,struct.error):
        sys.exit(0)
    if FAULT == "infer_delay": time.sleep(2)
    if FAULT == "infer_exit": sys.exit(9)
    if FAULT == "bad_ipc_epoch": request["epoch"] = "wrong-generation"
    if FAULT == "malformed_header":
        sys.stdout.buffer.write(struct.pack(">I",999999))
        sys.stdout.buffer.flush()
        continue
    data = wav()
    if FAULT == "noncanonical_wav": data = b"bad-wav" + data
    if FAULT == "oversize_wav":
        send(dict(version=1,epoch=request["epoch"],request_id=request["request_id"],
                  op="audio",status="ok",wav_length=20000000))
        continue
    send(dict(version=1,epoch=request["epoch"],request_id=request["request_id"],
              op="audio",status="ok",wav_length=len(data)))
    sys.stdout.buffer.write(data)
    sys.stdout.buffer.flush()
"""


async def settle(runtime):
    task = runtime._startup
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


def make_spec(tmp_path: Path, *, fault="none", gpu=False, recycle=0):
    model_dir = tmp_path / "synthetic-model"
    model_dir.mkdir()
    model_file = model_dir / "pinned_e160.safetensors"
    model_file.write_bytes(b"not-real-model-weight-contents")
    conf = model_dir / "config.json"
    conf.write_bytes(b"not-real-config")
    styles = model_dir / "style_vectors.npy"
    styles.write_bytes(b"not-real-npy")
    model = StyleBertVits2ModelPin(
        model_id="synthetic-voice",
        model_filename=model_file.name,
        model_sha256=digest(model_file.read_bytes()),
        config_sha256=digest(conf.read_bytes()),
        style_vectors_sha256=digest(styles.read_bytes()),
        runtime_revision="d" * 40,
        adapter_revision="e" * 40,
    )
    adapter = adapter_config(model=model, synthesis_timeout_seconds=0.15)
    runner = tmp_path / "fake-runner.py"
    runner.write_text(STUB.replace("__FAULT__", repr(fault)), encoding="utf-8")
    interpreter = os.path.realpath(sys.executable)
    executable = "sha256:" + digest(Path(interpreter).read_bytes())
    runner_digest = "sha256:" + digest(runner.read_bytes())
    dep = DeploymentIdentity(
        provider_id="style-bert-vits2",
        runtime_artifact_sha256=executable,
        adapter_artifact_sha256=runner_digest,
        model_artifact_sha256="sha256:" + model.model_sha256,
        execution_config_sha256="sha256:" + "1" * 64,
        quantization="synthetic",
    )
    serving = ServingDeploymentDeclaration(
        deployment=dep,
        contracts=(
            ServingContract(
                deployment_revision=dep.revision,
                capability="audio.synthesize",
                operation_schema="openai-audio-speech-v1",
                validation_evidence_sha256="sha256:" + "4" * 64,
                features=frozenset({"ja", "wav"}),
                semantic_revision=adapter.required_semantic_revision,
            ),
        ),
    )
    worker = WorkerSpec(
        worker_id="synthetic-child",
        worker_class="test-only",
        resources=(
            ResourceShape(
                gpu_count=1, total_vram_mb=12000, max_single_gpu_vram_mb=12000
            )
            if gpu
            else ResourceShape()
        ),
        gpu_uuids=("GPU-synthetic-0",) if gpu else (),
        capabilities=frozenset({"audio.synthesize"}),
    )
    spec = StyleBertOwnedRuntimeSpec(
        adapter=adapter,
        serving=serving,
        worker=worker,
        host=RuntimeHostFacts(cpu_count=4, host_ram_mb=8192),
        model_directory=str(model_dir),
        interpreter_path=interpreter,
        runner_path=str(runner),
        runner_sha256=runner_digest,
        interpreter_sha256=executable,
        rights_review_sha256="sha256:" + "f" * 64,
        voice_rights_qualified=True,  # Synthetic operator switch, NOT real license review.
        device="cuda" if gpu else "cpu",
        gpu_uuid="GPU-synthetic-0" if gpu else None,
        required_single_gpu_vram_mb=4096 if gpu else 0,
        boot_timeout_seconds=0.25,
        inference_timeout_seconds=0.7,
        stop_timeout_seconds=0.4,
        recycle_after_jobs=recycle,
    )
    return spec


@pytest.mark.asyncio
@pytest.mark.parametrize("gpu", [False, True])
async def test_owned_child_bootstrap_frame_and_one_wav_stage(gpu, tmp_path):
    spec = make_spec(tmp_path, gpu=gpu)
    runtime = StyleBertOwnedManagedRuntime(config=spec)
    assert (await runtime.health()).state is RuntimeHealthState.STOPPED
    with pytest.raises(StyleBertRuntimeFailure, match="not_ready"):
        runtime.executor()
    ready = await RuntimeLifecycleManager(runtime).ensure_ready(timeout_seconds=1)
    assert ready.state is RuntimeHealthState.READY and ready.ready is True
    assert runtime._proc is not None and runtime._proc.returncode is None
    executor = runtime.executor()
    require_executor_serving_features(executor, spec.serving)
    media = FakeMedia()
    result = await executor.execute_audio(job(), media)
    assert len(result.artifacts) == 1 and len(media.calls) == 1
    assert result.text is None and not result.outputs
    assert "散歩" not in str(result) and spec.model_directory not in str(result)
    assert (await runtime.health()).ready is True
    child = runtime._proc
    await runtime.release()
    assert child.returncode is not None
    assert runtime._proc is None
    with pytest.raises(StyleBertRuntimeFailure):
        runtime.executor()
    await runtime.release()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "wrong_epoch",
        "wrong_pid",
        "wrong_model",
        "wrong_voices",
        "unqualified_probe",
        "large_boot_frame",
        "boot_exit",
        "boot_delay",
    ],
)
async def test_bootstrap_rejects_fake_unverified_or_unresponsive_process_and_reaps(
    mode, tmp_path
):
    cfg = make_spec(tmp_path, fault=mode)
    runtime = StyleBertOwnedManagedRuntime(config=cfg)
    with pytest.raises(StyleBertRuntimeFailure, match="stylebert_bootstrap_failed"):
        await runtime.start()
    assert runtime._proc is None
    assert (await runtime.health()).state is RuntimeHealthState.FAILED
    with pytest.raises(StyleBertRuntimeFailure):
        runtime.executor()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mutation",
    ["weight", "config", "styles", "runner", "symlink", "duplicate", "missing"],
)
async def test_preflight_denies_bad_files_before_process_start(mutation, tmp_path):
    spec = make_spec(tmp_path)
    root = Path(spec.model_directory)
    if mutation == "weight":
        (root / spec.adapter.model.model_filename).write_bytes(b"modified")
    if mutation == "config":
        (root / "config.json").write_bytes(b"modified")
    if mutation == "styles":
        (root / "style_vectors.npy").write_bytes(b"modified")
    if mutation == "runner":
        Path(spec.runner_path).write_bytes(b"modified")
    if mutation == "symlink":
        target = tmp_path / "target"
        orig = root / "style_vectors.npy"
        target.write_bytes(orig.read_bytes())
        orig.unlink()
        orig.symlink_to(target)
    if mutation == "duplicate":
        (root / "another.safetensors").write_bytes(b"second-weight")
    if mutation == "missing":
        (root / "config.json").unlink()
    runtime = StyleBertOwnedManagedRuntime(config=spec)
    with pytest.raises(StyleBertRuntimeFailure):
        await runtime.start()
    assert runtime._proc is None
    assert (await runtime.health()).state is RuntimeHealthState.FAILED


@pytest.mark.asyncio
async def test_worker_heartbeat_remains_responsive_while_fake_sync_infer_blocks_child(
    tmp_path,
):
    cfg = make_spec(tmp_path, fault="infer_delay")
    runtime = StyleBertOwnedManagedRuntime(config=cfg)
    await runtime.start()
    media = FakeMedia()
    beat_count = 0

    async def heartbeat():
        nonlocal beat_count
        while True:
            beat_count += 1
            await asyncio.sleep(0.01)

    beat = asyncio.create_task(heartbeat())
    task = asyncio.create_task(runtime.executor().execute_audio(job(), media))
    with pytest.raises(JobExecutionError, match="timed out"):
        await task
    beat.cancel()
    await asyncio.gather(beat, return_exceptions=True)
    assert beat_count >= 8
    assert not media.calls
    await settle(runtime)
    assert (await runtime.health()).state is RuntimeHealthState.READY  # only the child was replaced
    assert runtime._proc is not None and runtime._recovery_failures == 1
    await runtime.stop()


@pytest.mark.asyncio
async def test_cancelled_inference_terminates_real_child_before_result_or_restaging(
    tmp_path,
):
    cfg = make_spec(tmp_path, fault="infer_delay")
    runtime = StyleBertOwnedManagedRuntime(config=cfg)
    await runtime.start()
    child = runtime._proc
    media = FakeMedia()
    request = job()
    task = asyncio.create_task(runtime.executor().execute_audio(request, media))
    await asyncio.sleep(0.04)
    await runtime.executor().cancel(request.job_id)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert child.returncode is not None
    await settle(runtime)
    assert (await runtime.health()).state is RuntimeHealthState.READY
    assert runtime._proc is not None and runtime._proc is not child
    assert not media.calls
    with pytest.raises(StyleBertRuntimeFailure):
        await runtime.start()
    await runtime.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["infer_exit", "malformed_header", "oversize_wav", "bad_ipc_epoch"]
)
async def test_inference_ipc_fault_fails_closed_and_reaps_without_staging(
    fault, tmp_path
):
    spec = make_spec(tmp_path, fault=fault)
    runtime = StyleBertOwnedManagedRuntime(config=spec)
    await runtime.start()
    media = FakeMedia()
    with pytest.raises(JobExecutionError):
        await runtime.executor().execute_audio(job(), media)
    assert not media.calls
    await settle(runtime)
    assert (await runtime.health()).state is RuntimeHealthState.READY
    await runtime.stop()


@pytest.mark.asyncio
async def test_invalid_pcm16_rejected_before_artifact_stage(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(
        config=make_spec(tmp_path, fault="noncanonical_wav")
    )
    await runtime.start()
    media = FakeMedia()
    with pytest.raises(JobExecutionError, match="invalid"):
        await runtime.executor().execute_audio(job(), media)
    assert not media.calls
    await runtime.release()


@pytest.mark.asyncio
async def test_unexpected_child_death_latches_health_supervisor(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path))
    await runtime.start()
    supervisor = RuntimeHealthSupervisor(
        runtime, interval_seconds=0.04, timeout_seconds=0.25
    )
    assert await supervisor.check()
    child = runtime._proc
    child.kill()
    await child.wait()
    assert not await supervisor.check()
    assert not supervisor.available
    assert (await runtime.health()).state is RuntimeHealthState.FAILED
    await supervisor.close()
    await runtime.stop()


@pytest.mark.parametrize(
    "changes",
    [
        {"device": "rocm"},
        {"device": "cuda"},
        {"gpu_uuid": "not-owned"},
        {"required_single_gpu_vram_mb": 10},
        {"interpreter_path": "relative"},
        {"runner_sha256": "private/unpinned"},
        {"rights_review_sha256": "not-approved"},
        {"required_host_ram_mb": 9000},
        {"inference_timeout_seconds": float("nan")},
        {"voice_rights_qualified": False},
        {"voice_rights_qualified": 1},
    ],
)
def test_unqualified_operator_config_fails_before_launch(changes, tmp_path):
    spec = make_spec(tmp_path)
    with pytest.raises(ValueError, match="configuration is invalid"):
        replace(spec, **changes)


@pytest.mark.asyncio
async def test_no_job_override_may_start_nonreviewed_model_or_style(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path))
    await runtime.start()
    with pytest.raises(StyleBertRuntimeFailure, match="not_allowed"):
        await runtime.synthesize(
            model=replace(runtime._config.adapter.model, model_id="foreign"),
            text="private phrase",
            speaker_id=1,
            style="Neutral",
        )
    with pytest.raises(StyleBertRuntimeFailure, match="not_allowed"):
        await runtime.synthesize(
            model=runtime._config.adapter.model,
            text="private phrase",
            speaker_id=999,
            style="Neutral",
        )
    assert (await runtime.health()).ready
    await runtime.release()


@pytest.mark.asyncio
async def test_changed_model_bytes_after_ready_latch_unavailable_before_new_claim(
    tmp_path,
):
    cfg = make_spec(tmp_path)
    runtime = StyleBertOwnedManagedRuntime(config=cfg)
    await runtime.start()
    assert (await runtime.health()).ready
    (Path(cfg.model_directory) / "style_vectors.npy").write_bytes(b"new-style-vectors")
    status = await runtime.health()
    assert status.state is RuntimeHealthState.FAILED and status.ready is False
    assert status.detail == "stylebert_artifact_drift"
    with pytest.raises(StyleBertRuntimeFailure, match="not_ready"):
        runtime.executor()
    await runtime.stop()


@pytest.mark.asyncio
async def test_stop_cancels_active_media_stage_before_terminal_result(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path))
    await runtime.start()
    cached = runtime.executor()
    media = FakeMedia()
    media.delay = True
    pending = asyncio.create_task(cached.execute_audio(job(), media))
    await asyncio.wait_for(media.started.wait(), 1)
    await runtime.stop()
    media.release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert runtime._proc is None
    assert not (await runtime.health()).ready


@pytest.mark.asyncio
async def test_cached_executor_does_not_admit_job_after_stop(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path))
    await runtime.start()
    cached = runtime.executor()
    await runtime.stop()
    with pytest.raises(StyleBertRuntimeFailure):
        await cached.execute_audio(job(), FakeMedia())


async def test_cancel_during_spawn_keeps_handle_until_child_reaped(tmp_path, monkeypatch):
    spec = replace(make_spec(tmp_path), boot_timeout_seconds=2, stop_timeout_seconds=0.1)
    runtime = StyleBertOwnedManagedRuntime(config=spec)
    spawn = asyncio.create_subprocess_exec
    child_exists, allow_return = asyncio.Event(), asyncio.Event()
    children = []

    async def delayed_spawn(*args, **kwargs):
        child = await spawn(*args, **kwargs)
        children.append(child)
        child_exists.set()
        await allow_return.wait()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", delayed_spawn)
    start = asyncio.create_task(runtime.start())
    try:
        await asyncio.wait_for(child_exists.wait(), 2)
        assert (await runtime.health()).state is RuntimeHealthState.STARTING
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start, 1)
        with pytest.raises(StyleBertRuntimeFailure, match="cleanup_uncertain"):
            await runtime.stop()
        assert not (await runtime.health()).ready
        with pytest.raises(StyleBertRuntimeFailure):
            await runtime.start()
    finally:
        allow_return.set()
        await runtime.release()
        await asyncio.gather(start, return_exceptions=True)
    assert len(children) == 1 and children[0].returncode is not None
    assert runtime._proc is None and runtime._pending_spawn_cleanup is None


@pytest.mark.asyncio
async def test_late_stage_receipt_after_cancel_cannot_publish_success(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path))
    await runtime.start()

    class SuppressCancelMedia(FakeMedia):
        async def stage_output(self, wav_bytes, *, max_bytes):
            self.started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                pass  # Simulate ambiguous stage outcome from a completed POST.
            return await super().stage_output(wav_bytes, max_bytes=max_bytes)

    media = SuppressCancelMedia()
    pending = asyncio.create_task(runtime.executor().execute_audio(job(), media))
    await asyncio.wait_for(media.started.wait(), 1)
    await runtime.stop()
    with pytest.raises(JobExecutionError) as error:
        await pending
    assert error.value.code == "audio_stage_failed"
    assert len(media.calls) == 1
    assert not (await runtime.health()).ready


@pytest.mark.asyncio
async def test_recovery_closes_admission_then_replaces_only_the_child(tmp_path):
    """#310 S5: a failed job no longer takes the profile offline until a Worker restart."""
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path, fault="infer_exit"))
    await runtime.start()
    first = runtime._proc
    assert runtime.recovery_window_seconds > runtime._config.boot_timeout_seconds
    with pytest.raises(JobExecutionError):
        await runtime.executor().execute_audio(job(), FakeMedia())
    health = await runtime.health()
    assert health.state is RuntimeHealthState.STARTING and health.metadata["recovering"] is True
    with pytest.raises(StyleBertRuntimeFailure):
        runtime.executor()  # no admission while the child is replaced
    await settle(runtime)
    assert (await runtime.health()).state is RuntimeHealthState.READY
    assert runtime._proc is not None and runtime._proc is not first
    await runtime.stop()


@pytest.mark.asyncio
async def test_repeated_failures_without_a_success_latch_failed(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path, fault="infer_exit"))
    await runtime.start()
    for _ in range(3):
        with pytest.raises(JobExecutionError):
            await runtime.executor().execute_audio(job(), FakeMedia())
        await settle(runtime)
        assert (await runtime.health()).state is RuntimeHealthState.READY
    with pytest.raises(JobExecutionError):
        await runtime.executor().execute_audio(job(), FakeMedia())
    health = await runtime.health()
    assert health.state is RuntimeHealthState.FAILED and health.detail == "stylebert_recovery_exhausted"
    assert runtime._proc is None
    await runtime.stop()


@pytest.mark.asyncio
async def test_a_successful_job_resets_the_failure_count(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path))
    await runtime.start()
    runtime._recovery_failures = 2
    await runtime.executor().execute_audio(job(), FakeMedia())
    assert runtime._recovery_failures == 0
    await runtime.stop()


@pytest.mark.asyncio
async def test_stop_during_recovery_leaves_no_child(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path, fault="infer_exit"))
    await runtime.start()
    with pytest.raises(JobExecutionError):
        await runtime.executor().execute_audio(job(), FakeMedia())
    await runtime.stop()
    assert runtime._proc is None and runtime._startup is None
    assert (await runtime.health()).state is not RuntimeHealthState.READY


def test_clear_private_home_empties_contents_without_following_links(tmp_path):
    from types import SimpleNamespace
    from tsumgi.runtime.providers.style_bert_vits2_managed import _clear_private_home
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("x")
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    (home / ".local" / "share").mkdir(parents=True)
    (home / ".local" / "share" / "state").write_text("y")
    (home / ".local" / "share").chmod(0o500)
    (home / "link").symlink_to(outside)
    (home / "file").write_text("z")
    spec = SimpleNamespace(jvnv_inputs=SimpleNamespace(private_home=str(home)))
    _clear_private_home(spec)
    assert list(home.iterdir()) == [] and (outside / "keep").read_text() == "x"
    home.chmod(0o755)
    with pytest.raises(StyleBertRuntimeFailure):
        _clear_private_home(spec)
    _clear_private_home(SimpleNamespace(jvnv_inputs=None))


async def standby_done(runtime):
    task = runtime._standby_task
    if task is not None:
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_standby_child_takes_over_without_a_gap_and_the_old_one_is_retired(tmp_path):
    """The next child boots while the first serves; the switch never closes admission."""
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path, recycle=2))
    await runtime.start()
    first = runtime._proc
    media = FakeMedia()
    await runtime.executor().execute_audio(job(), media)
    assert runtime._proc is first
    await runtime.executor().execute_audio(job(), media)  # the 2nd job starts the standby
    health = await runtime.health()
    assert health.state is RuntimeHealthState.READY and "recovering" not in health.metadata
    runtime.executor()  # admission stayed open while the standby boots
    await standby_done(runtime)
    assert (await runtime.health()).ready
    assert runtime._proc is not None and runtime._proc is not first
    assert first.returncode is not None  # the old child is gone
    assert runtime._recovery_failures == 0 and runtime._jobs_since_boot == 0
    await runtime.executor().execute_audio(job(), media)  # served by the new child
    assert len(media.calls) == 3
    await runtime.stop()
    assert runtime._proc is None


@pytest.mark.asyncio
async def test_failed_standby_boot_leaves_the_serving_child_and_retries_later(tmp_path, monkeypatch):
    from dataclasses import replace
    (tmp_path / "a").mkdir()
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path / "a", recycle=8))
    (tmp_path / "b").mkdir()
    bad = make_spec(tmp_path / "b", fault="boot_exit")
    monkeypatch.setattr(runtime, "_standby_config", lambda: replace(bad, recycle_after_jobs=0))
    await runtime.start()
    first = runtime._proc
    media = FakeMedia()
    for _ in range(8):
        await runtime.executor().execute_audio(job(), media)
    await standby_done(runtime)
    assert (await runtime.health()).ready and runtime._proc is first and first.returncode is None
    assert runtime._jobs_since_boot == 3  # retried after _STANDBY_RETRY_JOBS more jobs, not at once
    await runtime.executor().execute_audio(job(), media)  # still serves
    await runtime.stop()


@pytest.mark.asyncio
async def test_stop_during_standby_boot_leaves_no_child(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path, recycle=1))
    await runtime.start()
    await runtime.executor().execute_audio(job(), FakeMedia())
    assert runtime._standby_task is not None
    await runtime.stop()
    assert runtime._proc is None and runtime._standby_task.done()


@pytest.mark.asyncio
async def test_in_place_recycle_is_the_fallback_without_a_second_home(tmp_path, monkeypatch):
    monkeypatch.setattr(StyleBertOwnedManagedRuntime, "_standby_config", lambda self: None)
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path, recycle=2))
    await runtime.start()
    first = runtime._proc
    media = FakeMedia()
    await runtime.executor().execute_audio(job(), media)
    await runtime.executor().execute_audio(job(), media)  # the second reply is still delivered
    assert len(media.calls) == 2
    health = await runtime.health()
    assert health.state is RuntimeHealthState.STARTING and health.metadata["recovering"] is True
    await settle(runtime)
    assert (await runtime.health()).state is RuntimeHealthState.READY
    assert runtime._proc is not None and runtime._proc is not first
    assert runtime._recovery_failures == 0 and runtime._jobs_since_boot == 0
    await runtime.stop()


@pytest.mark.asyncio
async def test_no_recycling_when_the_limit_is_zero_and_bad_limits_are_refused(tmp_path):
    runtime = StyleBertOwnedManagedRuntime(config=make_spec(tmp_path))
    await runtime.start()
    first = runtime._proc
    for _ in range(3):
        await runtime.executor().execute_audio(job(), FakeMedia())
    assert runtime._proc is first and (await runtime.health()).ready
    await runtime.stop()
    for index, bad in enumerate((-1, True, 100_001)):
        (tmp_path / f"b{index}").mkdir()
        with pytest.raises(ValueError):
            make_spec(tmp_path / f"b{index}", recycle=bad)
