"""The status page and what it can do: look, lend and take back a GPU."""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route

from .auth import Door
from .fleet import Fleet, Refused
from .old_console import Console, merge
from .overview import build

_UI = Path(__file__).with_name("ui")
_HEADERS = {
    "content-security-policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                               "img-src 'self'; font-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "cache-control": "no-store", "x-content-type-options": "nosniff", "referrer-policy": "no-referrer",
}


class Admin:
    def __init__(self, fleet: Fleet, door: Door, console: Console | None = None) -> None:
        self.fleet, self.door, self.console = fleet, door, console

    def routes(self) -> list[Route]:
        page = lambda name: self._guard(lambda _: _file(name))  # noqa: E731
        return [
            Route("/admin", page("index.html")), Route("/admin/", page("index.html")),
            Route("/admin/app.js", page("app.js")), Route("/admin/app.css", page("app.css")), Route("/admin/sky.js", page("sky.js")),
            *(Route(f"/admin/fonts/{f.name}", page(f"fonts/{f.name}")) for f in sorted((_UI / "fonts").glob("*.woff2"))),
            Route("/admin/api/overview", self._guard(self.overview)),
            Route("/admin/api/lend", self._guard(self.lend), methods=["POST"]),
            Route("/admin/api/return", self._guard(self.take_back), methods=["POST"]),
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
            if request.url.path.startswith("/admin/fonts/") and response.status_code == 200:
                response.headers["cache-control"] = "private, max-age=604800"
            return response
        return guarded

    async def overview(self, request: Request) -> Response:
        if self.console is None:
            return JSONResponse(build(self.fleet, time.time()))
        machine = self.console.machine
        fresh = await self.console.look(request.headers["authorization"])
        return JSONResponse(merge(build(self.fleet, time.time(), machine.name if fresh else None), machine, self.console.known, fresh))

    async def lend(self, request: Request) -> Response:
        data = await _body(request)
        await self.fleet.lend(data.get("machine"), data.get("gpus"))
        return await self.overview(request)

    async def take_back(self, request: Request) -> Response:
        data = await _body(request)
        self.fleet.take_back(data.get("machine"), data.get("gpus"))
        return await self.overview(request)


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
