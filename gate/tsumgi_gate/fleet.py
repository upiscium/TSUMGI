"""The machines: what each one can run, what it is running, and which of its GPUs are lent out.

llama-swap starts, stops and swaps models. The gate only asks it three things every few seconds
(``/v1/models``, ``/running``, ``/metrics``) and tells it one: unload a model.

A model describes itself in the ``metadata`` of its llama-swap entry::

    metadata: { kind: chat, gpus: [0, 1], limits: { input_tokens: 131072 } }

Lending a GPU: refuse new calls to every model that needs it, wait until the running ones end, then
unload those models. The refusal lives here, so it also holds while llama-swap restarts.

Holding a model: the same refusal, asked for by the machine itself while it tries or changes the file
behind that model. It ends by itself when the machine stops repeating it.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from .config import KINDS, Config, MachineConfig
from .store import Store

LOG = logging.getLogger(__name__)
_METRIC = re.compile(r'^llamaswap_(\w+?)(?:\{(.*)\})? ([0-9.eE+-]+)$')
_LABEL = re.compile(r'(\w+)="((?:[^"\\]|\\.)*)"')
_MB = 1024 * 1024
HOLD_SECONDS = 30.0


class Refused(Exception):
    """The gate will not pass this call on. ``status`` and ``message`` go to the caller."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


@dataclass
class Model:
    id: str
    machine: Machine
    kind: str = "chat"
    name: str | None = None
    aliases: tuple[str, ...] = ()
    gpus: tuple[int, ...] = ()
    engine: str | None = None
    limits: Mapping[str, Any] = field(default_factory=dict)
    voices: Mapping[str, Any] = field(default_factory=dict)
    prefix: Mapping[str, Any] = field(default_factory=dict)


@dataclass
class Machine:
    config: MachineConfig
    up: bool = False
    trouble: str | None = None  # why it did not answer, as last written to the log
    since: float | None = None  # when it was last heard from; None: never
    models: dict[str, Model] = field(default_factory=dict)
    running: set[str] = field(default_factory=set)
    gpus: dict[int, dict[str, Any]] = field(default_factory=dict)
    memory: tuple[float, float] | None = None  # (available, total) MB

    @property
    def name(self) -> str:
        return self.config.name


@dataclass
class Call:
    model: Model
    client: str | None
    row: int
    started: float = field(default_factory=time.time)


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def read_models(machine: Machine, listed: Any) -> dict[str, Model]:
    """The models of one machine. A malformed field is dropped; it never hides the other models."""
    models = {}
    for item in _table(listed).get("data") or []:
        about = _table(_table(_table(item).get("meta")).get("llamaswap"))
        model_id = _table(item).get("id")
        if not isinstance(model_id, str) or about.get("type", "model") != "model":
            continue
        kind, gpus, aliases = about.get("kind", "chat"), about.get("gpus"), about.get("aliases")
        if kind not in KINDS:
            LOG.warning("%s: %s has an unknown kind %r, so it is not offered", machine.name, model_id, kind)
            continue
        models[model_id] = Model(
            id=model_id, machine=machine, kind=kind, name=item.get("name") or None,
            aliases=tuple(a for a in aliases if isinstance(a, str)) if isinstance(aliases, list) else (),
            gpus=tuple(g for g in gpus if type(g) is int) if isinstance(gpus, list) else (),
            engine=about.get("engine"),
            limits={k: v for k, v in _table(about.get("limits")).items() if type(v) is int},
            voices=_table(about.get("voices")), prefix=_table(about.get("prefix")))
    return models


def read_metrics(text: str) -> tuple[dict[int, dict[str, Any]], tuple[float, float] | None]:
    gpus: dict[int, dict[str, Any]] = {}
    host: dict[str, float] = {}
    wanted = {"gpu_memory_used_bytes": ("used_mb", _MB), "gpu_memory_total_bytes": ("total_mb", _MB),
              "gpu_util_percent": ("busy_percent", 1), "gpu_temperature_celsius": ("temp_c", 1)}
    for line in text.splitlines():
        match = _METRIC.match(line)
        if match is None:
            continue
        metric, value = match[1], float(match[3])
        if metric in wanted:
            labels = dict(_LABEL.findall(match[2] or ""))
            if labels.get("id", "").isdigit():
                gpu = gpus.setdefault(int(labels["id"]), {"name": labels.get("name", "")})
                key, unit = wanted[metric]
                gpu[key] = value / unit
        elif metric in ("memory_available_bytes", "memory_total_bytes"):
            host[metric] = value / _MB
    memory = (host["memory_available_bytes"], host["memory_total_bytes"]) if len(host) == 2 else None
    return gpus, memory


