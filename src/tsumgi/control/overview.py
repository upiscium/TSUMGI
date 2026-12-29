"""What the operator console shows first: which functions work, on which machine, and who used them.

``build_overview`` turns Worker records and Job counts into one JSON document, and the page draws only
from that document. A fact nobody reported has **no key**: the page then leaves its line out, so it
never has to print a placeholder. Keep that rule when adding a field.

Everything here is read-only display data. Client names are self-declared (see ``client_name``).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from ..transport import TELEMETRY_METADATA_KEY
from .models import WorkerRecord, WorkerState
from .repository import OFFLINE_REASON_KEY, ActiveJobs, JobUsage

TELEMETRY_STALE_SECONDS = 120.0
HOT_GPU_C = 80
LOW_DISK_MB = 10 * 1024
LOW_MEMORY_RATIO = 0.05
BENCH_PREFIX = "bench-"
OTHER_FUNCTION = "other"

# capability -> (everyday name, how to call it). A chat model is one function each, because callers
# choose between them; every other capability is one function however many models serve it.
_CAPABILITIES = {
    "llm.chat": ("文章を作る", "POST /v1/chat/completions"),
    "text.embed": ("検索用に数値化する", "POST /v1/embeddings"),
    "decision.system_one": ("選択肢から選ぶ", "POST /v1/decisions"),
    "audio.synthesize": ("文字を読み上げる", "POST /v1/audio/speech"),
    "audio.transcribe": ("音声を文字にする", "POST /v1/audio/transcriptions"),
}
_CHAT = "llm.chat"
# Only errors with a fixed meaning get words. Any other error is counted and never quoted.
_ERRORS = {
    "deadline_expired": "時間切れ",
    "worker lease expired": "処理中に機械の応答が途切れた",
    "AudioExecutorError": "音声の処理に失敗",
}


@dataclass(frozen=True, slots=True)
class ConsoleProfile:
    """One public model of a gateway catalog, as the console needs it."""

    profile_id: str
    capability: str
    deployment_revision: str
    limits: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ConsoleNames:
    """Names only the operator knows. Without them the page falls back to model and Worker ids."""

    labels: Mapping[str, str] = field(default_factory=dict)  # model or capability -> everyday name
    machines: Mapping[str, Sequence[str]] = field(default_factory=dict)  # machine -> Worker ids


def catalog_profiles(catalog: object) -> list[ConsoleProfile]:
    """The public models of any gateway catalog (chat, embedding, decision or audio)."""
    found = []
    for profile in getattr(catalog, "profiles", ()):
        try:
            resolved = profile.resolved
            found.append(ConsoleProfile(
                profile_id=profile.profile_id,
                capability=resolved.contract.capability,
                deployment_revision=resolved.deployment.revision,
                limits=dict(resolved.effective_limits),
            ))
        except AttributeError:
            continue
    return found


def names_from_config(section: Mapping[str, Any]) -> ConsoleNames:
    """``[admin_ui.labels]`` and ``[admin_ui.machines]``. Raises ValueError on anything malformed."""
    labels, machines = section.get("labels", {}), section.get("machines", {})
    if not isinstance(labels, Mapping) or not all(isinstance(v, str) and v.strip() for v in labels.values()):
        raise ValueError("admin_ui.labels must map a model or capability to a name")
    if not isinstance(machines, Mapping) or not all(
        isinstance(ids, list) and ids and all(isinstance(i, str) and i for i in ids) for ids in machines.values()
    ):
        raise ValueError("admin_ui.machines must map a machine name to a list of Worker ids")
    flat = [worker_id for ids in machines.values() for worker_id in ids]
    if len(set(flat)) != len(flat):
        raise ValueError("admin_ui.machines lists a Worker on two machines")
    return ConsoleNames(labels=dict(labels), machines={name: tuple(ids) for name, ids in machines.items()})


def _num(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _telemetry(worker: WorkerRecord, now: datetime) -> Mapping[str, Any]:
    """The Worker's last snapshot, or nothing when it is offline, missing, malformed or old."""
    raw = worker.metadata.get(TELEMETRY_METADATA_KEY)
    if worker.state is WorkerState.OFFLINE or not isinstance(raw, Mapping):
        return {}
    try:
        collected = datetime.fromisoformat(raw.get("collected_at"))
    except (TypeError, ValueError):
        return {}
    if collected.tzinfo is None:
        collected = collected.replace(tzinfo=timezone.utc)
    return raw if (now - collected).total_seconds() <= TELEMETRY_STALE_SECONDS else {}


