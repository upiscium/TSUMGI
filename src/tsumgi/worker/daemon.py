"""tsumgi-worker service entrypoint."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import re
from urllib.parse import urlsplit
import signal
import tomllib
from typing import Any
from uuid import uuid4

import uvicorn

from ..contracts import AcceleratorDevice, ResourceShape, WorkerSpec
from ..serving import (
    ServingDeploymentDeclaration,
    WorkerServingAdvertisement,
)
from ..gateway.audio import SPEECH_OPERATION_SCHEMA, TRANSCRIPTION_OPERATION_SCHEMA
from ..gateway.embedding import EMBEDDING_OPERATION_SCHEMA
from ..gateway.decision import DECISION_OPERATION_SCHEMA
from ..runtime.providers.dual_llama_cpp import (
    DUAL_LLAMA_CPP_PROVIDER_ID, DualLlamaCppProviderConfig,
)
from ..runtime.providers.voicevox import VOICEVOX_PROVIDER_ID
from ..runtime.providers.style_bert_vits2 import STYLE_BERT_VITS2_PROVIDER_ID
from ..runtime.providers.parakeet_manifest import PROVIDER_ID as PARAKEET_PROVIDER_ID
from ..runtime.providers.faster_whisper_manifest import PROVIDER_ID as FASTER_WHISPER_PROVIDER_ID
from ..runtime import (
    RuntimeDeploymentSpec,
    RuntimeHealth,
    RuntimeHealthState,
    RuntimeLifecycleManager,
    discover_runtime_host_facts,
    managed_runtime_from_deployment,
)
from .client import ControlClient
from .health import create_health_app
from .supervision import RuntimeHealthSupervisor
from .telemetry import WorkerTelemetry, runtime_summary
from .runtime import (
    WorkerRuntime,
    load_executor,
    require_exact_gpu_set,
    require_audio_executor,
    require_executor_capabilities,
    require_executor_serving_features,
    require_isolated_gpu_access,
)


_OWNED_CPU_SPEECH = frozenset({VOICEVOX_PROVIDER_ID, STYLE_BERT_VITS2_PROVIDER_ID})
_OWNED_AUDIO = _OWNED_CPU_SPEECH | {PARAKEET_PROVIDER_ID, FASTER_WHISPER_PROVIDER_ID}


def _load_toml(path: str) -> dict[str, Any]:
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def _manifest_json(handle):
    duplicate = False

    def object_pairs(pairs):
        nonlocal duplicate
        obj = dict(pairs)
        duplicate |= len(obj) != len(pairs)
        return obj

    data = json.load(handle, object_pairs_hook=object_pairs)
    return data, duplicate


def _canonical_subset(actual, expected) -> bool:
    """Optional fields may be omitted, not silently ignored or type-coerced."""
    if type(actual) is not type(expected):
        return False
    if isinstance(expected, dict):
        return actual.keys() <= expected.keys() and all(
            _canonical_subset(v, expected[k]) for k, v in actual.items()
        )
    return actual == expected


def _load_runtime_deployment(path: str) -> RuntimeDeploymentSpec:
    try:
        with open(path, encoding="utf-8") as handle:
            value, duplicate = _manifest_json(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"cannot load runtime deployment manifest: {path}"
        ) from exc
    if not isinstance(value, dict):
        raise RuntimeError("runtime deployment manifest must contain an object")
    try:
        deployment = RuntimeDeploymentSpec.from_dict(value)
        if deployment.provider_id in _OWNED_AUDIO and (
            duplicate or not _canonical_subset(value, deployment.to_dict())
        ):
            raise ValueError("ambiguous owned speech runtime declaration")
        return deployment
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("runtime deployment manifest is invalid") from exc


def _load_serving_deployment(path: str) -> ServingDeploymentDeclaration:
    try:
        with open(path, encoding="utf-8") as handle:
            value, duplicate = _manifest_json(handle)
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("cannot load serving deployment manifest") from exc
    if not isinstance(value, dict):
        raise RuntimeError("serving deployment manifest must contain an object")
    try:
        serving = ServingDeploymentDeclaration.from_dict(value)
        if serving.deployment.provider_id in _OWNED_AUDIO and (
            duplicate or value.keys() - {"schema_version", "deployment", "contracts"}
            or any(type(item) is not dict or item.keys() != {"contract", "serving_contract_revision"}
                   for item in value["contracts"])
        ):
            raise ValueError("ambiguous owned speech serving declaration")
        return serving
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("serving deployment manifest is invalid") from exc


def _build_serving_advertisement(
    declaration: ServingDeploymentDeclaration,
    *,
    spec: WorkerSpec,
    runtime_deployment: RuntimeDeploymentSpec | None,
) -> WorkerServingAdvertisement:
    if (
        runtime_deployment is not None
        and declaration.deployment.provider_id != runtime_deployment.provider_id
    ):
        raise RuntimeError(
            "serving deployment provider does not match runtime deployment"
        )
    if runtime_deployment is not None and runtime_deployment.provider_id == DUAL_LLAMA_CPP_PROVIDER_ID:
        frozen = DualLlamaCppProviderConfig(**dict(runtime_deployment.provider_config))
        if declaration.deployment.model_artifact_sha256 != "sha256:" + frozen.bundle_sha256:
            raise RuntimeError("dual serving declaration does not bind both pinned models")
        observed_contracts = [
            (contract.capability, contract.operation_schema, contract.semantic_revision)
            for contract in declaration.contracts
        ]
        expected_contracts = {
            ("text.embed", EMBEDDING_OPERATION_SCHEMA, frozen.embedding_space_id),
            ("decision.system_one", DECISION_OPERATION_SCHEMA, frozen.decision_semantics_id),
        }
        if len(observed_contracts) != 2 or set(observed_contracts) != expected_contracts:
            raise RuntimeError("dual serving contracts do not match pinned child semantics")
    contract_capabilities = frozenset(
        contract.capability for contract in declaration.contracts
    )
    if not contract_capabilities.issubset(spec.capabilities):
        raise RuntimeError(
            "serving deployment capability is not advertised by Worker"
        )
    return declaration.advertisement(epoch=str(uuid4()))


def _build_spec(section: dict[str, Any]) -> WorkerSpec:
    gpu_uuids = tuple(str(item) for item in section.get("gpu_uuids", ()))
    capabilities = frozenset(str(item) for item in section.get("capabilities", ()))
    labels = {str(key): str(value) for key, value in dict(section.get("labels") or {}).items()}
    accelerators = tuple(
        AcceleratorDevice(
            uuid=str(item["uuid"]),
            memory_mb=int(item["memory_mb"]),
            compute_capability=item.get("compute_capability"),
            device_class=item.get("device_class"),
        )
        for item in section.get("accelerators", ())
    )
    return WorkerSpec(
        worker_id=str(section["id"]),
        worker_class=str(section["class"]),
        resources=ResourceShape(
            gpu_count=int(section.get("gpu_count", len(gpu_uuids))),
            total_vram_mb=int(section.get("total_vram_mb", 0)),
            max_single_gpu_vram_mb=int(section.get("max_single_gpu_vram_mb", 0)),
        ),
        gpu_uuids=gpu_uuids,
        accelerators=accelerators,
        capabilities=capabilities,
        labels=labels,
        gpu_parent_id=section.get("gpu_parent_id"),
        gpu_budget_mb=section.get("gpu_budget_mb"),
    )


def _build_telemetry(
    worker_section: dict[str, Any],
    spec: WorkerSpec,
    deployment: RuntimeDeploymentSpec | None,
) -> WorkerTelemetry | None:
    """Heartbeat telemetry; ``telemetry_interval_seconds = 0`` disables it."""
    interval = float(worker_section.get("telemetry_interval_seconds", 30.0))
    if interval <= 0:
        return None
    # Display-only: anything missing from the deployment stays out of the
    # summary instead of stopping the Worker.
    runtime = runtime_summary(
        getattr(deployment, "provider_id", None),
        getattr(deployment, "provider_config", None),
        getattr(getattr(getattr(deployment, "demand", None), "model", None), "model_ref", None),
    )
    return WorkerTelemetry(
        gpu_uuids=spec.gpu_uuids,
        runtime=runtime,
        interval_seconds=interval,
        # Same resolution as the GPU preflight.
        nvidia_smi=os.environ.get(
            "TSUMGI_NVIDIA_SMI",
            str(worker_section.get("nvidia_smi_command", "nvidia-smi")),
        ),
    )


def _run_gpu_preflight(
    spec: WorkerSpec,
    worker_section: dict[str, Any],
) -> None:
    if not spec.gpu_uuids or not bool(
        worker_section.get("gpu_preflight", True)
    ):
        return

    nvidia_smi_command = os.environ.get(
        "TSUMGI_NVIDIA_SMI",
        str(worker_section.get("nvidia_smi_command", "nvidia-smi")),
    ).strip()
    preflight_mode = os.environ.get(
        "TSUMGI_GPU_PREFLIGHT_MODE",
        "exact-visible",
    ).strip()

    if preflight_mode == "exact-visible":
        require_exact_gpu_set(
            spec.gpu_uuids,
            command=nvidia_smi_command,
        )
        return

    if preflight_mode == "isolated-access":
        reviewed_map_path = os.environ.get(
            "TSUMGI_GPU_DEVICE_MAP",
            "",
        ).strip()
        if not reviewed_map_path:
            raise RuntimeError(
                "isolated-access GPU preflight requires "
                "TSUMGI_GPU_DEVICE_MAP"
            )
        require_isolated_gpu_access(
            spec.gpu_uuids,
            reviewed_map_path=reviewed_map_path,
            command=nvidia_smi_command,
            cuda_visible_devices=os.environ.get("CUDA_VISIBLE_DEVICES"),
        )
        return

    raise RuntimeError(
        "TSUMGI_GPU_PREFLIGHT_MODE must be "
        "exact-visible or isolated-access"
    )


def _require_audio_serving_contracts(
    spec: WorkerSpec,
    declaration: ServingDeploymentDeclaration | None,
) -> None:
    """Require reviewed configuration, not provider qualification or readiness."""
    for capability, operation_schema in (
        ("audio.synthesize", SPEECH_OPERATION_SCHEMA),
        ("audio.transcribe", TRANSCRIPTION_OPERATION_SCHEMA),
    ):
        if capability not in spec.capabilities:
            continue
        if declaration is None:
            raise RuntimeError("audio capabilities require a reviewed serving manifest")
        contracts = tuple(
            contract for contract in declaration.contracts
            if contract.capability == capability
        )
        if len(contracts) != 1 or contracts[0].operation_schema != operation_schema:
            raise RuntimeError(
                "audio capability requires exactly one matching serving operation contract"
            )


_AUDIO_CAPABILITIES = frozenset(("audio.synthesize", "audio.transcribe"))
_AUDIO_MANAGED_ONLY_ERROR = "audio capabilities require a reviewed managed runtime manifest"
_AUDIO_READY_ERROR = "audio managed runtime readiness is unconfirmed"


def _require_audio_managed_only(
    spec: WorkerSpec, *, executor_factory: str, runtime_manifest: str,
) -> None:
    """Reject an unsupervised audio factory before host/Control effects.

    The existing executor capability/feature checks describe a shape; they
    do not prove engine/model identity, process ownership, or health.
    A managed manifest is required, but alone is NOT readiness evidence.
    """
    if spec.capabilities & _AUDIO_CAPABILITIES and (
        executor_factory or not runtime_manifest
    ):
        raise RuntimeError(_AUDIO_MANAGED_ONLY_ERROR)


def _require_audio_ready_health(spec: WorkerSpec, health: RuntimeHealth) -> None:
    """Audio registration needs a coherent READY snapshot, not only ready=True.

    RuntimeHealthSupervisor independently probes the owned runtime before the
    Worker registers. This early check closes the inconsistent-health branch
    of RuntimeLifecycleManager.ensure_ready without modifying non-audio
    lifecycle behavior in this source-only slice.
    """
    if not spec.capabilities & _AUDIO_CAPABILITIES:
        return
    if (type(health) is not RuntimeHealth
            or health.state is not RuntimeHealthState.READY
            or health.ready is not True):
        raise RuntimeError(_AUDIO_READY_ERROR)


def _require_dual_serving_manifest(
    deployment: RuntimeDeploymentSpec,
    declaration: ServingDeploymentDeclaration | None,
) -> None:
    if (getattr(deployment, "provider_id", None) == DUAL_LLAMA_CPP_PROVIDER_ID
            and declaration is None):
        raise RuntimeError("dual runtime requires a reviewed serving manifest")


def _require_runtime_concurrency(
    deployment: RuntimeDeploymentSpec,
    max_concurrency: int,
) -> None:
    if (getattr(deployment, "provider_id", None) == DUAL_LLAMA_CPP_PROVIDER_ID
            and max_concurrency != 1):
        raise RuntimeError("dual runtime requires max_concurrency=1")


def _audio_control_url_ok(value) -> bool:
    """The Control an owned audio Worker may talk to.

    The local loopback over http, as before, or a plain https authority like the other Workers use
    (TLS to the site's Control address; no user info, path, query or fragment).
    """
    text = str(value)
    local = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", text)
    if local is not None:
        return int(local[1]) <= 65535
    try:
        parsed = urlsplit(text)
        port = parsed.port
    except ValueError:
        return False
    host = parsed.hostname or ""
    return (parsed.scheme == "https" and text == "https://" + host + ("" if port is None else f":{port}")
            and len(host) <= 253
            and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*", host) is not None
            and (port is None or 1 <= port <= 65535))


def _require_owned_speech_worker(deployment, declaration, spec, section) -> None:
    # Explicit owned CPU lanes only. Never substitute the other synth provider.
    provider = getattr(deployment, "provider_id", None)
    serving_id = getattr(getattr(declaration, "deployment", None), "provider_id", None)
    if provider not in _OWNED_CPU_SPEECH and serving_id not in _OWNED_CPU_SPEECH:
        return
    slots = section.get("max_concurrency", 1)
    if (provider != serving_id or spec.capabilities != {"audio.synthesize"}
            or spec.resources != ResourceShape() or spec.gpu_uuids or spec.accelerators
            or type(slots) is not int or slots != 1
            or not _audio_control_url_ok(section["control_url"])
            or section.get("health_host", "127.0.0.1") != "127.0.0.1"):
        raise RuntimeError("owned speech requires matching manifests and a dedicated loopback CPU Worker")


def _require_parakeet_worker(deployment, declaration, spec, section, runtime_section) -> None:
    provider = getattr(deployment, "provider_id", None)
    serving_id = getattr(getattr(declaration, "deployment", None), "provider_id", None)
    if PARAKEET_PROVIDER_ID not in (provider, serving_id):
        return
    local = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})", str(section["control_url"]))
    slots = section.get("max_concurrency", 1)
    if (provider != serving_id or spec.capabilities != {"audio.transcribe"}
            or spec.resources.gpu_count != 1 or len(spec.gpu_uuids) != 1
            or type(slots) is not int or slots != 1
            or section.get("gpu_preflight", True) is not True
            or local is None or int(local[1]) > 65535
            or section.get("health_host", "127.0.0.1") != "127.0.0.1"
            or "parakeet_trial" in runtime_section):
        raise RuntimeError("Parakeet requires matching manifests and a dedicated loopback single-GPU Worker")


def _require_faster_whisper_worker(deployment, declaration, spec, section) -> None:
    provider = getattr(deployment, "provider_id", None)
    serving_id = getattr(getattr(declaration, "deployment", None), "provider_id", None)
    if FASTER_WHISPER_PROVIDER_ID not in (provider, serving_id):
        return
    slots = section.get("max_concurrency", 1)
    if (provider != serving_id or spec.capabilities != {"audio.transcribe"}
            or spec.resources.gpu_count != 1 or len(spec.gpu_uuids) != 1
            or type(slots) is not int or slots != 1
            or section.get("gpu_preflight", True) is not True
            or not _audio_control_url_ok(section["control_url"])
            or section.get("health_host", "127.0.0.1") != "127.0.0.1"):
        raise RuntimeError("Faster-Whisper requires matching manifests and a dedicated loopback single-GPU Worker")


async def run_worker(
    config_path: str,
    runtime_manifest_path: str | None = None,
    serving_manifest_path: str | None = None,
) -> None:
    config = _load_toml(config_path)
    worker_section = dict(config.get("worker") or {})
    executor_section = dict(config.get("executor") or {})
    runtime_section = dict(config.get("runtime") or {})
    serving_section = dict(config.get("serving") or {})

    required = ("id", "class", "control_url")
    missing = [name for name in required if not worker_section.get(name)]
    if missing:
        raise RuntimeError(f"missing worker configuration: {', '.join(missing)}")

    executor_factory = str(executor_section.get("factory", "")).strip()
    runtime_manifest = (
        str(runtime_manifest_path).strip()
        if runtime_manifest_path is not None
        else str(runtime_section.get("manifest", "")).strip()
    )
    if bool(executor_factory) == bool(runtime_manifest):
        raise RuntimeError(
            "configure exactly one of executor.factory or runtime.manifest"
        )
    serving_manifest = (
        str(serving_manifest_path).strip()
        if serving_manifest_path is not None
        else str(serving_section.get("manifest", "")).strip()
    )
    serving_declaration = (
        None
        if not serving_manifest
        else _load_serving_deployment(serving_manifest)
    )

    worker_token = os.environ.get("TSUMGI_WORKER_TOKEN", "")
    if not worker_token:
        raise RuntimeError("TSUMGI_WORKER_TOKEN is required")

    spec = _build_spec(worker_section)

    _require_audio_serving_contracts(spec, serving_declaration)
    _require_audio_managed_only(
        spec, executor_factory=executor_factory, runtime_manifest=runtime_manifest,
    )
    deployment = _load_runtime_deployment(runtime_manifest) if runtime_manifest else None
    _require_owned_speech_worker(deployment, serving_declaration, spec, worker_section)
    _require_parakeet_worker(deployment, serving_declaration, spec, worker_section, runtime_section)
    _require_faster_whisper_worker(deployment, serving_declaration, spec, worker_section)
    _run_gpu_preflight(spec, worker_section)

    client = ControlClient(
        str(worker_section["control_url"]),
        worker_token,
        timeout_seconds=float(worker_section.get("request_timeout_seconds", 10.0)),
    )
    runtime_manager: RuntimeLifecycleManager | None = None
    supervisor: RuntimeHealthSupervisor | None = None

    try:
        if deployment is not None:
            _require_runtime_concurrency(
                deployment, int(worker_section.get("max_concurrency", 1)),
            )
            _require_dual_serving_manifest(deployment, serving_declaration)
            managed_runtime = managed_runtime_from_deployment(
                deployment,
                worker=spec,
                host=discover_runtime_host_facts(),
                serving=serving_declaration,
            )
            runtime_manager = RuntimeLifecycleManager(managed_runtime)
            health = await runtime_manager.ensure_ready(
                timeout_seconds=float(
                    runtime_section.get("startup_timeout_seconds", 600.0)
                )
            )
            _require_audio_ready_health(spec, health)
            executor = managed_runtime.executor()
            supervisor = RuntimeHealthSupervisor(
                managed_runtime,
                lifecycle=runtime_manager,
                shutdown_timeout_seconds=float(runtime_section.get("shutdown_timeout_seconds", 60.0)),
            )
        else:
            executor = load_executor(
                executor_factory,
                dict(executor_section.get("settings") or {}),
            )

        require_executor_capabilities(executor, spec.capabilities)
        require_audio_executor(executor, spec.capabilities)
        if serving_declaration is not None:
            require_executor_serving_features(executor, serving_declaration)
        serving = (
            None
            if serving_declaration is None
            else _build_serving_advertisement(
                serving_declaration,
                spec=spec,
                runtime_deployment=deployment,
            )
        )

        worker_runtime = WorkerRuntime(
            spec=spec,
            max_concurrency=int(worker_section.get("max_concurrency", 1)),
            executor=executor,
            client=client,
            runtime_supervisor=supervisor,
            serving=serving,
            poll_interval_seconds=float(
                worker_section.get("poll_interval_seconds", 1.0)
            ),
            heartbeat_interval_seconds=float(
                worker_section.get("heartbeat_interval_seconds", 5.0)
            ),
            telemetry=_build_telemetry(worker_section, spec, deployment),
        )
        telemetry_stop = asyncio.Event()

        health_config = uvicorn.Config(
            create_health_app(worker_runtime),
            host=str(worker_section.get("health_host", "127.0.0.1")),
            port=int(worker_section.get("health_port", 9100)),
            log_level="warning",
            access_log=False,
        )
        health_server = uvicorn.Server(health_config)
        health_server.install_signal_handlers = lambda: None

        loop = asyncio.get_running_loop()
        stop_signal = asyncio.Event()
        drain_signal = asyncio.Event()

        def request_shutdown() -> None:
            stop_signal.set()

        def request_drain() -> None:
            worker_runtime.request_drain()
            drain_signal.set()

        for signal_name in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(signal_name, request_shutdown)
            except NotImplementedError:
                pass

        sigusr1 = getattr(signal, "SIGUSR1", None)
        if sigusr1 is not None:
            try:
                loop.add_signal_handler(sigusr1, request_drain)
            except NotImplementedError:
                pass

        async def drain_signal_loop() -> None:
            while True:
                await drain_signal.wait()
                drain_signal.clear()
                with contextlib.suppress(Exception):
                    await worker_runtime.drain()

        worker_task = asyncio.create_task(
            worker_runtime.run_forever(),
            name="tsumgi-worker",
        )
        health_task = asyncio.create_task(
            health_server.serve(),
            name="tsumgi-worker-health",
        )
        signal_task = asyncio.create_task(
            stop_signal.wait(),
            name="tsumgi-worker-signal",
        )
        drain_task = asyncio.create_task(
            drain_signal_loop(),
            name="tsumgi-worker-drain-signal",
        )
        telemetry = getattr(worker_runtime, "telemetry", None)
        telemetry_task = asyncio.create_task(
            telemetry.run(telemetry_stop) if telemetry is not None else telemetry_stop.wait(),
            name="tsumgi-worker-telemetry",
        )

        try:
            done, _ = await asyncio.wait(
                {worker_task, health_task, signal_task},
                return_when=asyncio.FIRST_COMPLETED,
            )

            if worker_task in done:
                exc = worker_task.exception()
                if exc is not None:
                    raise exc

            if health_task in done:
                exc = health_task.exception()
                if exc is not None:
                    raise exc

            forced_cancel = False
            if signal_task in done and worker_runtime.registered:
                with contextlib.suppress(Exception):
                    await worker_runtime.drain()

                grace = float(
                    worker_section.get("shutdown_grace_seconds", 30.0)
                )
                deadline = loop.time() + max(grace, 0.0)
                while (
                    worker_runtime.active_job_id is not None
                    and loop.time() < deadline
                ):
                    await asyncio.sleep(0.1)

                if worker_runtime.active_job_id is not None:
                    # WorkerRuntime owns cancellation and joins the execution
                    # task; invoking the hook here too would cancel twice.
                    forced_cancel = True

            worker_runtime.request_stop()
            health_server.should_exit = True

            if forced_cancel and not worker_task.done():
                worker_task.cancel()

            await asyncio.gather(
                worker_task,
                health_task,
                return_exceptions=True,
            )
        finally:
            # A registration/transport/protocol failure must not leave the
            # sibling health server or a claimed execution alive in-process.
            worker_runtime.request_stop()
            health_server.should_exit = True
            telemetry_stop.set()
            tasks = (worker_task, health_task, signal_task, drain_task, telemetry_task)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        try:
            await client.aclose()
        finally:
            if runtime_manager is not None:
                await runtime_manager.shutdown_owned(
                    timeout_seconds=float(runtime_section.get("shutdown_timeout_seconds", 60.0))
                )


def main() -> None:
    parser = argparse.ArgumentParser(prog="tsumgi-worker")
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "--runtime-manifest",
        help=(
            "optional RuntimeProvider deployment manifest; overrides "
            "[runtime].manifest in worker configuration"
        ),
    )
    parser.add_argument(
        "--serving-manifest",
        help=(
            "optional reviewed serving deployment manifest; overrides "
            "[serving].manifest in worker configuration"
        ),
    )
    args = parser.parse_args()
    asyncio.run(
        run_worker(
            args.config,
            runtime_manifest_path=args.runtime_manifest,
            serving_manifest_path=args.serving_manifest,
        )
    )


if __name__ == "__main__":
    main()
