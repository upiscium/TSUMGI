"""The addresses that services call. Same URLs and model names as before, OpenAI-shaped."""

from __future__ import annotations

import asyncio
import hmac
import json
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from . import audio
from .fleet import Call, Fleet, Refused

_CLIENT = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def error(status: int, code: str, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    kind = "invalid_request_error" if status < 500 else "server_error"
    return JSONResponse({"error": {"message": message, "type": kind, "code": code}}, status, headers)


def client_name(request: Request) -> str | None:
    """The name a service gives itself. Not authenticated; a missing or odd name never fails a call."""
    names = request.headers.getlist("x-tsumgi-client")
    return names[0] if len(names) == 1 and _CLIENT.fullmatch(names[0]) else None


async def _gone(request: Request) -> None:
    while (await request.receive())["type"] != "http.disconnect":
        pass


async def unless_gone[T](request: Request, work: Awaitable[T]) -> T:
    """``work``, cancelled when the caller hangs up, so that a GPU does not finish an answer nobody reads."""
    task, gone = asyncio.ensure_future(work), asyncio.ensure_future(_gone(request))
    try:
        await asyncio.wait({task, gone}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            raise ClientDisconnect
        return task.result()
    finally:
        for each in (task, gone):
            each.cancel()
        await asyncio.gather(task, gone, return_exceptions=True)


def _named(text: bytes, name: str) -> bytes:
    """A JSON answer that carries the model name the caller asked for: some callers refuse any other."""
    try:
        data = json.loads(text)
    except ValueError:
        return text
    if not isinstance(data, dict) or data.get("model") in (None, name):
        return text
    return json.dumps({**data, "model": name}, ensure_ascii=False).encode()


def _outcome(status: int) -> tuple[str, str | None]:
    if status < 400:
        return "succeeded", None
    return "failed", "bad_request" if status < 500 and status != 429 else "busy" if status == 429 else "engine_error"


class Relay(StreamingResponse):
    """A streamed answer whose call always ends, even when the caller hung up before the first byte."""

    def __init__(self, fleet: Fleet, call: Call, upstream: httpx.Response, name: str) -> None:
        super().__init__(self._relay(), upstream.status_code, media_type=upstream.headers["content-type"],
                         headers={"cache-control": "no-cache", "x-accel-buffering": "no"})
        self.fleet, self.call, self.upstream, self.name = fleet, call, upstream, name
        self.outcome: tuple[str, str | None] = ("cancelled", None)  # unless the answer reaches its end

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.fleet.end(self.call, *self.outcome)
            await self.upstream.aclose()

    async def _relay(self) -> AsyncIterator[bytes]:
        end, rest, reason = b"", b"", None
        try:
            async for chunk in self.upstream.aiter_raw():
                end = (end + chunk)[-64:]
                *lines, rest = (rest + chunk).split(b"\n")  # a piece may end in the middle of a line
                if lines:
                    yield b"".join(self._line(line) + b"\n" for line in lines)
            if rest:
                yield self._line(rest)
            # llama-swap ends the stream politely even when the engine died in the middle of it.
            if self.upstream.status_code < 400 and b"[DONE]" not in end:
                reason = "cut_off"
        except httpx.HTTPError as exc:
            reason = "timeout" if isinstance(exc, httpx.TimeoutException) else "cut_off"
        if reason:  # the status line is long gone, so say it in the stream
            message = {"message": f"{self.call.model.id} の答えが途中で切れました", "type": "server_error", "code": reason}
            yield f"\n\ndata: {json.dumps({'error': message}, ensure_ascii=False)}\n\n".encode()
        self.outcome = ("failed", reason) if reason else _outcome(self.upstream.status_code)

    def _line(self, line: bytes) -> bytes:
        return b"data: " + _named(line[6:], self.name) if line.startswith(b"data: {") else line


class Api:
    def __init__(self, fleet: Fleet) -> None:
        self.fleet, self.config = fleet, fleet.config

    def routes(self) -> list[Route]:
        post = {
            "/v1/chat/completions": self.chat, "/v1/embeddings": self.embeddings,
            "/v1/audio/speech": self.speech, "/v1/audio/transcriptions": self.transcriptions,
        }
        return [
            Route("/machine/{action:str}", self.machine, methods=["POST"]),
            Route("/v1/health", lambda _: JSONResponse({"status": "ok"})),
            Route("/v1/ready", self.ready),
            Route("/v1/models", self._guard(self.models)),
            Route("/v1/audio/voices", self._guard(self.voices)),
            *(Route(path, self._guard(handler), methods=["POST"]) for path, handler in post.items()),
        ]

    def _guard(self, handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        async def guarded(request: Request) -> Response:
            token = self.config.client_token
            if token and not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {token}".encode()):
                return error(401, "unauthorized", "鍵が違うか、付いていません", {"www-authenticate": "Bearer"})
            try:
                return await handler(request)
            except Refused as exc:
                return error(exc.status, exc.code, exc.message, {"retry-after": "30"} if exc.status == 503 else None)
            except ClientDisconnect:
                return Response(status_code=499)
        return guarded

    async def machine(self, request: Request) -> Response:
        """A machine holds, releases or looks at one of its own models. It signs with the key that the gate uses for it."""
        signed = request.headers.get("authorization", "").encode()
        machine = next((m for m in self.fleet.machines.values() if m.config.token
                        and hmac.compare_digest(signed, f"Bearer {m.config.token}".encode())), None)
        if machine is None:
            return error(401, "unauthorized", "機械の鍵が違うか、付いていません", {"www-authenticate": "Bearer"})
        try:
            model = (await self._json(request)).get("model")
            match request.path_params["action"]:
                case "hold":
                    return JSONResponse({"running": self.fleet.hold(machine, model)})
                case "look":
                    return JSONResponse({"lent": self.fleet.lent_since(self.fleet.own(machine, model)) is not None})
                case "release":
                    self.fleet.release(machine, model)
                    return JSONResponse({})
            return error(404, "not_found", "その操作はありません")
        except Refused as exc:
            return error(exc.status, exc.code, exc.message)

    # ---- reading ----

    async def ready(self, _: Request) -> Response:
        up = [m.name for m in self.fleet.machines.values() if m.up]
        return JSONResponse({"ready": bool(up)}, 200 if up else 503)

    async def models(self, _: Request) -> Response:
        ids = sorted({(m.id, m.kind) for m in self.fleet.models()})
        return JSONResponse({"object": "list", "data": [
            {"id": i, "object": "model", "created": 0, "owned_by": "tsumgi", "kind": kind} for i, kind in ids]})

    async def voices(self, request: Request) -> Response:
        wanted = request.query_params.get("model")
        found = [m for m in self.fleet.models() if m.kind == "speech" and wanted in (None, m.id)]
        if wanted and not found:
            raise Refused(404, "model_not_found", f"{wanted} という読み上げのモデルはありません")
        return JSONResponse({"object": "list", "model": wanted, "data": [
            {"alias": alias, "model": m.id, "attribution": about.get("credit") if isinstance(about, dict) else None}
            for m in found for alias, about in m.voices.items()]})

    # ---- passing on ----

    async def _json(self, request: Request) -> dict[str, Any]:
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > self.config.max_request_mb * 1024 * 1024:
                raise Refused(413, "too_large", f"依頼が大きすぎます（{self.config.max_request_mb}MBまで）")
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            raise Refused(400, "invalid_json", "依頼がJSONの形になっていません")
        return data

    async def _run(self, request: Request, call: Call, work: Awaitable[Response]) -> Response:
        """One call from start to end, recorded whatever happens. A streamed answer records its own end."""
        status, reason = "failed", "gate_error"
        try:
            response = await unless_gone(request, work)
            if isinstance(response, Relay):
                status = "streaming"
            else:
                status, reason = _outcome(response.status_code)
            return response
        except (ClientDisconnect, asyncio.CancelledError):
            status, reason = "cancelled", None
            raise
        except Refused:
            reason = "bad_request"
            raise
        except httpx.TimeoutException:
            reason = "timeout"
            raise Refused(504, "timeout", f"{call.model.id} が時間内に答えませんでした") from None
        except httpx.HTTPError:
            reason = "unreachable"
            raise Refused(502, "machine_down", f"{call.model.id} を動かす機械 {call.model.machine.name} につながりません") from None
        finally:
            if status != "streaming":
                self.fleet.end(call, status, reason)

    async def _forward(self, call: Call, path: str, name: str | None = None, **content: Any) -> Response:
        machine, headers = call.model.machine, self.fleet.headers(call.model.machine)
        if call.client:
            headers["x-tsumgi-client"] = call.client
        upstream = await self.fleet.http.send(
            self.fleet.http.build_request("POST", machine.config.url + path, headers=headers, **content), stream=True)
        kind = upstream.headers.get("content-type", "application/json")
        if not kind.startswith("text/event-stream"):
            try:
                answer = await upstream.aread()
                return Response(_named(answer, name) if name else answer, upstream.status_code, media_type=kind)
            finally:
                await upstream.aclose()
        return Relay(self.fleet, call, upstream, name or call.model.id)

    async def chat(self, request: Request) -> Response:
        data = await self._json(request)
        call = self.fleet.begin(data.get("model"), "chat", client_name(request))
        return await self._run(request, call, self._forward(call, "/v1/chat/completions", data["model"], json=data))

    async def embeddings(self, request: Request) -> Response:
        data = await self._json(request)
        role = data.pop("x_tsumgi_input_type", None)
        call = self.fleet.begin(data.get("model"), "embedding", client_name(request))
        if role is not None and call.model.machine.config.kind == "openai":
            data["x_tsumgi_input_type"] = role  # the old TSUMGI adds the words itself
        elif role is not None and (words := call.model.prefix.get(str(role))):
            texts = data.get("input")
            data["input"] = [f"{words}{t}" for t in texts] if isinstance(texts, list) else f"{words}{texts}"
        return await self._run(request, call, self._forward(call, "/v1/embeddings", data["model"], json=data))

    async def speech(self, request: Request) -> Response:
        data = await self._json(request)
        text = data.get("input")
        if not isinstance(text, str) or not text.strip():
            raise Refused(400, "no_text", "読み上げる文字（input）がありません")
        if data.setdefault("response_format", "wav") != "wav":
            raise Refused(400, "unsupported_format", "読み上げの形式は wav だけです")
        call = self.fleet.begin(data.get("model"), "speech", client_name(request))

        async def speak() -> Response:
            voice = audio.voice_of(call, data.get("voice"))
            if call.model.engine == "voicevox":
                sound = await audio.voicevox(self.fleet, call, text, voice)
                answer = Response(sound.content, sound.status_code, media_type=sound.headers.get("content-type"))
            else:
                answer = await self._forward(call, "/v1/audio/speech", json=data)
            answer.headers.update(audio.credit_header(voice))
            return answer
        return await self._run(request, call, speak())

    async def transcriptions(self, request: Request) -> Response:
        size = request.headers.get("content-length", "")
        if not size.isdigit():  # the form is kept on disk while it arrives, so its size must be known first
            raise Refused(411, "length_required", "録音の大きさ（Content-Length）が付いていません")
        if int(size) > self.config.max_upload_mb * 1024 * 1024:
            raise Refused(413, "too_large", f"録音が大きすぎます（{self.config.max_upload_mb}MBまで）")
        try:
            form = await request.form(max_files=1, max_fields=20)
        except (MultiPartException, HTTPException):
            raise Refused(400, "invalid_form", "依頼がフォーム（multipart/form-data）の形になっていません") from None
        try:
            upload = form.get("file")
            if upload is None or isinstance(upload, str):
                raise Refused(400, "no_recording", "録音のファイル（file）がありません")
            fields = {k: v for k, v in form.multi_items() if isinstance(v, str)}
            call = self.fleet.begin(fields.get("model"), "transcription", client_name(request))

            async def transcribe() -> Response:
                with tempfile.NamedTemporaryFile() as original:  # some formats keep their index at the end
                    while chunk := await upload.read(1024 * 1024):
                        original.write(chunk)
                    original.flush()
                    wav = await audio.to_wav(Path(original.name))
                return await self._forward(call, "/v1/audio/transcriptions", data=fields,
                                           files={"file": ("recording.wav", wav, "audio/wav")})
            return await self._run(request, call, transcribe())
        finally:
            await form.close()