def _off_reason(workers: Sequence[WorkerRecord], where: str) -> tuple[str, str]:
    """(state, reason) of a function none of whose Workers is online."""
    if any(w.state is WorkerState.DRAINING for w in workers):
        return "off", "切り離しの途中です"
    reasons = {w.metadata.get(OFFLINE_REASON_KEY) for w in workers}
    # "operator" also covers a Worker that was shut down cleanly, so it does not say who did it.
    if reasons == {"operator"}:
        return "off", "正常に止められています"
    return "stopped", f"{where}から応答がありません"


class _Functions:
    """Groups public models into functions and maps a Job back to one of them."""

    def __init__(self, profiles: Iterable[ConsoleProfile], names: ConsoleNames) -> None:
        self.groups: dict[str, list[ConsoleProfile]] = {}
        self._by_deployment: dict[tuple[str, str], str] = {}
        self._by_model: dict[tuple[str, str], str] = {}
        for profile in profiles:
            if profile.capability not in _CAPABILITIES:
                continue
            key = f"{_CHAT}:{profile.profile_id}" if profile.capability == _CHAT else profile.capability
            self.groups.setdefault(key, []).append(profile)
            self._by_deployment[(profile.capability, profile.deployment_revision)] = key
            self._by_model[(profile.capability, profile.profile_id)] = key
        chats = sum(key.startswith(_CHAT) for key in self.groups)
        self.labels = {}
        for key, group in self.groups.items():
            first = group[0]
            default = first.profile_id if first.capability == _CHAT and chats > 1 else _CAPABILITIES[first.capability][0]
            self.labels[key] = names.labels.get(first.profile_id) or names.labels.get(first.capability) or default

    def of(self, capability: str, deployment: str | None, model: str | None) -> str:
        if capability != _CHAT:
            return capability if capability in self.groups else OTHER_FUNCTION
        return (
            self._by_deployment.get((capability, deployment or ""))
            or self._by_model.get((capability, model or ""))
            or OTHER_FUNCTION
        )


def _is_bench(client: str | None) -> bool:
    return client is not None and client.startswith(BENCH_PREFIX)


def _usage_section(rows: Sequence[JobUsage], functions: _Functions, window: str) -> list[dict[str, Any]]:
    clients: dict[str | None, dict[str, Any]] = {}
    for row in rows:
        count = getattr(row, window)
        if not count:
            continue
        # Measurements are one line, so a run with a new name per attempt does not flood the list.
        key = BENCH_PREFIX if _is_bench(row.client_name) else row.client_name
        entry = clients.setdefault(key, {"last": row.last_at, "by": {}, "error": None})
        entry["last"] = max(entry["last"], row.last_at)
        function = functions.of(row.capability, row.deployment_revision, row.model)
        by = entry["by"].setdefault(function, {})
        by[row.status] = by.get(row.status, 0) + count
        if row.status == "failed" and row.last_error in _ERRORS and (entry["error"] is None or row.last_at > entry["error"][0]):
            entry["error"] = (row.last_at, row.last_error)
    result = []
    for client, entry in clients.items():
        item: dict[str, Any] = {"last_at": _iso(entry["last"]), "by": []}
        if client == BENCH_PREFIX:
            item["kind"] = "bench"
        elif client is not None:
            item["client"] = client
        for function, counts in sorted(entry["by"].items(), key=lambda kv: -sum(kv[1].values())):
            line: dict[str, Any] = {"count": sum(counts.values())}
            if function in functions.labels:
                line["function"], line["label"] = function, functions.labels[function]
            for status in ("failed", "cancelled"):
                if counts.get(status):
                    line[status] = counts[status]
            item["by"].append(line)
        if entry["error"] is not None:
            item["last_error"] = _ERRORS[entry["error"][1]]
        result.append(item)
    # Named services first, then Jobs without a name, then measurements; most used first in each.
    order = {"client": 0, "none": 1, "bench": 2}
    return sorted(result, key=lambda i: (
        order["client" if "client" in i else i.get("kind", "none")], -sum(b["count"] for b in i["by"]),
    ))


