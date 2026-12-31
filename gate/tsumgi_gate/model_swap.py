"""Put another model behind a name that callers already use, and be able to go back.

This runs on the GPU machine. llama-swap's config never changes: its entry starts ``tsumgi-model run
current``, and which file that is stands in ``state.json``. A second entry, ``run candidate``, is for
trying. Both are in one llama-swap group, so the two are never on the GPUs together.

Whatever interrupts it, the next start is right:

* while a candidate is tried, ``current`` does not change, so there is nothing to put back;
* while the model is changed, the state also holds ``undo``, the slots from before, until the new model
  has answered. Whoever changes it keeps a lock, which the system drops when that program dies. A start
  that finds ``undo`` and no lock uses the slots from before;
* the gate refuses calls only while this program keeps asking it to, and stops half a minute later.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import threading
import time
import tomllib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from . import check_real
from .config import ConfigError, _keys
from .fleet import read_metrics
from .gguf import CACHE_BYTES, cache_bytes_per_token, read_header
from .model_check import _SHARD, HF_BASE_URL, VRAM_RESERVE_MB, HuggingFaceClient, ModelCheckError, UpstreamError, check_model, shard_group

SPARE_BYTES = 5 * 1000**3  # stays free on the disk
HEADER_BYTES = 1024 * 1024
RENEW_SECONDS = 8.0  # the gate forgets a hold after 30
GB = 1000**3

_TENSOR_SPLIT = re.compile(r"\d{1,3}(\.\d{1,3})?(,\d{1,3}(\.\d{1,3})?){0,7}")
# Everything about the engine that may differ between two models. Nothing else reaches its command line.
SETTINGS: dict[str, tuple[Callable[[Any], bool], Callable[[Any], list[str]]]] = {
    "cache_type": (lambda v: v in CACHE_BYTES, lambda v: ["--cache-type-k", v, "--cache-type-v", v]),
    "flash_attention": (lambda v: v in ("on", "off", "auto"), lambda v: ["--flash-attn", v]),
    "reasoning": (lambda v: v in ("on", "off", "auto"), lambda v: ["--reasoning", v]),
    "gpu_layers": (lambda v: type(v) is int and 0 <= v <= 999, lambda v: ["--n-gpu-layers", str(v)]),
    "parallel": (lambda v: type(v) is int and 1 <= v <= 16, lambda v: ["--parallel", str(v)]),
    "tensor_split": (lambda v: isinstance(v, str) and bool(_TENSOR_SPLIT.fullmatch(v)), lambda v: ["--tensor-split", v]),
}


class Failed(Exception):
    """It did not work, and the message says what state things are in now."""


class Stopped(BaseException):
    """The operator stopped it. Not an Exception, so that a check that fails on any error does not eat it."""


@dataclass(frozen=True)
class Settings:
    folder: Path
    gate: str
    model: str
    candidate: str
    server: str
    gpus: tuple[int, ...]
    context: int
    engine: Mapping[str, Any]


def check_engine(engine: Any) -> dict[str, Any]:
    for key, value in _keys(engine, set(SETTINGS), "engine").items():
        if not SETTINGS[key][0](value):
            raise ConfigError(f"engine.{key} is not valid")
    return dict(engine)


def load(path: str | Path) -> Settings:
    try:
        data = _keys(tomllib.loads(Path(path).read_text()), set(Settings.__dataclass_fields__), "the config")
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    for key in ("folder", "gate", "model", "candidate", "server"):
        if not isinstance(data.get(key), str) or not data[key]:
            raise ConfigError(f"{key} is required")
    if not data["folder"].startswith("/") or not data["server"].startswith("/"):
        raise ConfigError("folder and server must be whole paths")
    if urlsplit(data["gate"]).scheme not in ("http", "https") or data["model"] == data["candidate"]:
        raise ConfigError("gate must be a URL, and model and candidate two names")
    gpus, context = data.get("gpus"), data.get("context")
    if not isinstance(gpus, list) or not gpus or any(type(g) is not int for g in gpus):
        raise ConfigError("gpus must list the numbers of the GPUs")
    if type(context) is not int or context < 1024:
        raise ConfigError("context must be a number of tokens")
    return Settings(Path(data["folder"]), data["gate"].rstrip("/"), data["model"], data["candidate"], data["server"],
                    tuple(gpus), context, check_engine(data.get("engine", {})))


def gb(size: float) -> str:
    return f"{size / GB:.1f}GB"


class _MayStop:
    """Inside, a signal raises ``Stopped``. Outside it waits, so that putting things back is never cut."""

    def __init__(self) -> None:
        self.open = self.wanted = False

    def signal(self, *_: Any) -> None:
        self.wanted = True
        if self.open:
            self.open = False
            raise Stopped

    def __enter__(self) -> None:
        self.open = True
        if self.wanted:
            self.open = False
            raise Stopped

    def __exit__(self, *_: Any) -> None:
        self.open = False


class Swap:
    """``machine`` and ``key``: the llama-swap of this machine. ``say`` gets one line per step."""

    def __init__(self, settings: Settings, machine: str = "", key: str = "", *, say: Callable[[str], None] = lambda _: None,
                 hugging_face: httpx.BaseTransport | None = None, seconds: float = 900.0) -> None:
        self.settings, self.machine, self.key, self.say, self.seconds = settings, machine, key, say, seconds
        self.hugging_face, self.may_stop = hugging_face, _MayStop()
        self.http = httpx.Client(headers={"authorization": f"Bearer {key}"}, trust_env=False, timeout=httpx.Timeout(seconds, connect=5.0))
        self._state_file, self._lock_file = settings.folder / "state.json", settings.folder / "lock"

    # ---- what stands on the disk ----

    def state(self) -> dict[str, Any]:
        try:
            return json.loads(self._state_file.read_text())
        except FileNotFoundError:
            return {"slots": {}}

    def _save(self, **changes: Any) -> None:
        new = self._state_file.with_suffix(".new")
        with new.open("w") as out:
            json.dump({**self.state(), **changes}, out, ensure_ascii=False, indent=1)
            out.flush()
            os.fsync(out.fileno())
        new.replace(self._state_file)
        folder = os.open(self.settings.folder, os.O_RDONLY)
        try:
            os.fsync(folder)  # the rename itself must outlive a power cut
        finally:
            os.close(folder)

    @contextlib.contextmanager
    def _lock(self, how: int) -> Iterator[bool]:
        file = os.open(self._lock_file, os.O_RDONLY | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(file, how | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(file)

    @contextlib.contextmanager
    def _alone(self) -> Iterator[None]:
        """One change at a time. A change that was cut off is taken back first."""
        folder = self.settings.folder
        if not folder.is_dir() or folder.stat().st_uid != os.geteuid():
            raise Failed(f"{folder} の持ち主で動かしてください（llama-swapと同じ利用者です）")
        with self._lock(fcntl.LOCK_EX) as free:
            if not free:
                raise Failed("別の入れ替えの操作が動いています。終わってからやり直してください")
            if undo := self.state().get("undo"):
                self.say("前の切り替えが途中で止まっていたので、切り替える前のモデルに戻します")
                self._change(undo, None)
            yield

    def view(self) -> dict[str, Any]:
        """All that a page needs to draw. ``unfinished``: a change was cut off, and the old model runs."""
        state = self.state()
        unfinished = False
        if state.get("undo"):
            with self._lock(fcntl.LOCK_SH) as free:
                unfinished = free
        return {"model": self.settings.model, "context": self.settings.context, "unfinished": unfinished,
                **{k: v for k, v in (state["undo"] if unfinished else state["slots"]).items() if v},
                **({"trial": state["trial"]} if state.get("trial") else {})}

    def _slot(self, which: str) -> dict[str, Any]:
        slot = self.state()["slots"].get(which)
        if not slot:
            raise Failed({"current": "今のモデルがまだ登録されていません", "candidate": "候補がありません", "previous": "前のモデルがありません"}[which])
        return slot

    def _present(self, which: str) -> dict[str, Any]:
        slot = self._slot(which)
        with contextlib.suppress(OSError):
            if sum(Path(f["path"]).stat().st_size for f in slot["files"]) == slot["bytes"]:
                return slot
        raise Failed(f"{slot['name']} のファイルが無いか、大きさが違います。何も変えていません")

    # ---- what llama-swap starts ----

    def command(self, which: str, port: int) -> list[str]:
        slots = self.view()
        if which not in ("current", "candidate") or not (slot := slots.get(which)):
            raise Failed(f"{which} のモデルがありません")
        # --fit off: with it on, an engine short of memory quietly makes the input shorter.
        line = [self.settings.server, "--host", "127.0.0.1", "--port", str(port), "--model", slot["files"][0]["path"],
                "--alias", self.settings.model, "--ctx-size", str(self.settings.context), "--jinja", "--fit", "off", "--no-webui", "--offline"]
        for key, value in check_engine(slot["engine"]).items():
            line += SETTINGS[key][1](value)
        return line

    # ---- choosing ----

    def _vram(self) -> float:
        gpus, _ = read_metrics(self._machine("GET", "/metrics").text)
        total = [gpus.get(g, {}).get("total_mb") for g in self.settings.gpus]
        if None in total:
            raise Failed("GPUメモリの大きさが読めません。llama-swapの設定の performance を確かめてください")
        return sum(total) * 1024 * 1024

    def _look_up(self, url: str) -> dict[str, Any]:
        async def go() -> dict[str, Any]:
            client = HuggingFaceClient(transport=self.hugging_face)
            try:
                return await check_model(url, [], client)
            finally:
                await client.aclose()
        try:
            return asyncio.run(go())
        except (ModelCheckError, UpstreamError) as exc:
            raise Failed(str(exc)) from None
        except httpx.HTTPError as exc:
            raise Failed(f"Hugging Face につながりません（{type(exc).__name__}）") from None

    @contextlib.contextmanager
    def _download(self, repo: str, commit: str, path: str, headers: Mapping[str, str] | None = None) -> Iterator[httpx.Response]:
        """Weights live on Hugging Face's own storage hosts, so its redirects are followed, and no others."""
        url = f"{HF_BASE_URL}/{repo}/resolve/{commit}/{quote(path)}"
        with httpx.Client(transport=self.hugging_face, timeout=60.0, headers={"user-agent": "tsumgi-admin/1", "accept-encoding": "identity"}) as http:
            for _ in range(5):
                host = urlsplit(url).hostname or ""
                if urlsplit(url).scheme != "https" or not (host == "huggingface.co" or host.endswith((".huggingface.co", ".hf.co"))):
                    raise Failed(f"Hugging Face の外（{host}）へ送られたので、やめました")
                with http.stream("GET", url, headers=headers or {}) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers["location"])
                        continue
                    if response.status_code not in (200, 206):
                        raise Failed(f"Hugging Face がファイルを渡しません（HTTP {response.status_code}）")
                    yield response
                    return
        raise Failed("Hugging Face の転送が続くので、やめました")

    def _weigh(self, found: Mapping[str, Any], files: list[Mapping[str, Any]], engine: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Each file (or set of parts) with a verdict: ``fits``, ``unsure`` (only a trial tells), or ``no``."""
        header: dict[str, Any] = {}
        smallest = min(files, key=lambda f: f["size_bytes"])
        first = shard_group(files, smallest["path"])[0]["path"]
        with contextlib.suppress(Failed, httpx.HTTPError), self._download(found["repo"], found["commit"], first, {"range": f"bytes=0-{HEADER_BYTES - 1}"}) as response:
            data = b""
            for piece in response.iter_raw():
                data += piece
                if len(data) >= HEADER_BYTES:
                    break
            header = read_header(data)
        trained = header.get(f"{header.get('general.architecture')}.context_length") or (found.get("gguf") or {}).get("context_length")
        each = cache_bytes_per_token(header, engine.get("cache_type", "f16"))
        room, context = self._vram() - VRAM_RESERVE_MB * 1024 * 1024, self.settings.context
        result, seen = [], set()
        for file in files:
            group = shard_group(files, file["path"])
            if group[0]["path"] in seen:
                continue
            seen.add(group[0]["path"])
            size = sum(f["size_bytes"] for f in group)
            longest = int((room - size) / each) if each else None
            if size > room:
                verdict, note = "no", f"GPU（使えるのは{gb(room)}）に載りません"
            elif type(trained) is int and trained < context:
                verdict, note = "no", f"入力は{trained:,}トークンまでのモデルです。今は{context:,}トークンです"
            elif longest is not None and longest >= context:
                verdict, note = "fits", f"載る見込みです。入力は今と同じ{context:,}トークン"
            else:
                sure = f"計算で確かなのは{max(0, longest):,}トークンまで" if longest is not None else "ファイルから計算できません"
                verdict, note = "unsure", f"今と同じ{context:,}トークンで載るかは、試すまで分かりません（{sure}）"
            result.append({"path": group[0]["path"], "bytes": size, "verdict": verdict, "note": note})
        return sorted(result, key=lambda f: f["bytes"])

    def pick(self, url: str, engine: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """What a repository offers. Reads only."""
        found = self._look_up(url)
        weights = [f for f in found["selected"] or found["files"] if not Path(f["path"]).name.lower().startswith(("mmproj", "imatrix"))]
        problems = [c["message"] for c in found["checks"] if c["status"] == "fail"]
        if problems or not weights:
            raise Failed("。".join(problems) or "使えるGGUFのファイルがありません")
        return {"repo": found["repo"], "commit": found["commit"], "license": found["license"],
                "files": self._weigh(found, weights, {**self.settings.engine, **(engine or {})})}

    # ---- putting the files here ----

    def adopt(self, path: str | Path) -> dict[str, Any]:
        """Register the file that is in use today. It stays where it is and is never deleted from here."""
        first = Path(path).resolve()
        parts = _SHARD.match(first.name)
        paths = [first] if not parts else sorted(first.parent.glob(f"{parts['stem']}-*-of-{parts['total']}.gguf"))
        if not first.is_file() or first not in paths[:1] or (parts and len(paths) != int(parts["total"])):
            raise Failed(f"{first} が読めません。分かれたファイルは、1つ目を指定し、全部を同じ場所に置いてください")
        with self._alone():
            if self.state()["slots"].get("current"):
                raise Failed("今のモデルはもう登録されています")
            files = []
            with self.may_stop:
                for each in paths:
                    with each.open("rb") as file:
                        files.append({"path": str(each), "sha256": hashlib.file_digest(file, "sha256").hexdigest()})
            slot = {"name": parts["stem"] if parts else first.stem, "files": files, "bytes": sum(p.stat().st_size for p in paths), "engine": dict(self.settings.engine)}
            self._save(slots={"current": slot})
            return slot

    def put(self, url: str, engine: Mapping[str, Any] | None = None, progress: Callable[[int, int], None] = lambda done, total: None) -> dict[str, Any]:
        """Download one model and check it. The model in use goes on answering."""
        engine = check_engine({**self.settings.engine, **(engine or {})})
        with self._alone():
            self._slot("current")
            if old := self.state()["slots"].get("candidate"):
                raise Failed(f"候補の {old['name']} がまだあります。先に drop candidate で消してください")
            with self.may_stop:
                found = self._look_up(url)
                files = found["selected"]
                if not found["ok"]:
                    raise Failed("。".join(c["message"] for c in found["checks"] if c["status"] != "pass"))
                if missing := [f["path"] for f in files if not f["sha256"]]:
                    raise Failed(f"SHA-256が公開されていないので、確かめられません: {'、'.join(missing)}")
                weighed = self._weigh(found, files, engine)[0]
                if weighed["verdict"] == "no":
                    raise Failed(weighed["note"])
                self.say(weighed["note"])
                total = weighed["bytes"]
                free = shutil.disk_usage(self.settings.folder).free
                if free < total + SPARE_BYTES:
                    raise Failed(f"空きが足りません。空きは{gb(free)}、要るのは{gb(total)}と予備の{gb(SPARE_BYTES)}です。何も置いていません")
            match = _SHARD.match(Path(files[0]["path"]).name)
            name = match["stem"] if match else Path(files[0]["path"]).stem
            home, coming = self.settings.folder / f"{name}-{found['commit'][:8]}", self.settings.folder / "incoming"
            if home.exists():
                raise Failed(f"{home} がもうあります。中を確かめ、要らなければ手で消してください")
            shutil.rmtree(coming, ignore_errors=True)  # what a power cut left behind
            coming.mkdir()
            try:
                with self.may_stop:
                    done = 0
                    for file in files:
                        done = self._fetch(found, file, coming / Path(file["path"]).name, done, total, progress)
            except BaseException as exc:
                shutil.rmtree(coming, ignore_errors=True)
                if isinstance(exc, (httpx.HTTPError, OSError)):
                    raise Failed(f"置いている途中で失敗し、途中のファイルは消しました（{type(exc).__name__}）。今のモデルは動いたままです") from None
                raise
            coming.replace(home)
            slot = {"name": name, "files": [{"path": str(home / Path(f["path"]).name), "sha256": f["sha256"]} for f in files], "bytes": total,
                    "engine": engine, "source": f"{found['repo']}@{found['commit']}", "license": found["license"]}
            self._save(slots={**self.state()["slots"], "candidate": slot}, trial=None)
            return slot

    def _fetch(self, found: Mapping[str, Any], file: Mapping[str, Any], to: Path, done: int, total: int, progress: Callable[[int, int], None]) -> int:
        digest, size = hashlib.sha256(), 0
        with self._download(found["repo"], found["commit"], file["path"]) as response, to.open("wb") as out:
            for piece in response.iter_raw(1024 * 1024):
                size += len(piece)
                if size > file["size_bytes"]:
                    break
                digest.update(piece)
                out.write(piece)
                progress(done + size, total)
            out.flush()
            os.fsync(out.fileno())
        if size != file["size_bytes"] or digest.hexdigest() != file["sha256"]:
            raise Failed(f"{to.name} が、公開されているSHA-256と違います。途中のファイルは消しました。今のモデルは動いたままです")
        return done + size

    # ---- talking to llama-swap and the gate ----

    def _machine(self, method: str, path: str, **more: Any) -> httpx.Response:
        try:
            response = self.http.request(method, self.machine + path, **more)
        except httpx.HTTPError as exc:
            raise Failed(f"この機械のllama-swapが答えません（{type(exc).__name__}）") from None
        if response.status_code >= 400:
            raise Failed(f"llama-swapが断りました（HTTP {response.status_code} {response.text[:200].strip()}）")
        return response

    def _gate(self, action: str) -> dict[str, Any]:
        try:
            response = self.http.post(f"{self.settings.gate}/machine/{action}", json={"model": self.settings.model}, timeout=10.0)
        except httpx.HTTPError as exc:
            raise Failed(f"入口（{self.settings.gate}）につながりません（{type(exc).__name__}）") from None
        if response.status_code != 200:
            with contextlib.suppress(ValueError, KeyError, TypeError):
                raise Failed(f"入口が断りました: {response.json()['error']['message']}")
            raise Failed(f"入口が断りました（HTTP {response.status_code}）")
        return response.json()

    @contextlib.contextmanager
    def _held(self) -> Iterator[None]:
        """New calls are refused at the gate until this ends; the running ones are waited for."""
        self._gate("hold")
        over = threading.Event()

        def renew() -> None:
            while not over.wait(RENEW_SECONDS):
                with contextlib.suppress(Failed):  # a gate that restarts forgets it, and learns it again here
                    self._gate("hold")
        thread = threading.Thread(target=renew, daemon=True)
        thread.start()
        started = time.monotonic()
        try:
            with self.may_stop:
                while running := self._gate("hold")["running"]:
                    if time.monotonic() - started > self.seconds:
                        raise Failed(f"実行中の依頼が{running}件、{self.seconds:.0f}秒待っても終わりません。何も変えていません")
                    self.say(f"実行中の依頼が{running}件、終わるのを待っています")
                    time.sleep(min(5.0, RENEW_SECONDS))
            yield
        finally:
            over.set()
            thread.join()
            try:
                self._gate("release")
            except Failed as exc:
                self.say(f"{exc}。入口は30秒ほどで、自分で受け付けを再開します")
            self.say(f"新しい依頼を断っていた時間は{time.monotonic() - started:.0f}秒です")

    def _unload(self, which: str) -> None:
        name = self.settings.model if which == "current" else self.settings.candidate
        self._machine("POST", f"/api/models/unload/{quote(name, safe='')}")

    def _chat(self, which: str, text: str, **more: Any) -> dict[str, Any]:
        name = self.settings.model if which == "current" else self.settings.candidate
        body = {"model": name, "messages": [{"role": "user", "content": text}], "temperature": 0, **more}
        return self._machine("POST", "/v1/chat/completions", json=body).json()

    def _start(self, which: str) -> float:
        """Load it with one short question. Seconds until its answer."""
        started = time.monotonic()
        try:
            if not self._chat(which, "「はい」とだけ答えてください。", max_tokens=2048)["choices"][0]["message"].get("content"):
                raise Failed("答えが空でした")
        except (Failed, LookupError, TypeError, ValueError) as exc:
            raise Failed(f"{self._slot(which)['name']} が起動しないか、答えません（{exc}）\nエンジンが最後に出した文:\n{self._last_words(which)}") from None
        return time.monotonic() - started

    def _last_words(self, which: str) -> str:
        """The end of what the engine printed, which says why it did not start."""
        name, log = self.settings.model if which == "current" else self.settings.candidate, b""
        with contextlib.suppress(httpx.HTTPError):  # it sends what it kept, then waits for more until the timeout
            with self.http.stream("GET", f"{self.machine}/logs/stream/{quote(name, safe='')}", timeout=2.0) as response:
                for piece in response.iter_raw():
                    log = (log + piece)[-20000:]
        return "\n".join(f"  {line}" for line in log.decode(errors="replace").splitlines()[-8:]) or "  （なし）"

    # ---- trying ----

    def _speed(self, which: str) -> dict[str, float]:
        name = self.settings.model if which == "current" else self.settings.candidate
        body = {"model": name, "stream": True, "stream_options": {"include_usage": True}, "max_tokens": 512, "temperature": 0,
                "messages": [{"role": "user", "content": "1から200まで、読点で区切って書いてください。"}]}
        times, tokens, started = [], 0, time.monotonic()
        with self.http.stream("POST", f"{self.machine}/v1/chat/completions", json=body) as response:
            for line in response.iter_lines():
                if line.startswith("data: {"):
                    data = json.loads(line[6:])
                    if any((c.get("delta") or {}).get("content") or (c.get("delta") or {}).get("reasoning_content") for c in data.get("choices") or []):
                        times.append(time.monotonic())
                    tokens = (data.get("usage") or {}).get("completion_tokens") or tokens
        if len(times) < 2 or times[-1] == times[0]:
            return {}
        return {"first_seconds": round(times[0] - started, 2), "tokens_per_second": round((max(tokens, len(times)) - 1) / (times[-1] - times[0]), 1)}

    def _measure(self, which: str, ask: str | None) -> dict[str, Any]:
        name = self.settings.model if which == "current" else self.settings.candidate
        checks = check_real.run(self.machine, name, named=self.settings.model, headers={"authorization": f"Bearer {self.key}"},
                                tokens=min(60000, self.settings.context * 3 // 4), seconds=self.seconds,
                                told=lambda r: self.say(f"  {'合格' if r['ok'] else '不合格'}  {r['name']}  {r['seconds']:.1f}秒"))
        try:
            speed = self._speed(which)
            answer = self._chat(which, ask, max_tokens=4096)["choices"][0]["message"].get("content") if ask else None
        except (httpx.HTTPError, Failed, LookupError, TypeError, ValueError) as exc:
            speed, answer = {}, None
            checks.append({"name": "速さと、比べたい文", "ok": False, "seconds": 0.0, "note": str(exc)[:200]})
        return {"checks": checks, **speed, **({"answer": answer} if ask else {})}

    def attempt(self, ask: str | None = None) -> dict[str, Any]:
        """Ask the model in use and the candidate the same things. The model in use is back afterwards.

        ``ask`` and its two answers are in the result, and nowhere on the disk.
        """
        with self._alone():
            candidate = self._present("candidate")
            self._present("current")
            with self.may_stop:
                if self._gate("look")["lent"]:  # asking it now would load it onto a lent GPU
                    raise Failed("このGPUは、いま別の用途に貸しています。返してから試してください")
                try:
                    self._unload("candidate")
                except Failed as exc:
                    raise Failed(f"llama-swapの設定に {self.settings.candidate} がありますか。{exc}") from None
                self.say(f"今のモデル（{self._slot('current')['name']}）の答えを控えます")
                self._start("current")
                now = self._measure("current", ask)
            with self._held():
                try:
                    with self.may_stop:
                        self.say(f"候補（{candidate['name']}）を載せます")
                        self._unload("current")
                        loading = self._start("candidate")
                        new = {"start_seconds": round(loading, 1), **self._measure("candidate", ask)}
                finally:
                    self._bring_back()
                    self.say("今のモデルが、また答えています")
            result = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "name": candidate["name"], "sha256": candidate["files"][0]["sha256"],
                      "engine": candidate["engine"], "passed": all(c["ok"] for c in new["checks"]), "current": now, "candidate": new}
            self._save(trial={**result, **{who: {k: v for k, v in result[who].items() if k != "answer"} for who in ("current", "candidate")}})
            return result

    def _bring_back(self) -> None:
        """The model in use, answering again."""
        self.say("今のモデルに戻します")
        for left in (2, 1, 0):
            try:
                self._unload("candidate")
                self._start("current")
                return
            except Failed as exc:
                if not left:
                    raise Failed(f"今のモデルに戻せませんでした。設定は変わっていないので、llama-swapを起動し直してください。{exc}") from None
                time.sleep(3)

    # ---- changing ----

    def _change(self, slots: dict[str, Any], undo: dict[str, Any] | None) -> None:
        with self._held():
            self._save(slots=slots, undo=undo)
            try:
                with self.may_stop:
                    self._unload("candidate")
                    self._unload("current")
                    self._start("current")
            except BaseException as exc:
                if undo is None:
                    raise
                self._save(slots=undo, undo=None)
                with contextlib.suppress(Failed):
                    self._unload("current")
                self._bring_back()
                if isinstance(exc, Failed):
                    raise Failed(f"切り替えられなかったので、前のモデルに戻しました。{exc}") from None
                raise
            self._save(undo=None)

    def switch(self, anyway: bool = False) -> dict[str, Any]:
        with self._alone():
            slots, candidate = self.state()["slots"], self._present("candidate")
            self._present("current")
            if slots.get("previous"):
                raise Failed(f"1つ前のモデル {slots['previous']['name']} がまだあります。残せるのは1つなので、先に drop previous で消してください")
            trial = self.state().get("trial") or {}
            same = trial.get("sha256") == candidate["files"][0]["sha256"] and trial.get("engine") == candidate["engine"]
            if not anyway and not (same and trial["passed"]):
                why = "候補は、試した時に不合格でした" if same else "候補をまだ試していません"
                raise Failed(f"{why}。それでも切り替えるなら --anyway を付けてください")
            self._change({"current": candidate, "previous": slots["current"]}, slots)
            return candidate

    def back(self) -> dict[str, Any]:
        with self._alone():
            slots, previous = self.state()["slots"], self._present("previous")
            self._change({**slots, "current": previous, "previous": slots["current"]}, slots)
            return previous

    def drop(self, which: str) -> dict[str, Any]:
        """Delete the files of the previous model or the candidate. Never those of the model in use."""
        with self._alone():
            if which not in ("previous", "candidate"):
                raise Failed("消せるのは previous と candidate だけです")
            slots, slot = self.state()["slots"], self._slot(which)
            paths = [Path(f["path"]) for f in slot["files"]]
            if "source" not in slot:
                raise Failed(f"{paths[0]} は、このコマンドが置いたファイルではないので消しません。手で消した後に forget {which} で登録を外してください")
            self._forget(which, slots)
            for path in paths:
                path.unlink(missing_ok=True)
            with contextlib.suppress(OSError):  # somebody put something else there: leave it
                paths[0].parent.rmdir()
            return slot

    def forget(self, which: str) -> dict[str, Any]:
        """Take a model out of the state after its files were deleted by hand."""
        with self._alone():
            if which not in ("previous", "candidate"):
                raise Failed("登録を外せるのは previous と candidate だけです")
            slot = self._slot(which)
            if left := [f["path"] for f in slot["files"] if Path(f["path"]).exists()]:
                raise Failed(f"ファイルがまだあります: {'、'.join(left)}")
            self._forget(which, self.state()["slots"])
            return slot

    def _forget(self, which: str, slots: dict[str, Any]) -> None:
        if which == "candidate":
            self._unload("candidate")
        self._save(slots={k: v for k, v in slots.items() if k != which}, **({"trial": None} if which == "candidate" else {}))
