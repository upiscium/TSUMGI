"""The one JSON document that the status page draws.

A fact nobody reported has **no key**; the page then leaves its line out, so it never has to print a
placeholder. Keep that rule when adding a field.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from .fleet import Fleet, Machine, Model

BENCH = "bench-"
HOT_GPU_C = 80
LOW_MEMORY = 0.05
KINDS = {
    "chat": ("文章生成", "POST /v1/chat/completions"),
    "embedding": ("Embedding", "POST /v1/embeddings"),
    "speech": ("音声生成", "POST /v1/audio/speech"),
    "transcription": ("文字起こし", "POST /v1/audio/transcriptions"),
}
ERRORS = {
    "timeout": "時間切れ", "unreachable": "機械につながらない", "engine_error": "モデルが失敗を返した",
    "cut_off": "答えが途中で切れた", "busy": "混んでいて断られた", "bad_request": "依頼の形が合わない", "interrupted": "処理中にTSUMGIが止まった",
}


def _iso(at: float) -> str:
    return datetime.fromtimestamp(at, timezone.utc).isoformat(timespec="seconds")


def _unique(values: Iterable[Any]) -> list[Any]:
    return list(dict.fromkeys(values))


class _Functions:
    """Models grouped the way a reader thinks: every chat model by itself, each other kind as one."""

    def __init__(self, models: list[Model]) -> None:
        self.groups: dict[str, list[Model]] = {}
        self.labels: dict[str, str] = {}
        for model in models:
            self.groups.setdefault(self.key(model.kind, model.id), []).append(model)
        chats = sum(k.startswith("chat:") for k in self.groups)
        for key, group in self.groups.items():
            kind = group[0].kind
            named = next((m.name for m in group if m.name), None)
            self.labels[key] = named or (group[0].id if kind == "chat" and chats > 1 else KINDS[kind][0])

    @staticmethod
    def key(kind: str, model: str) -> str:
        return f"chat:{model}" if kind == "chat" else kind


def _usage(rows: list[Any], functions: _Functions, window: str) -> list[dict[str, Any]]:
    clients: dict[str | None, dict[str, Any]] = {}
    for row in rows:
        if not row[window]:
            continue
        # Measurements are one line, so a run with a new name per attempt does not flood the list.
        client = BENCH if (row["client"] or "").startswith(BENCH) else row["client"]
        entry = clients.setdefault(client, {"last": 0.0, "by": {}, "error": (0.0, None)})
        entry["last"] = max(entry["last"], row["last_at"])
        by = entry["by"].setdefault(functions.key(row["kind"], row["model"]), {})
        by[row["status"]] = by.get(row["status"], 0) + row[window]
        if row["status"] == "failed" and row["last_error"] in ERRORS:
            entry["error"] = max(entry["error"], (row["last_at"], row["last_error"]))
    result = []
    for client, entry in clients.items():
        item: dict[str, Any] = {"last_at": _iso(entry["last"]), "by": []}
        if client == BENCH:
            item["kind"] = "bench"
        elif client:
            item["client"] = client
        for key, counts in sorted(entry["by"].items(), key=lambda kv: -sum(kv[1].values())):
            line: dict[str, Any] = {"count": sum(counts.values())}
            if key in functions.labels:
                line["function"], line["label"] = key, functions.labels[key]
            line |= {s: counts[s] for s in ("failed", "cancelled") if counts.get(s)}
            item["by"].append(line)
        if entry["error"][1]:
            item["last_error"] = ERRORS[entry["error"][1]]
        result.append(item)
    return result


def _function(key: str, models: list[Model], label: str, fleet: Fleet) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": key, "label": label, "models": sorted({m.id for m in models}), "call": KINDS[models[0].kind][1],
        "runs_on": sorted({m.machine.name for m in models}),
    }
    if len(entry["models"]) == 1 and models[0].limits:
        entry["limits"] = dict(models[0].limits)
    calls = sorted((c for c in fleet.calls.values() if c.model in models), key=lambda c: c.started)
    if calls:
        entry["running"] = {"since": _iso(calls[0].started), "count": len(calls)}
        if calls[0].client:
            entry["running"]["client"] = calls[0].client
    lent = [t for m in models if (t := fleet.lent_since(m))]
    up = [m for m in models if m.machine.up]
    usable = [m for m in up if not fleet.lent_since(m)]
    if usable:
        entry["state"] = "busy" if calls else "ready"
        if any(m.machine.config.kind == "llama-swap" for m in usable):
            entry["loaded"] = any(m.id in m.machine.running for m in usable)
    elif lent:
        entry["state"], entry["since"] = "lent", _iso(min(lent))
        if refused := sum(fleet.store.refused(m, min(lent)) for m in entry["models"]):
            entry["refused"] = refused
    else:
        entry["state"], entry["reason"] = "stopped", f"{'、'.join(entry['runs_on'])}が応答していません"
        if heard := max((m.machine.since for m in models if m.machine.since), default=None):
            entry["since"] = _iso(heard)
    return entry


def _machine(machine: Machine, functions: _Functions, fleet: Fleet) -> dict[str, Any]:
    result: dict[str, Any] = {"name": machine.name, "state": "up" if machine.up else "stopped", "gpus": []}
    if not machine.up and machine.since:
        result["since"] = _iso(machine.since)
    models = list(machine.models.values())
    label = lambda m: functions.labels[functions.key(m.kind, m.id)]  # noqa: E731
    for index in sorted({*machine.gpus, *(g for m in models for g in m.gpus)}):
        seen, here = machine.gpus.get(index, {}), [m for m in models if index in m.gpus]
        gpu: dict[str, Any] = {
            "index": index, "functions": _unique(label(m) for m in here if m.id in machine.running),
            "can_run": _unique(label(m) for m in here), "can_lend": True,
        }
        if name := seen.get("name"):
            gpu["name"] = name[:64].removeprefix("NVIDIA ").removeprefix("GeForce ")
        if seen.get("total_mb"):
            gpu["used_mb"], gpu["total_mb"] = round(seen.get("used_mb", 0)), round(seen["total_mb"])
        if "busy_percent" in seen:
            gpu["busy"] = seen["busy_percent"] > 0
        if seen.get("temp_c", 0) > HOT_GPU_C:
            gpu["temp_c"] = round(seen["temp_c"])
        if since := fleet.lent.get((machine.name, index)):
            waiting = sum(fleet.active(m) for m in here)
            leaving = waiting or any(m.id in machine.running for m in here)
            gpu["lent"] = {"since": _iso(since), "state": "leaving" if leaving else "free", "waiting": waiting}
        result["gpus"].append(gpu)
    return result


def _alerts(shown: list[dict[str, Any]], machines: list[dict[str, Any]], fleet: Fleet, failed: dict[str, list[Any]]) -> list[dict[str, Any]]:
    alerts: list[dict[str, Any]] = []
    for entry in shown:
        if rows := failed.get(entry["id"]):
            alert = {"level": "bad", "kind": "failures", "label": entry["label"], "count": sum(r["h1"] for r in rows)}
            if words := ERRORS.get(max(rows, key=lambda r: r["last_at"])["last_error"]):
                alert["error"] = words
            alerts.append(alert)
    for machine in machines:
        for gpu in machine["gpus"]:
            if "temp_c" in gpu and "lent" not in gpu:
                alerts.append({"level": "warn", "kind": "hot_gpu", "machine": machine["name"], "temp_c": gpu["temp_c"]})
        memory = fleet.machines[machine["name"]].memory
        if machine["state"] == "up" and memory and memory[1] and memory[0] / memory[1] < LOW_MEMORY:
            alerts.append({"level": "warn", "kind": "low_memory", "machine": machine["name"], "free_mb": round(memory[0])})
    return alerts


def arrange(page: dict[str, Any]) -> dict[str, Any]:
    # Most recently used first; never used last. The state must not move a line while someone reads it.
    page["functions"].sort(key=lambda e: e["label"])
    page["functions"].sort(key=lambda e: e.get("last_used", {}).get("at", ""), reverse=True)
    page["machines"].sort(key=lambda m: (m["state"] != "up", m["name"]))
    # Named services first, then calls without a name, then measurements; most used first in each.
    for window in ("d7", "d30"):
        page["usage"][window].sort(key=lambda i: (0 if "client" in i else 2 if "kind" in i else 1, -sum(b["count"] for b in i["by"])))
    return page


def build(fleet: Fleet, now: float, counted_by: str | None = None) -> dict[str, Any]:
    """``counted_by``: a machine that has its own record of the calls that reached it, so its record counts them."""
    functions = _Functions(fleet.models())
    rows = fleet.store.usage(now)
    shown = [_function(key, models, functions.labels[key], fleet) for key, models in functions.groups.items()]
    failed: dict[str, list[Any]] = {}
    for row in rows:
        # A measurement fails on purpose, and whoever runs it is already looking at the result.
        if row["h1"] and row["status"] == "failed" and not (row["client"] or "").startswith(BENCH):
            failed.setdefault(functions.key(row["kind"], row["model"]), []).append(row)
    for entry in shown:
        real = [r for r in rows if functions.key(r["kind"], r["model"]) == entry["id"] and not (r["client"] or "").startswith(BENCH)]
        if real:
            last = max(real, key=lambda r: r["last_at"])
            entry["last_used"] = {"at": _iso(last["last_at"]), **({"client": last["client"]} if last["client"] else {})}
    machines = [_machine(m, functions, fleet) for m in fleet.machines.values()]
    counted = [r for r in rows if counted_by is None or r["machine"] != counted_by or r["never_arrived"]]
    return arrange({
        "generated_at": _iso(now), "functions": shown, "machines": machines, "alerts": _alerts(shown, machines, fleet, failed),
        "usage": {"d7": _usage(counted, functions, "d7"), "d30": _usage(counted, functions, "d30")},
    })