class Fleet:
    def __init__(self, config: Config, store: Store, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config, self.store = config, store
        self.http = httpx.AsyncClient(
            transport=transport, follow_redirects=False,
            # A model may think or load for minutes before its first byte; connecting may not.
            timeout=httpx.Timeout(config.timeout_seconds, connect=5.0),
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=20))
        self.machines = {m.name: Machine(m) for m in config.machines}
        self.calls: dict[int, Call] = {}
        self._ids = itertools.count(1)
        self.lent = store.lent()
        self._held: dict[tuple[str, str], float] = {}  # until when, on the monotonic clock
        for machine in self.machines.values():
            if remembered := store.recall(machine.name):
                machine.since, facts = remembered
                machine.models = read_models(machine, facts.get("models"))
                machine.gpus = {int(k): {"name": v} for k, v in _table(facts.get("gpus")).items()}

    # ---- asking the machines ----

    def headers(self, machine: Machine) -> dict[str, str]:
        return {"authorization": f"Bearer {machine.config.token}"} if machine.config.token else {}

    async def _get(self, machine: Machine, path: str) -> httpx.Response:
        response = await self.http.get(machine.config.url + path, headers=self.headers(machine), timeout=4.0)
        response.raise_for_status()
        return response

    async def poll(self, machine: Machine) -> None:
        try:
            if machine.config.kind == "openai":
                await self._get(machine, "/v1/models")
                listed = {"data": [{"id": m["id"], "name": m.get("name"), "meta": {"llamaswap": m}}
                                   for m in machine.config.models]}
                running, metrics = set(), ""
            else:
                answers = await asyncio.gather(*(self._get(machine, p) for p in ("/v1/models", "/running", "/metrics")))
                listed, metrics = answers[0].json(), answers[2].text
                running = {r["model"] for r in answers[1].json()["running"]}
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            # Said once, and also when it never answered: a wrong key looks like a dead machine on the page.
            trouble = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            if trouble != machine.trouble:
                LOG.warning("%s does not answer: %s", machine.name, trouble)
            machine.trouble = trouble
            machine.up, machine.running = False, set()
            return
        machine.models, machine.running = read_models(machine, listed), running
        machine.gpus, machine.memory = read_metrics(metrics)
        machine.up, machine.since, machine.trouble = True, time.time(), None
        self.store.remember(machine.name, {"models": listed, "gpus": {k: v["name"] for k, v in machine.gpus.items()}})
        await self._empty_lent(machine)

    async def poll_all(self) -> None:
        await asyncio.gather(*(self.poll(m) for m in self.machines.values()))

    async def run(self) -> None:
        """One loop per machine, so a machine that is slow to answer or to unload does not age the others."""
        async def watch(machine: Machine) -> None:
            while True:
                try:
                    await self.poll(machine)
                except Exception:  # the page must keep telling the truth
                    LOG.exception("%s: polling failed", machine.name)
                await asyncio.sleep(self.config.poll_seconds)
        await asyncio.gather(*(watch(m) for m in self.machines.values()))

    # ---- choosing a machine for a call ----

    def models(self) -> list[Model]:
        return [m for machine in self.machines.values() for m in machine.models.values()]

    def begin(self, name: Any, kind: str, client: str | None) -> Call:
        """Pick the machine for a call and count it as running. No await: lending cannot slip in between."""
        same = [m for m in self.models() if name == m.id or name in m.aliases]
        found = [m for m in same if m.kind == kind]
        if not found:
            offered = "、".join(sorted({m.id for m in self.models() if m.kind == kind})) or "なし"
            what = f"{name} はこの呼び方では使えません" if same else f"{name} というモデルはありません"
            raise Refused(400 if same else 404, "model_not_found", f"{what}。使えるモデル: {offered}")
        free = [m for m in found if not self.lent_since(m) and not self.held(m)]
        if not free and any(self.held(m) for m in found):
            self.store.end(self.store.begin(client, kind, found[0].id, found[0].machine.name), "refused", "held")
            raise Refused(503, "model_held", f"{found[0].id} は、いまモデルを入れ替えています。数分後にもう一度呼んでください")
        if not free:
            self.store.end(self.store.begin(client, kind, found[0].id, found[0].machine.name), "refused", "lent")
            raise Refused(503, "gpu_lent", f"{found[0].id} のGPUは、いま別の用途に貸しています")
        up = [m for m in free if m.machine.up]
        if not up:
            self.store.end(self.store.begin(client, kind, free[0].id, free[0].machine.name), "failed", "unreachable")
            raise Refused(503, "machine_down", f"{free[0].id} を動かす機械 {free[0].machine.name} から応答がありません")
        model = min(up, key=self.active)
        call = Call(model, client, self.store.begin(client, kind, model.id, model.machine.name))
        self.calls[call.row] = call
        return call

    def end(self, call: Call, status: str, error: str | None = None) -> None:
        if self.calls.pop(call.row, None) is not None:
            self.store.end(call.row, status, error)
            if self.lent_since(call.model):
                asyncio.get_running_loop().create_task(self._empty_lent(call.model.machine))

    def active(self, model: Model) -> int:
        return sum(c.model.id == model.id and c.model.machine is model.machine for c in self.calls.values())

    # ---- holding ----

    def held(self, model: Model) -> bool:
        return self._held.get((model.machine.name, model.id), 0.0) > time.monotonic()

    def hold(self, machine: Machine, model_id: Any) -> int:
        """Refuse new calls to this model for half a minute; repeat to go on. Returns how many are still running."""
        model = self.own(machine, model_id)
        if self.lent_since(model):
            raise Refused(409, "gpu_lent", f"{model.id} のGPUは、いま別の用途に貸しています")
        self._held[machine.name, model.id] = time.monotonic() + HOLD_SECONDS
        return self.active(model)

    def release(self, machine: Machine, model_id: Any) -> None:
        self._held.pop((machine.name, self.own(machine, model_id).id), None)

    def own(self, machine: Machine, model_id: Any) -> Model:
        if not isinstance(model_id, str) or model_id not in machine.models:
            raise Refused(404, "model_not_found", f"{machine.name} に {model_id} というモデルはありません")
        return machine.models[model_id]

    # ---- lending ----

    def lent_since(self, model: Model) -> float | None:
        """Since when this model must not run, or None."""
        times = [t for g in model.gpus if (t := self.lent.get((model.machine.name, g)))]
        return min(times, default=None)

    async def lend(self, machine_name: Any, gpus: Any) -> None:
        machine, gpus = self._gpus(machine_name, gpus)
        if any(self.held(m) for m in machine.models.values() if set(m.gpus) & set(gpus)):
            raise Refused(409, "model_held", "このGPUのモデルを入れ替えています。終わってから貸してください")
        self.store.lend(machine.name, gpus)
        self.lent = self.store.lent()
        await self._empty_lent(machine)

    def take_back(self, machine_name: Any, gpus: Any) -> None:
        machine, gpus = self._gpus(machine_name, gpus)
        self.store.take_back(machine.name, gpus)
        self.lent = self.store.lent()

    def _gpus(self, machine_name: Any, gpus: Any) -> tuple[Machine, list[int]]:
        machine = self.machines.get(machine_name) if isinstance(machine_name, str) else None
        known = set() if machine is None else {*machine.gpus, *(g for m in machine.models.values() for g in m.gpus)}
        if machine is None or not isinstance(gpus, list) or not gpus or any(type(g) is not int or g not in known for g in gpus):
            raise Refused(400, "unknown_gpu", "その機械やGPUはありません")
        return machine, gpus

    async def _empty_lent(self, machine: Machine) -> None:
        """Unload the models of lent GPUs that have no running call. Repeated on every poll until it is so."""
        for model in list(machine.models.values()):
            if model.id in machine.running and self.lent_since(model) and not self.active(model):
                try:
                    response = await self.http.post(f"{machine.config.url}/api/models/unload/{quote(model.id, safe='')}",
                                                    headers=self.headers(machine), timeout=120.0)
                    response.raise_for_status()
                    machine.running.discard(model.id)
                    LOG.info("%s: unloaded %s, its GPU is lent", machine.name, model.id)
                except httpx.HTTPError as exc:
                    LOG.warning("%s: could not unload %s: %s", machine.name, model.id, type(exc).__name__)
