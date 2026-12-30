"""The status page and what it can do: look, check a model on Hugging Face, lend and take back a GPU."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from .auth import Door
from .fleet import Fleet, Refused
from .model_check import HuggingFaceClient, ModelCheckError, UpstreamError, check_model
from .overview import build

_UI = Path(__file__).with_name("ui")
_HEADERS = {
    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "cache-control": "no-store", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
}


class Admin:
    def __init__(self, fleet: Fleet, door: Door, hugging_face: HuggingFaceClient | None = None) -> None:
        self.fleet, self.door, self.hugging_face = fleet, door, hugging_face or HuggingFaceClient()

    def routes(self) -> list[Route]:
        page = lambda name: self._guard(lambda _: _file(name))  # noqa: E731
        return [
            Route("/admin", page("index.html")), Route("/admin/", page("index.html")),
            Route("/admin/app.js", page("app.js")), Route("/admin/app.css", page("app.css")),
            Route("/admin/api/overview", self._guard(self.overview)),
            Route("/admin/api/lend", self._guard(self.lend), methods=["POST"]),
            Route("/admin/api/return", self._guard(self.take_back), methods=["POST"]),
            Route("/admin/api/model-check", self._guard(self.model_check), methods=["POST"]),
        ]

    def _guard(self, handler: Callable[[Request], Awaitable[Response]]) -> Callable[[Request], Awaitable[Response]]:
        async def guarded(request: Request) -> Response:
            response = await self.door.refuse(request)
            # The browser sends the password by itself, so another site could press a button here. A JSON
            # body from another site needs a permission that this server never gives.
            if response is None and request.method == "POST" and (
                    request.headers.get("content-type", "").split(";")[0] != "application/json"
                    or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"):
                response = JSONResponse({"error": "この画面からの操作だけを受け付けます"}, 403)
            try:
                response = response or await handler(request)
            except Refused as exc:
                response = JSONResponse({"error": exc.message}, exc.status)
            response.headers.update(_HEADERS)
            return response
        return guarded

    async def overview(self, _: Request) -> Response:
        return JSONResponse(build(self.fleet, time.time()))

    async def lend(self, request: Request) -> Response:
        data = await _body(request)
        await self.fleet.lend(data.get("machine"), data.get("gpus"))
        return await self.overview(request)

    async def take_back(self, request: Request) -> Response:
        data = await _body(request)
        self.fleet.take_back(data.get("machine"), data.get("gpus"))
        return await self.overview(request)

    async def model_check(self, request: Request) -> Response:
        machines = [{"name": m.name, "vram_mb": sum(g.get("total_mb", 0) for g in m.gpus.values()), "ram_mb": m.memory[1] if m.memory else 0}
                    for m in self.fleet.machines.values() if m.up and m.gpus]
        try:
            async with asyncio.timeout(30):
                return JSONResponse(await check_model((await _body(request)).get("url"), machines, self.hugging_face))
        except ModelCheckError as exc:
            raise Refused(400, "model_check", str(exc)) from None
        except UpstreamError as exc:
            raise Refused(502, "model_check", str(exc)) from None
        except (httpx.HTTPError, TimeoutError):
            raise Refused(502, "model_check", "Hugging Face につながりません。しばらくしてからやり直してください") from None


async def _file(name: str) -> Response:
    return FileResponse(_UI / name)


async def _body(request: Request) -> dict[str, Any]:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > 4096:
            raise Refused(413, "too_large", "入力が長すぎます")
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise Refused(400, "invalid_json", "入力の形が正しくありません")
    return data
