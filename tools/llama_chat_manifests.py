"""Generate the llama.cpp single-GPU chat Worker files for one host (operator tool, not packaged).

Run it on the Worker host, as root, with the installed tsumgi Python. It writes runtime.json, serving.json,
catalog-entry.json, execution.json and worker.toml into the output directory; add catalog-entry.json to the
Control chat catalog. Modelled on tools/strata_multigpu_manifests.py."""
import argparse, hashlib, json, subprocess, sys
from pathlib import Path
from tsumgi import ResourceShape, WorkerSpec
from tsumgi.gateway.chat import CHAT_OPERATION_SCHEMA, LLAMA_CPP_CHAT_ADAPTER, ChatGatewayProfile
from tsumgi.runtime import (ExecutionDemand, GPUTopology, ModelDemand, ModelTopology, ResidencyPolicy,
                            RuntimeCompatibilityContext)
from tsumgi.runtime.deployment import build_runtime_deployment_spec, discover_runtime_host_facts
from tsumgi.runtime.providers.llama_cpp import LlamaCppProvider, LlamaCppProviderConfig
from tsumgi.serving import (DeploymentIdentity, LogicalServingProfile, ServingContract,
                            ServingDeploymentDeclaration, resolve_profile)

def sha(b): return "sha256:" + hashlib.sha256(b).hexdigest()
def canonical(v): return json.dumps(v, sort_keys=True, separators=(",", ":")).encode()
def file_sha(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for blk in iter(lambda: f.read(1 << 24), b""):
            h.update(blk)
    return h.hexdigest()

ap = argparse.ArgumentParser()
ap.add_argument("out_dir"); ap.add_argument("worker_id"); ap.add_argument("control_url")
ap.add_argument("model_path"); ap.add_argument("runtime_profile"); ap.add_argument("evidence")
ap.add_argument("profile_id"); ap.add_argument("--quantization", required=True)
ap.add_argument("--context", type=int, default=12288); ap.add_argument("--output-tokens", type=int, default=2048)
ap.add_argument("--request-timeout", type=int, default=300); ap.add_argument("--health-port", type=int, default=9100)
a = ap.parse_args()

smi = [l.split(", ") for l in subprocess.run(
    ["nvidia-smi", "--query-gpu=uuid,memory.total,compute_cap,name", "--format=csv,noheader,nounits"],
    capture_output=True, text=True, check=True).stdout.strip().splitlines()]
if len(smi) != 1:
    raise SystemExit(f"expected exactly one visible GPU, found {len(smi)}")
uuid, vram, cc, device = smi[0][0], int(smi[0][1]), smi[0][2].strip(), smi[0][3].strip()

server = str(Path(a.runtime_profile).resolve() / "bin" / "llama-server")
model_sha = file_sha(a.model_path)
cfg = LlamaCppProviderConfig(
    executable=a.runtime_profile.rstrip("/") + "/bin/llama-server", package_reference=a.runtime_profile,
    context_size=a.context, gpu_layers="all", jinja=True, request_timeout_seconds=float(a.request_timeout),
    startup_timeout_seconds=300.0)
worker = WorkerSpec(worker_id=a.worker_id, worker_class="gpu-single",
                    resources=ResourceShape(gpu_count=1, total_vram_mb=vram, max_single_gpu_vram_mb=vram),
                    gpu_uuids=(uuid,), capabilities=frozenset({"llm.chat"}))
size_mb = Path(a.model_path).stat().st_size // (1 << 20)
demand = ExecutionDemand(
    model=ModelDemand(model_ref=a.model_path, model_format="gguf", topology=ModelTopology.DENSE,
                      estimated_size_mb=size_mb, metadata={"sha256": model_sha}),
    residency_policy=ResidencyPolicy.VRAM_ONLY, gpu_topology=GPUTopology.SINGLE_GPU,
    min_gpu_count=1, min_single_gpu_vram_mb=size_mb + 2048, min_total_vram_mb=size_mb + 2048)
provider = LlamaCppProvider(cfg)
ctx = RuntimeCompatibilityContext(worker=worker, host=discover_runtime_host_facts(), demand=demand)
rep = provider.compatibility(ctx)
if not rep.compatible:
    raise SystemExit("incompatible: " + "; ".join(r.code for r in rep.reasons if r.blocking))
runtime_spec = build_runtime_deployment_spec(provider, ctx)

alias = a.profile_id
execution = {"provider": "llama-cpp", "context_size": a.context, "gpu_layers": "all", "jinja": True,
             "parallel": 1, "model_alias": alias, "thinking": False}
runtime_id = {"llama_server_sha256": file_sha(server), "profile": Path(a.runtime_profile).resolve().name}
adapter_src = Path(sys.modules[LlamaCppProvider.__module__].__file__).read_bytes()
deployment = DeploymentIdentity(
    provider_id="llama-cpp", runtime_artifact_sha256=sha(canonical(runtime_id)),
    adapter_artifact_sha256=sha(adapter_src), model_artifact_sha256="sha256:" + model_sha,
    execution_config_sha256=sha(canonical(execution)), quantization=a.quantization,
    tokenizer_artifact_sha256="sha256:" + model_sha, template_artifact_sha256="sha256:" + model_sha)
limits = {"input_tokens": a.context - a.output_tokens, "output_tokens": a.output_tokens,
          "total_tokens": a.context, "request_bytes": 262144}
contract = ServingContract(deployment_revision=deployment.revision, capability="llm.chat",
                           operation_schema=CHAT_OPERATION_SCHEMA,
                           validation_evidence_sha256=sha(Path(a.evidence).read_bytes()),
                           features=frozenset({"tools"}), limits=limits)
profile = LogicalServingProfile(profile_id=a.profile_id, deployment_revision=deployment.revision,
                                serving_contract_revision=contract.revision, capability="llm.chat",
                                operation_schema=CHAT_OPERATION_SCHEMA, required_features=frozenset({"tools"}), limits={})
gp = ChatGatewayProfile(resolved=resolve_profile(profile, contract, deployment), adapter_id=LLAMA_CPP_CHAT_ADAPTER,
                        request_timeout_seconds=a.request_timeout, max_attempts=1, owned_by="tsumgi", created=0)
entry = {"adapter_id": gp.adapter_id, "request_timeout_seconds": gp.request_timeout_seconds,
         "max_attempts": gp.max_attempts, "owned_by": gp.owned_by, "created": gp.created,
         "deployment": deployment.to_dict(), "contract": contract.to_dict(), "profile": profile.to_dict()}
out = Path(a.out_dir); out.mkdir(parents=True, exist_ok=True)
def write(n, v): (out / n).write_text(json.dumps(v, indent=2, sort_keys=True) + "\n")
rt = runtime_spec.to_dict()
rt["setup_intent"]["configuration"]["model_alias"] = alias
write("runtime.json", rt)
write("serving.json", ServingDeploymentDeclaration(deployment=deployment, contracts=(contract,)).to_dict())
write("catalog-entry.json", entry)
write("execution.json", execution)
(out / "worker.toml").write_text(f'''[worker]
id = "{a.worker_id}"
class = "gpu-single"
control_url = "{a.control_url}"
capabilities = ["llm.chat"]
gpu_uuids = ["{uuid}"]
gpu_count = 1
total_vram_mb = {vram}
max_single_gpu_vram_mb = {vram}
max_concurrency = 1
gpu_preflight = true
health_host = "127.0.0.1"
health_port = {a.health_port}
heartbeat_interval_seconds = 1.0
poll_interval_seconds = 0.1

[worker.labels]
"gpu.compute_capability.min" = "{cc}"
"serving.role" = "level2-fast"

[[worker.accelerators]]
uuid = "{uuid}"
memory_mb = {vram}
compute_capability = "{cc}"
device_class = "{device}"

[runtime]
manifest = "{out}/runtime.json"
startup_timeout_seconds = 300
shutdown_timeout_seconds = 60

[serving]
manifest = "{out}/serving.json"
''')
print("deployment", deployment.revision); print("profile", a.profile_id, "contract", contract.revision)
