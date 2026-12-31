"""The old TSUMGI's page, read into this one while both are in use.

Models that still run behind the old TSUMGI are one ``kind = "openai"`` machine here, which only says
whether that server answers. What each of its models and GPUs is doing, and who used it before, is in
the old page's own document (``GET /admin/api/overview``). This module reads that document with the
login of whoever is looking: it is sent to the one address in the config and is never kept.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import httpx

from .fleet import Machine
from .overview import KINDS, arrange

LOG = logging.getLogger(__name__)
PATIENCE = 2.0  # how long a page waits for the old one; a slower answer is used at the next refresh
LIMIT = 12.0  # when a read is given up
EVERY = 3.0  # not asked more often than this, however many pages are open
FRESH = 30.0  # how long an answer counts as the state of now
QUIET = 300.0  # after a refused login: the old page locks a caller out for this long after five
MAX_BYTES = 2 * 1024 * 1024
_CAPABILITIES = {"embedding": "text.embed", "speech": "audio.synthesize", "transcription": "audio.transcribe"}
_KINDS = {capability: kind for kind, capability in _CAPABILITIES.items()}


class Console:
    def __init__(self, machine: Machine, http: httpx.AsyncClient) -> None:
        self.machine, self.http = machine, http
        self.known: dict[str, Any] | None = None  # the last good answer, also after it is no longer fresh
        self.trouble: str | None = None
        self._read_at = self._asked_at = self._quiet_until = float("-inf")
        self._reading: asyncio.Task[None] | None = None

    async def look(self, login: str) -> bool:
        """Whether ``known`` tells the state of now."""
        if not self.machine.up:
            return False
        now = time.monotonic()
        if self._reading is None and now >= max(self._asked_at + EVERY, self._quiet_until):
            self._asked_at, self._reading = now, asyncio.create_task(self._read(login))
        if self._reading is not None:
            await asyncio.wait({self._reading}, timeout=PATIENCE)
        return time.monotonic() - self._read_at < FRESH

    async def _read(self, login: str) -> None:
        trouble = None
        try:
            async with asyncio.timeout(LIMIT), self.http.stream(
                    "GET", f"{self.machine.config.console}/admin/api/overview", headers={"authorization": login}, timeout=LIMIT) as response:
                if response.status_code != 200:
                    trouble = f"HTTP {response.status_code}"
                    if response.status_code in (401, 403, 429):  # 429 is also "busy, in a second", and says so
                        wait = response.headers.get("retry-after", "") if response.status_code == 429 else ""
                        self._quiet_until = time.monotonic() + (min(int(wait), QUIET) if wait.isdecimal() else QUIET)
                else:
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_BYTES:
                            raise ValueError("too large")
                    self.known, self._read_at = _understand(json.loads(body)), time.monotonic()
        except (httpx.HTTPError, TimeoutError, ValueError, LookupError, TypeError, AttributeError) as exc:
            trouble = type(exc).__name__
        finally:
            self._reading = None
        if trouble and trouble != self.trouble:
            LOG.warning("%s: its page cannot be read: %s", self.machine.name, trouble)
        self.trouble = trouble

    async def stop(self) -> None:
        if self._reading is not None:
            self._reading.cancel()
            await asyncio.gather(self._reading, return_exceptions=True)


# ---- the old document in this package's words ----


def _key(function: str) -> str:
    return function.removeprefix("llm.") if function.startswith("llm.chat:") else _KINDS.get(function, function)


def _pick(data: dict[str, Any], **kinds: Any) -> dict[str, Any]:
    """These keys, where they are present. A value of another type means that this is not the old page."""
    found = {k: data[k] for k in kinds if data.get(k) is not None}
    if wrong := [k for k, v in found.items() if not isinstance(v, kinds[k]) or (isinstance(v, bool) and kinds[k] is not bool)]:
        raise TypeError(f"{wrong[0]} has another type")
    return found


def _use(item: dict[str, Any], *times: str) -> dict[str, Any]:
    return _pick(item, client=str, **dict.fromkeys(times, str))


def _understand(data: dict[str, Any]) -> dict[str, Any]:
    functions, keys = {}, {}
    for item in data["functions"]:
        key = _key(item["id"])
        functions[key] = _pick(item, label=str, state=str, reason=str, since=str, runs_on=list)
        keys[functions[key]["label"]] = key
        if "last_used" in item:
            functions[key]["last_used"] = {"at": item["last_used"]["at"], **_use(item["last_used"], "at")}
        if "running" in item:
            functions[key]["running"] = {"since": item["running"]["since"], **_use(item["running"], "since")}
    machines = {}
    for item in data["machines"]:
        gpus = []
        for index, gpu in enumerate(item["gpus"]):
            runs = [keys.get(label, label) for label in gpu["functions"]]
            gpus.append({"index": index, "functions": runs, "can_run": list(runs),
                         **_pick(gpu, name=str, used_mb=int, total_mb=int, busy=bool, temp_c=int)})
        machines[item["name"]] = {"state": "up" if item["state"] == "up" else "stopped", "gpus": gpus, **_pick(item, since=str)}
    alerts = [{"key": _key(a.get("function", "")), **_pick(a, level=str, kind=str, machine=str, label=str, count=int, error=str, temp_c=int, free_mb=int)}
              for a in data["alerts"]]
    usage = {}
    for window in ("d7", "d30"):
        usage[window] = []
        for item in data["usage"][window]:
            lines = [{**({"function": _key(line["function"])} if "function" in line else {}), "count": line["count"],
                      **_pick(line, label=str, count=int, failed=int, cancelled=int)} for line in item["by"]]
            usage[window].append({**_use(item, "last_at"), "last_at": item["last_at"], "by": lines, **_pick(item, kind=str, last_error=str)})
    return {"functions": functions, "machines": machines, "alerts": alerts, "usage": usage}


# ---- one page out of two ----


def merge(page: dict[str, Any], machine: Machine, known: dict[str, Any] | None, fresh: bool) -> dict[str, Any]:
    """Put the old page's facts into ``page``, where the old TSUMGI is still one machine.

    ``fresh``: ``known`` is the state of now. If not, only what cannot have changed is taken from it: which
    machines there are, and the last use. Whatever may have changed is then said to be unknown.
    """
    known = known or {"functions": {}, "machines": {}, "alerts": [], "usage": {}}
    ours = {f["id"]: f["label"] for f in page["functions"]}
    passed = {f"chat:{m.id}" if m.kind == "chat" else m.kind for m in machine.models.values()}

    def label(key: str, theirs: str | None = None) -> str | None:
        return ours.get(key) or (KINDS[key][0] if key in KINDS else theirs or known["functions"].get(key, {}).get("label"))

    down = {m["name"]: m.get("since") for m in page["machines"] if m["state"] != "up"}
    for entry in page["functions"]:
        old = known["functions"].get(entry["id"])
        if old and old.get("last_used", {}).get("at", "") > entry.get("last_used", {}).get("at", ""):
            entry["last_used"] = old["last_used"]
        if entry["id"] in passed:
            _state(entry, old, machine, fresh, down)
    _machines(page, machine, known, fresh, passed, label)
    if fresh:
        _alerts(page, known["alerts"], label)
        for window, rows in known["usage"].items():
            page["usage"][window] = _usage(page["usage"][window], rows, label)
    else:
        page["usage"]["missing"] = machine.name
    return arrange(page)


def _state(entry: dict[str, Any], old: dict[str, Any] | None, machine: Machine, fresh: bool, down: dict[str, str | None]) -> None:
    others = [name for name in entry["runs_on"] if name != machine.name]
    where = (old or {}).get("runs_on") or [machine.name]
    entry["runs_on"] = sorted({*others, *where})
    if others or not machine.up:  # it also runs on a machine of ours, or the reason is there already
        return
    if not fresh:
        entry["state"], entry["reason"] = "unknown", f"{machine.name}の状態を読めません"
    elif old is None:
        entry["state"], entry["reason"] = "stopped", f"{machine.name}に「{entry['label']}」がありません"
    elif old["state"] in ("stopped", "off"):
        entry.pop("running", None)
        entry["state"], since = "stopped", old.get("since")
        if old["state"] == "off":  # someone did this, and the old page's words for it have no subject
            entry["reason"] = f"「{entry['label']}」は{old.get('reason') or '止められています'}"
        else:
            entry["reason"] = f"{'、'.join(where)}が応答していません"
            since = down.get(where[0]) or since  # the same machine is said to be lost once, with one time
        if since:
            entry["since"] = since
    elif old["state"] == "busy" and "running" in old and "running" not in entry:
        entry["state"], entry["running"] = "busy", old["running"]


def _machines(page: dict[str, Any], machine: Machine, known: dict[str, Any], fresh: bool, passed: set[str], label: Any) -> None:
    page["machines"] = [m for m in page["machines"] if m["name"] != machine.name]
    here = {m["name"]: m for m in page["machines"]}
    for one in here.values():
        for gpu in one["gpus"]:
            gpu.pop("can_lend", None)  # an old Worker may share the GPU, and it cannot be asked to leave
    needed = {name for key in passed for name in known["functions"].get(key, {}).get("runs_on", ())}
    listed = {f["id"] for f in page["functions"]}

    def names(keys: list[str]) -> list[str]:
        return [label(k) or k for k in ([k for k in keys if k in listed] or keys)]  # what this page lists, if it is there

    for name, old in known["machines"].items():
        gpus = [{**g, "functions": names(g["functions"]), "can_run": names(g["can_run"])} for g in old["gpus"]]
        if name in here:
            if fresh and here[name]["state"] == "up":
                _share(here[name]["gpus"], gpus)
        elif not fresh:
            page["machines"].append({"name": name, "state": "unknown", "gpus": [
                {"index": g["index"], "functions": [], "can_run": [], **({"name": g["name"]} if "name" in g else {})} for g in gpus]})
        elif old["state"] == "up" or name in needed:  # one that is off and that nothing here needs is no news
            page["machines"].append({"name": name, **old, "gpus": gpus})
    if not fresh and not known["machines"]:
        page["machines"].append({"name": machine.name, "state": "unknown" if machine.up else "stopped", "gpus": []})


def _share(ours: list[dict[str, Any]], theirs: list[dict[str, Any]]) -> None:
    """Add what the old Workers run on the same GPUs. The two sides count GPUs differently, so only a clear match is used."""
    for gpu in theirs:
        same = [g for g in ours if g.get("name") == gpu.get("name")]
        if len(same) == 1 and sum(g.get("name") == gpu.get("name") for g in theirs) == 1:
            same[0]["functions"] += [f for f in gpu["functions"] if f not in same[0]["functions"]]


def _alerts(page: dict[str, Any], theirs: list[dict[str, Any]], label: Any) -> None:
    failures = {a["label"]: a for a in page["alerts"] if a["kind"] == "failures"}
    said = {(a["kind"], a.get("machine")) for a in page["alerts"]}
    shown = {m["name"] for m in page["machines"]}
    for alert in theirs:
        key, alert = alert["key"], {k: v for k, v in alert.items() if k != "key"}
        if alert["kind"] == "failures":
            alert["label"] = label(key, alert["label"])
            if same := failures.get(alert["label"]):  # a call that was passed on failed on both pages
                same["count"] = max(same["count"], alert["count"])
                continue
        elif (alert["kind"], alert.get("machine")) in said or alert.get("machine") not in shown:
            continue
        page["alerts"].append(alert)


def _usage(ours: list[dict[str, Any]], theirs: list[dict[str, Any]], label: Any) -> list[dict[str, Any]]:
    rows: dict[tuple[Any, Any], dict[str, Any]] = {}
    for item in (*ours, *theirs):
        row = rows.setdefault((item.get("client"), item.get("kind")), {**{k: v for k, v in item.items() if k != "last_error"}, "by": []})
        if item.get("last_error") and ("last_error" not in row or item["last_at"] > row["last_at"]):
            row["last_error"] = item["last_error"]
        row["last_at"] = max(row["last_at"], item["last_at"])
        for line in item["by"]:
            line = dict(line)
            if "function" in line and (words := label(line["function"], line.get("label"))):
                line["label"] = words
            same = next((x for x in row["by"] if x.get("function") == line.get("function")), None)
            if same is None:
                row["by"].append(line)
            else:
                same |= {k: same.get(k, 0) + line[k] for k in ("count", "failed", "cancelled") if k in line}
    for row in rows.values():
        row["by"].sort(key=lambda line: -line["count"])
    return list(rows.values())