def build_overview(
    workers: Sequence[WorkerRecord],
    usage: Sequence[JobUsage],
    active: Sequence[ActiveJobs],
    profiles: Sequence[ConsoleProfile],
    names: ConsoleNames,
    now: datetime,
) -> dict[str, Any]:
    functions = _Functions(profiles, names)
    by_id = {w.worker_id: w for w in workers}

    # Which machine a Worker is on: the config, else the Worker that owns its GPU, else itself.
    placed = {worker_id: name for name, ids in names.machines.items() for worker_id in ids}

    def machine_of(worker: WorkerRecord) -> str:
        parent = worker.spec.gpu_parent_id
        return placed.get(worker.worker_id) or placed.get(parent or "") or parent or worker.worker_id

    serving: dict[str, list[WorkerRecord]] = {key: [] for key in functions.groups}
    does: dict[str, list[str]] = {}
    for key, group in functions.groups.items():
        wanted = {(p.capability, p.deployment_revision) for p in group}
        for worker in workers:
            advertised = worker.serving
            if advertised is None:
                continue
            if any((c.capability, advertised.deployment_revision) in wanted for c in advertised.contracts):
                serving[key].append(worker)
                does.setdefault(worker.worker_id, []).append(key)

    last_used: dict[str, JobUsage] = {}
    uses_7d: dict[str, int] = {}
    failed_1h: dict[str, int] = {}
    errors: dict[str, tuple[datetime, str]] = {}
    for row in usage:
        key = functions.of(row.capability, row.deployment_revision, row.model)
        if row.failed_1h:
            failed_1h[key] = failed_1h.get(key, 0) + row.failed_1h
            if row.last_error in _ERRORS and (key not in errors or row.last_at > errors[key][0]):
                errors[key] = (row.last_at, row.last_error)
        if _is_bench(row.client_name):
            continue
        uses_7d[key] = uses_7d.get(key, 0) + row.count_7d
        if key not in last_used or row.last_at > last_used[key].last_at:
            last_used[key] = row
    running: dict[str, ActiveJobs] = {}
    waiting: dict[str, int] = {}
    for item in active:
        key = functions.of(item.capability, item.deployment_revision, None)
        if item.status == "queued":
            waiting[key] = waiting.get(key, 0) + item.count
        elif item.oldest_started_at is not None and (
            key not in running or item.oldest_started_at < running[key].oldest_started_at
        ):
            running[key] = item

    names_from = min((r.first_at for r in usage if r.client_name is not None), default=None)
    shown, alerts = [], []
    for key, group in functions.groups.items():
        hosts = serving[key]
        online = [w for w in hosts if w.state is WorkerState.ONLINE]
        entry: dict[str, Any] = {
            "id": key,
            "label": functions.labels[key],
            "models": sorted(p.profile_id for p in group),
            "call": _CAPABILITIES[group[0].capability][1],
            "uses_7d": uses_7d.get(key, 0),
        }
        if len(group) == 1 and group[0].limits:
            entry["limits"] = dict(group[0].limits)
        if hosts:
            entry["workers"] = [w.worker_id for w in (online or hosts)]
            entry["runs_on"] = sorted({machine_of(w) for w in (online or hosts)})
        if online:
            entry["state"] = "busy" if key in running else "ready"
        elif hosts:
            entry["state"], entry["reason"] = _off_reason(hosts, "、".join(entry["runs_on"]))
            entry["since"] = _iso(max(w.last_seen_at for w in hosts))
        else:
            entry["state"], entry["reason"] = "off", "動かす機械が登録されていません"
        if key in running:
            entry["running"] = {"since": _iso(running[key].oldest_started_at)}
            if running[key].client_name:
                entry["running"]["client"] = running[key].client_name
        if waiting.get(key):
            entry["waiting"] = waiting[key]
        if key in last_used:
            entry["last_used"] = {"at": _iso(last_used[key].last_at)}
            if last_used[key].client_name:
                entry["last_used"]["client"] = last_used[key].client_name
        if failed_1h.get(key):
            alert = {"level": "bad", "kind": "failures", "function": key, "label": entry["label"], "count": failed_1h[key]}
            if key in errors:
                alert["error"] = _ERRORS[errors[key][1]]
            alerts.append(alert)
        shown.append(entry)
    # Most recently used first; never used last. The state must not move a line while someone reads it.
    shown.sort(key=lambda e: e["label"])
    shown.sort(key=lambda e: e.get("last_used", {}).get("at", ""), reverse=True)

    machines = _machines(workers, names, machine_of, does, functions, now, alerts)
    result: dict[str, Any] = {
        "generated_at": _iso(now),
        "functions": shown,
        "machines": machines,
        "alerts": alerts,
        "usage": {"d7": _usage_section(usage, functions, "count_7d"), "d30": _usage_section(usage, functions, "count_30d")},
    }
    if names_from is not None:
        result["names_from"] = _iso(names_from)
    return result


