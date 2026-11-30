"""TSUMGI #232 R14 Spica-only, approval-gated Managed 12K canary.

Experimental Worker: NO advertised Serving, NO capabilities, no normal Job
admission. Runtime12K manifest lives in separate staging files. Always
restore unchanged original 8K Worker. An independent systemd timer invokes
--recover if this command disappears. No shared Control catalog changes.
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib
import json
import os
import socket
import stat
import subprocess
import sys
import time
import tomllib
import urllib.request
from pathlib import Path

SOURCE = Path("/root/tsumgi-bonsai12k-native-canary-20261108-r1")
# Do not import/execute site-owned helper code before verifying owner, mode
# and the exact prepare-receipt digest. Import only inside baseline_files().
native = None

ROOT = Path("/root/tsumgi-bonsai12k-managed-r14")
OPERATOR = Path("/root/tsumgi-r14-operator.py")
STAGE = Path("/etc/astrumweaver/bonsai-managed-r14")
EXPERIMENT_UNIT = "tsumgi-bonsai12k-spica-managed-r14.service"
WATCHDOG_TIMER = "tsumgi-bonsai12k-spica-r14-recovery.timer"
WORKER_UNIT = "astrumweaver-worker.service"
ORIGINAL_WORKER = Path("/etc/astrumweaver/bonsai-worker.toml")
ORIGINAL_RUNTIME = Path("/etc/astrumweaver/bonsai-runtime-deployment.json")
STAGED_RUNTIME = STAGE / "runtime12k.json"
STAGED_WORKER = STAGE / "worker-no-admission.toml"
FLAG = ROOT / "rollback_verified.disarmed"
ARMED = ROOT / "watchdog_armed.json"
WATCHDOG_TRIGGERED = ROOT / "watchdog_execution_started"
RECOVERY_LOCK = ROOT / "recovery.lock"
RESULT = ROOT / "result.json"
GPU = "GPU-f78bcab4-245f-b3ff-5570-ed629b239331"
# Read-only baselines from root-owned Spica R6 helper files. Must match
# BEFORE importing any R6 helper code, including the first --prepare run.
PINNED_R6_HELPER_SHA256 = {
    "controller.py": "099e79340c2992adfdd90a0799d72caa2e06c4e8fd08e204850925ba27534d8d",
    "bonsai_12k_rollback_preflight.py": "1d4dc5c9a26d6e3a4f95fa4239c3097a385cf10a39076e4570b97c4769cd0d4f",
    "bonsai_12k_spica_fixtures.py": "a91285c86cbf354f4440aad20ec920242a7375e8742e92e2f786b530f553d475",
}
PINNED_ORIGINAL_HASHES = {
    str(ORIGINAL_WORKER): "16f12f70e52e5de84280ee44123b8a07e76282df8ada516f26f68b16199c6f6d",
    str(ORIGINAL_RUNTIME): "f0c20685800548151197c13b9e9418f29f62e4739fffb72c66545bb3379a4623",
    "/etc/astrumweaver/bonsai-serving-deployment.json": "6cad463e2e07c41850db29aeb6afc53e24b54932190472ecf41040049f84d01b",
}
PYTHON = "/usr/bin/python3"
WORKER_BIN = "/nix/var/nix/profiles/tsumgi-v012-ga-installer/bin/astrumweaver-worker"
class Blocked(RuntimeError):
    pass


def note(event: str, **data) -> None:
    print(json.dumps({"event": event, **data}, sort_keys=True), flush=True)


def check(value, code: str) -> None:
    if not value:
        raise Blocked(code)


def run(argv: list[str], timeout: int = 30, *, tolerate: bool = False):
    completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    if not tolerate and completed.returncode:
        raise Blocked("command_failed:" + Path(argv[0]).name + ":" + str(completed.returncode))
    return completed


def hash_of(path: Path) -> str:
    with path.open("rb") as stream:
        digest = hashlib.sha256()
        for part in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(part)
    return digest.hexdigest()


def baseline_files() -> None:
    check(socket.gethostname() == "spica" and os.geteuid() == 0, "wrong-host-or-user")
    check(Path(__file__).resolve(strict=True) == OPERATOR,
          "not-the-pinned-operator-script")
    check(not ROOT.is_symlink() and not STAGE.is_symlink(), "unsafe-stage-symlink")
    for source in (OPERATOR, SOURCE / "controller.py",
                   SOURCE / "bonsai_12k_rollback_preflight.py",
                   SOURCE / "bonsai_12k_spica_fixtures.py"):
        info = source.lstat()
        check(stat.S_ISREG(info.st_mode) and info.st_uid == 0
              and not (stat.S_IMODE(info.st_mode) & 0o022),
              "root-helper-not-protected")
    for parent in (SOURCE, OPERATOR.parent):
        info = parent.lstat()
        check(stat.S_ISDIR(info.st_mode) and info.st_uid == 0
              and not (stat.S_IMODE(info.st_mode) & 0o022),
              "root-helper-directory-not-protected")
    for name, pinned_hash in PINNED_R6_HELPER_SHA256.items():
        check(hash_of(SOURCE / name) == pinned_hash,
              "r6-helper-source-sha-drift-before-import")
    receipt = ROOT / "prepare-receipt.json"
    if receipt.is_file():
        audit = json.loads(receipt.read_text())
        require_code = {str(path) for path in (
            OPERATOR, SOURCE / "controller.py",
            SOURCE / "bonsai_12k_rollback_preflight.py",
            SOURCE / "bonsai_12k_spica_fixtures.py",
        )}
        check(set(audit.get("pinned_root_code_sha256", {})) == require_code,
              "pinned-root-helper-list-drift")
        for path, expected in audit["pinned_root_code_sha256"].items():
            check(hash_of(Path(path)) == expected, "pinned-root-helper-drift")
    global native
    if native is None:
        sys.path.insert(0, str(SOURCE))
        native = importlib.import_module("controller")
    from bonsai_12k_rollback_preflight import check_host
    check(check_host("spica")["status"] == "HOST_LOCAL_BACKUP_BYTES_MATCH_NO_LIVE_ADMISSION",
          "protected-8k-snapshot-drift")
    for location, expected in PINNED_ORIGINAL_HASHES.items():
        check(hash_of(Path(location)) == expected, "original-8k-byte-drift")
    check(run(["sha256sum", "--check", "--status",
               "/etc/astrumweaver/bonsai-model.sha256"], timeout=95).returncode == 0,
          "model-not-pinned")


def _owned_write(path: Path, raw: bytes, *, group: int, mode: int = 0o640) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        os.fchown(fd, 0, group)
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb", closefd=False) as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(fd)
    finally:
        os.close(fd)


def prepare() -> None:
    import grp
    baseline_files()
    check(native.worker_owns_original_8k(), "original-worker-not-ready")
    check(not STAGE.exists() and not ROOT.exists(), "stage-already-exists")
    gid = grp.getgrnam("astrumweaver-config").gr_gid
    ROOT.mkdir(mode=0o700)
    os.chmod(ROOT, 0o700)
    STAGE.mkdir(mode=0o750)
    os.chown(STAGE, 0, gid)
    os.chmod(STAGE, 0o750)
    src = json.loads(ORIGINAL_RUNTIME.read_text())
    check(src["provider_id"] == "llama-cpp"
          and src["provider_config"]["context_size"] == 8192
          and src["setup_intent"]["configuration"]["context_size"] == 8192,
          "unexpected-original-context")
    src["provider_config"]["context_size"] = 12288
    src["setup_intent"]["configuration"]["context_size"] = 12288
    src["setup_intent"]["configuration"]["gpu_uuids"] = [GPU]
    stage_runtime_raw = (json.dumps(src, sort_keys=True, indent=2) + "\n").encode()
    _owned_write(STAGED_RUNTIME, stage_runtime_raw, group=gid)
    text = ORIGINAL_WORKER.read_text()
    check(text.count("\n[serving]\n") == 1, "unexpected-serving-layout")
    text = text.split("\n[serving]\n", 1)[0] + "\n"
    old_caps = 'capabilities = ["llm.chat", "text.generate"]'
    check(text.count(old_caps) == 1, "unexpected-worker-capabilities")
    text = text.replace(old_caps, "capabilities = []")
    old_manifest = 'manifest = "/etc/astrumweaver/bonsai-runtime-deployment.json"'
    check(text.count(old_manifest) == 1, "unexpected-runtime-manifest")
    text = text.replace(old_manifest, f'manifest = "{STAGED_RUNTIME}"')
    parsed = tomllib.loads(text)
    check(parsed["worker"]["id"] == "bonsai-spica"
          and parsed["worker"]["gpu_uuids"] == [GPU]
          and parsed["worker"]["capabilities"] == []
          and "serving" not in parsed
          and parsed["runtime"]["manifest"] == str(STAGED_RUNTIME),
          "temporary-worker-not-fenced")
    _owned_write(STAGED_WORKER, text.encode(), group=gid)
    audit = {
        "state": "PREPARED_SOURCE_ONLY_NO_SERVICE_CHANGE",
        "old_hashes": PINNED_ORIGINAL_HASHES,
        "staged_runtime_sha256": hash_of(STAGED_RUNTIME),
        "staged_worker_sha256": hash_of(STAGED_WORKER),
        "pinned_root_code_sha256": {
            str(path): hash_of(path)
            for path in (OPERATOR, SOURCE / "controller.py",
                         SOURCE / "bonsai_12k_rollback_preflight.py",
                         SOURCE / "bonsai_12k_spica_fixtures.py")
        },
        "live_managed_canary_authorized_by_file": False,
        "rollback_required": True,
    }
    _owned_write(ROOT / "prepare-receipt.json",
                 (json.dumps(audit, sort_keys=True, indent=2) + "\n").encode(),
                 group=0, mode=0o600)
    note("PREPARED_STAGED_NO_ADMISSION", runtime_sha=audit["staged_runtime_sha256"],
         worker_sha=audit["staged_worker_sha256"])


def preflight() -> None:
    baseline_files()
    check(ROOT.is_dir() and STAGE.is_dir() and STAGED_RUNTIME.is_file()
          and STAGED_WORKER.is_file(), "stage-incomplete")
    audit = json.loads((ROOT / "prepare-receipt.json").read_text())
    check(hash_of(STAGED_RUNTIME) == audit["staged_runtime_sha256"]
          and hash_of(STAGED_WORKER) == audit["staged_worker_sha256"],
          "staged-file-changed")
    check(not FLAG.exists(), "run-already-disarmed")
    cfg = tomllib.loads(STAGED_WORKER.read_text())
    runtime = json.loads(STAGED_RUNTIME.read_text())
    check(cfg["worker"]["id"] == "bonsai-spica"
          and cfg["worker"]["gpu_uuids"] == [GPU]
          and cfg["worker"]["capabilities"] == []
          and "serving" not in cfg
          and cfg["runtime"]["manifest"] == str(STAGED_RUNTIME),
          "temporary-worker-could-admit-jobs")
    check(runtime["provider_config"]["context_size"] == 12288
          and runtime["setup_intent"]["configuration"]["context_size"] == 12288
          and runtime["setup_intent"]["configuration"]["gpu_uuids"] == [GPU],
          "runtime12k-context-or-gpu-drift")
    check(native.worker_owns_original_8k(), "original-worker-not-ready")
    check(native.free_mib() >= 3000, "insufficient-original-idle-free-vram")
    check(not native.is_active(EXPERIMENT_UNIT), "managed-canary-already-running")
    note("PREFLIGHT_PASS_NO_SERVICE_CHANGE", original_ctx=8192,
         proposed_ctx=12288, proposed_capabilities=0,
         original_manifest_untouched=True)


def ready(port: int, endpoint: str, *, expected: int = 200) -> dict:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}{endpoint}", timeout=4) as response:
        check(response.status == expected, "unexpected-readiness-http")
        return json.load(response)


def wait_managed_12k(monitor) -> None:
    deadline = time.monotonic() + 165
    last = "waiting"
    while time.monotonic() < deadline:
        monitor.assert_healthy()
        if not native.is_active(EXPERIMENT_UNIT):
            raise Blocked("experimental-worker-exited")
        try:
            health = ready(9100, "/ready")
            slot = ready(8085, "/slots")
            if health.get("ready") is True and health.get("active_job_id") is None:
                check(health.get("worker_id") == "bonsai-spica", "unrecognized-canary-worker")
                if len(slot) == 1 and slot[0].get("n_ctx") == 12288:
                    note("MANAGED_12K_READY_NO_SERVING", native_ctx=12288,
                         reported_ready=True, free_mib=native.free_mib())
                    return
            last = "ready-or-context-mismatch"
        except Exception as exc:  # noqa: BLE001 - untrusted readiness during rollback
            last = type(exc).__name__
        time.sleep(0.7)
    raise Blocked("managed12k-not-ready:" + last)


def arm_watchdog() -> None:
    check(not ARMED.exists(), "watchdog-already-armed")
    argv = ["systemd-run", "--on-active=1200s",
            "--unit=tsumgi-bonsai12k-spica-r14-recovery",
            "--description=TSUMGI Spica12K R14 independent 8K rollback",
            "--property=TimeoutStartSec=1800s", PYTHON, str(OPERATOR), "--recover"]
    run(argv, timeout=20)
    check(run(["systemctl", "is-active", "--quiet", WATCHDOG_TIMER],
              tolerate=True).returncode == 0, "rollback-watchdog-not-active")
    _owned_write(ARMED, b'{"rollback_timer_armed":true}\n', group=0, mode=0o600)
    note("INDEPENDENT_8K_RECOVERY_ARMED", timer=WATCHDOG_TIMER)


def start_managed_unit() -> None:
    argv = [
        "systemd-run", "--unit=tsumgi-bonsai12k-spica-managed-r14",
        "--description=TSUMGI Spica 12K managed no-serving no-admission canary",
        "--uid=astrumweaver", "--gid=astrumweaver",
        "--property=SupplementaryGroups=astrumweaver-config",
        "--property=EnvironmentFile=/etc/astrumweaver/worker.env",
        "--setenv=LD_LIBRARY_PATH=/etc/astrumweaver/runtime/nvidia-driver",
        "--property=KillMode=control-group",
        "--property=TimeoutStopSec=85s", "--property=RuntimeMaxSec=1080s",
        "--property=Restart=no", "--property=NoNewPrivileges=yes",
        "--property=PrivateTmp=yes", "--property=ProtectHome=yes",
        "--property=ProtectSystem=strict",
        "--property=RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6",
        "--property=StateDirectory=astrumweaver",
        WORKER_BIN, "--config", str(STAGED_WORKER),
    ]
    run(argv, timeout=35)
    note("TRANSIENT_MANAGED_12K_START_REQUESTED")


def disarm_timer_after_verified_8k() -> None:
    run(["systemctl", "stop", WATCHDOG_TIMER], timeout=15, tolerate=True)
    check(run(["systemctl", "is-active", "--quiet", WATCHDOG_TIMER],
              timeout=10, tolerate=True).returncode != 0,
          "watchdog-timer-still-active-after-8k-recovery")


def _recover_locked() -> None:
    baseline_files()
    native.CANARY = EXPERIMENT_UNIT
    if FLAG.exists():
        check(native.worker_owns_original_8k(), "disarmed-but-original-8k-not-ready")
        disarm_timer_after_verified_8k()
        note("RECOVERY_ALREADY_COMPLETE_AND_TIMER_DISARMED")
        return
    if not native.is_active(EXPERIMENT_UNIT) and native.worker_owns_original_8k():
        note("RECOVERY_ORIGINAL_8K_ALREADY_READY")
    else:
        # Stop only the dedicated transient service, even if it is FAILED.
        load = run(["systemctl", "show", "-P", "LoadState", EXPERIMENT_UNIT],
                   timeout=10, tolerate=True).stdout.strip()
        if load not in ("", "not-found"):
            note("RECOVERY_STOPPING_ONLY_OWNED_TRANSIENT_UNIT")
            run(["systemctl", "stop", EXPERIMENT_UNIT], timeout=135, tolerate=True)
        # A failed/inactive transient could still own native descendants.
        native.wait_clear(timeout=115)
    if not native.is_active(WORKER_UNIT):
        run(["systemctl", "reset-failed", WORKER_UNIT], timeout=15, tolerate=True)
        run(["systemctl", "start", WORKER_UNIT], timeout=105)
    native.wait_for_8k(timeout=165)
    check(native.worker_owns_original_8k(), "original-worker-ownership-not-proven")
    note("ORIGINAL_8K_RESTORED", ctx=8192, original_files_untouched=True)
    disarm_timer_after_verified_8k()
    fd = os.open(FLAG, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, b"original-worker-8k-verified\n")
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(*, from_watchdog: bool = False) -> None:
    # Write the watchdog intervention marker BEFORE waiting for the recovery
    # lock. Otherwise the foreground may finish while the timer waits and
    # incorrectly report that a concurrently triggered watchdog never fired.
    if from_watchdog and not WATCHDOG_TRIGGERED.exists():
        try:
            marker = os.open(WATCHDOG_TRIGGERED,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                os.write(marker, b"independent-rollback-timer-triggered\n")
                os.fsync(marker)
            finally:
                os.close(marker)
    fd = os.open(RECOVERY_LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        _recover_locked()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def execute() -> int:
    # This marker is a deliberate operator action, not a GitHub Issue grant.
    check(os.environ.get("TSUMGI_R14_OPERATOR_APPROVED")
          == "SPICA_MANAGED12K_BOUNDED_CANARY_MANDATORY_8K_RESTORE",
          "explicit-r14-execution-marker-required")
    preflight()
    native.PORT = 8085
    native.CANARY = EXPERIMENT_UNIT
    native.OUT = ROOT
    monitor = native.NVMLMonitor()
    stages = []
    failed = None
    stats = None
    restored = False
    arm_watchdog()
    timer_armed_at = time.monotonic()
    try:
        note("STOPPING_ONLY_SPICA_ORIGINAL_WORKER")
        run(["systemctl", "stop", WORKER_UNIT], timeout=130)
        check(not native.is_active(WORKER_UNIT), "original-worker-not-stopped")
        native.wait_clear(timeout=90)
        check(native.free_mib() >= 10000, "original-gpu-residency-not-released")
        monitor.begin()
        monitor.assert_healthy()
        start_managed_unit()
        wait_managed_12k(monitor)
        for stage, method in (
            ("small_chat", lambda: native.test_small_chat(monitor)),
            ("stream", lambda: native.test_stream(monitor)),
            ("long_cold", lambda: native.test_long("long", monitor)),
            ("tool_result", lambda: native.test_tool_and_result(monitor)),
        ):
            monitor.assert_healthy()
            check(not WATCHDOG_TRIGGERED.exists() and
                  time.monotonic() - timer_armed_at <= 450,
                  "canary-time-budget-or-independent-rollback-triggered")
            note("R14_TEST_BEGIN", name=stage)
            method()
            monitor.assert_healthy()
            check(not WATCHDOG_TRIGGERED.exists() and
                  time.monotonic() - timer_armed_at <= 680,
                  "canary-expired-or-independent-rollback-triggered")
            stages.append(stage)
            note("R14_TEST_PASSED", name=stage)
    except Exception as exc:  # noqa: BLE001 - ensure mandatory recovery on any failure
        failed = type(exc).__name__ + ":" + str(exc)[:170]
        note("R14_ABORT", reason=failed, completed=stages)
    finally:
        # The monitor itself may fail while ending an aborted run. Never let
        # its exception bypass the immediate 8K recovery path.
        try:
            stats = monitor.finish()
        except BaseException as exc:  # noqa: BLE001 - hard safety boundary
            stats = {
                "safety_abort": True, "min_sampled_free_mib": None,
                "max_sample_gap_ms": None,
                "monitor_finish_failed": type(exc).__name__,
            }
            note("R14_MONITOR_FINISH_FAILED", reason=type(exc).__name__)
            if failed is None:
                failed = "monitor-finish-failed"
        finally:
            try:
                recover()
                restored = True
            except BaseException as exc:  # noqa: BLE001 - hard safety boundary
                note("R14_RECOVERY_BLOCKED", reason=type(exc).__name__ + ":" + str(exc)[:170])
                if failed is None:
                    failed = "recovery-blocked"
    passed = (
        failed is None and restored and not WATCHDOG_TRIGGERED.exists()
        and stages == ["small_chat", "stream", "long_cold", "tool_result"]
        and not stats["safety_abort"]
        and stats["min_sampled_free_mib"] is not None
        and stats["min_sampled_free_mib"] >= 2048
        and stats["max_sample_gap_ms"] is not None
        and stats["max_sample_gap_ms"] <= 250
    )
    record = {
        "schema_version": "tsumgi-r14-spica-managed12k-bounded-canary-v1",
        "status": "MANAGED_NATIVE_SMOKE_ONLY_RESTORED_8K" if passed
                  else "BLOCKED_OR_FAILED_RESTORATION_REQUIRES_ATTENTION",
        "reported_tests": stages,
        "vram": stats,
        "restored_original_8k": restored,
        "managed_12k_source_only_no_serving_advertised": True,
        "control_catalog_modified": False,
        "native_request_bodies_independently_attested": False,
        "new_12k_serving_revision_issued": False,
        "permanent_12k_promotion": False,
        "error": failed,
    }
    _owned_write(RESULT, (json.dumps(record, indent=2, sort_keys=True)+"\n").encode(),
                 group=0, mode=0o600)
    note("R14_FINAL", status=record["status"], restored8k=restored,
         sampled_min_free_mib=stats["min_sampled_free_mib"])
    return 0 if passed else 3


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--prepare", action="store_true")
    group.add_argument("--preflight", action="store_true")
    group.add_argument("--execute", action="store_true")
    group.add_argument("--recover", action="store_true")
    arg = parser.parse_args()
    try:
        if arg.prepare:
            prepare()
        elif arg.preflight:
            preflight()
        elif arg.recover:
            recover(from_watchdog=True)
        else:
            return execute()
        return 0
    except Exception as exc:  # noqa: BLE001 - fail closed with a bounded diagnostic
        note("R14_BLOCKED", reason=type(exc).__name__ + ":" + str(exc)[:170])
        return 4


if __name__ == "__main__":
    raise SystemExit(main())
