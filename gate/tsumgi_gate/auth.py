"""The admin page's password: HTTP Basic against a scrypt hash, with a brake on guessing."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import os
import time
from collections import deque

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

N, R, P = 2**14, 8, 1
MIN_LENGTH = 12
MAX_FAILURES, WINDOW = 5, 300.0


def hash_password(password: str, salt: bytes | None = None) -> str:
    """``scrypt$N$r$p$salt$key``, the same form as the old console, so its hash can be moved over."""
    salt = os.urandom(16) if salt is None else salt
    key = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=32, maxmem=64 * 1024 * 1024)
    return f"scrypt${N}${R}${P}${base64.b64encode(salt).decode()}${base64.b64encode(key).decode()}"


def parse_hash(value: str) -> bytes:
    """The salt. Other scrypt costs are refused, so checking one password always costs the same."""
    try:
        scheme, n, r, p, salt, key = value.split("$")
        if (scheme, int(n), int(r), int(p)) != ("scrypt", N, R, P) or len(base64.b64decode(key, validate=True)) != 32:
            raise ValueError
        return base64.b64decode(salt, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("password_hash must be made with: tsumgi-gate hash-password") from None


class Door:
    def __init__(self, user: str, password_hash: str, trusted_proxies: frozenset[str] = frozenset(), clock=time.monotonic) -> None:
        self.user, self.hash, self.salt = user, password_hash, parse_hash(password_hash)
        self.trusted, self.clock = trusted_proxies, clock
        self.failures: dict[str, deque[float]] = {}
        self.slot = asyncio.Semaphore(2)
        self.good: bytes | None = None  # digest of the last right header: the page asks every 5 seconds

    def _who(self, request: Request) -> str:
        peer = request.client.host if request.client else "unknown"
        if peer in self.trusted:  # only the proxy in front may name the real caller
            return request.headers.get("x-forwarded-for", "").rsplit(",", 1)[-1].strip() or peer
        return peer

    async def _right(self, header: str) -> bool:
        digest = hashlib.sha256(header.encode()).digest()
        if self.good is not None and hmac.compare_digest(digest, self.good):
            return True
        try:
            user, _, password = base64.b64decode(header[6:].strip(), validate=True).decode().partition(":")
        except (ValueError, binascii.Error):
            return False
        async with self.slot:
            made = await asyncio.to_thread(hash_password, password[:256], self.salt)
        # Both are compared every time, so the answer's time does not say which one was wrong.
        if hmac.compare_digest(made, self.hash) & hmac.compare_digest(user.encode(), self.user.encode()):
            self.good = digest
            return True
        return False

    async def refuse(self, request: Request) -> Response | None:
        """None to let the request in, else the answer."""
        who, now = self._who(request), self.clock()
        self.failures = {k: v for k, v in self.failures.items() if now - v[-1] < WINDOW}
        failed = self.failures.get(who, deque())
        if len(failed) >= MAX_FAILURES:
            return JSONResponse({"error": "失敗した回数が多すぎます。5分ほど待ってからやり直してください"}, 429, {"retry-after": str(int(WINDOW))})
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            if await self._right(header):
                self.failures.pop(who, None)
                return None
            self.failures.setdefault(who, deque(maxlen=MAX_FAILURES)).append(now)
        return JSONResponse({"error": "認証が必要です"}, 401, {"www-authenticate": 'Basic realm="TSUMGI", charset="UTF-8"'})