def _machines(workers, names, machine_of, does, functions, now, alerts) -> list[dict[str, Any]]:
    grouped: dict[str, list[WorkerRecord]] = {name: [] for name in names.machines}
    for worker in workers:
        grouped.setdefault(machine_of(worker), []).append(worker)
    result = []
    for name, members in grouped.items():
        if not members:
            continue  # named in the config, never registered
        up = [w for w in members if w.state is not WorkerState.OFFLINE]
        gpus: dict[str, dict[str, Any]] = {}
        cpu: list[str] = []
        for worker in members:
            devices = {a.uuid: a for a in worker.spec.accelerators}
            live = {
                g["uuid"]: g for g in _list(_telemetry(worker, now).get("gpus"))
                if isinstance(g, Mapping) and isinstance(g.get("uuid"), str)
            }
            labels = [functions.labels[k] for k in does.get(worker.worker_id, ())] if worker in up else []
            uuids = list(dict.fromkeys([*devices, *worker.spec.gpu_uuids]))
            if not uuids:
                cpu.extend(labels)
            for uuid in uuids:
                gpu = gpus.setdefault(uuid, {"functions": []})
                gpu["functions"].extend(x for x in labels if x not in gpu["functions"])
                device, seen = devices.get(uuid), live.get(uuid, {})
                title = (device.device_class if device else None) or seen.get("name")
                if isinstance(title, str) and title:
                    gpu["name"] = title[:64].removeprefix("NVIDIA ").removeprefix("GeForce ")
                total = (device.memory_mb if device else None) or _num(seen.get("memory_total_mb"))
                used, busy, temp = (_num(seen.get(k)) for k in ("memory_used_mb", "utilization_percent", "temperature_c"))
                if used is not None and total:
                    gpu["used_mb"], gpu["total_mb"] = round(used), round(total)
                if busy is not None:
                    gpu["busy"] = busy > 0
                if temp is not None and temp > HOT_GPU_C and "temp_c" not in gpu:
                    gpu["temp_c"] = round(temp)
                    alerts.append({"level": "warn", "kind": "hot_gpu", "machine": name, "temp_c": round(temp), "labels": labels})
        machine: dict[str, Any] = {"name": name, "state": "up" if up else "stopped", "gpus": list(gpus.values())}
        if cpu:
            machine["cpu_functions"] = list(dict.fromkeys(cpu))
        if not up:
            machine["since"] = _iso(max(w.last_seen_at for w in members))
            machine["state"] = _off_reason(members, name)[0]
        hosts = [h for h in (_telemetry(w, now).get("host") for w in up) if isinstance(h, Mapping)]
        disks = [d for d in (_num(h.get("disk_free_mb")) for h in hosts) if d is not None]
        if disks and min(disks) < LOW_DISK_MB:
            alerts.append({"level": "warn", "kind": "low_disk", "machine": name, "free_mb": round(min(disks))})
        for host in hosts:
            free, total = _num(host.get("memory_available_mb")), _num(host.get("memory_total_mb"))
            if free is not None and total and free / total < LOW_MEMORY_RATIO:
                alerts.append({"level": "warn", "kind": "low_memory", "machine": name, "free_mb": round(free)})
                break
        result.append(machine)
    # Running machines first, then by name.
    return sorted(result, key=lambda m: (m["state"] != "up", m["name"]))


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


__all__ = [
    "ConsoleNames", "ConsoleProfile", "build_overview", "catalog_profiles", "names_from_config",
]
