"""``tsumgi-gate serve <config>``, ``tsumgi-gate check <config>`` and ``tsumgi-gate hash-password``."""

from __future__ import annotations

import asyncio
import contextlib
import getpass
import logging
import sys
from collections.abc import AsyncIterator

import httpx
import uvicorn
from starlette.applications import Starlette

from .admin import Admin
from .api import Api
from .auth import MIN_LENGTH, Door, hash_password
from .config import Config, ConfigError, load
from .fleet import Fleet
from .old_console import Console
from .store import Store


def create_app(config: Config, transport: httpx.AsyncBaseTransport | None = None) -> Starlette:
    """``transport`` replaces the network to the machines, for tests."""
    store = Store(config.database)
    fleet = Fleet(config, store, transport)
    console = next((Console(m, fleet.http) for m in fleet.machines.values() if m.config.console), None)
    routes = Api(fleet).routes()
    if config.admin_user and config.admin_hash:  # without a password there is no page: it can stop models
        routes += Admin(fleet, Door(config.admin_user, config.admin_hash, config.trusted_proxies), console).routes()

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        await fleet.poll_all()
        watcher = asyncio.create_task(fleet.run())
        yield
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        if console is not None:
            await console.stop()
        await fleet.http.aclose()
        store.close()

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.fleet, app.state.console = fleet, console
    return app


def main() -> int:
    match sys.argv[1:]:
        case ["hash-password"]:
            password = getpass.getpass("Password: ")
            if len(password) < MIN_LENGTH or getpass.getpass("Again: ") != password:
                print(f"Use at least {MIN_LENGTH} characters, the same twice.", file=sys.stderr)
                return 1
            print(hash_password(password))
            return 0
        case ["check" | "serve" as command, path]:
            try:
                config = load(path)
            except (ConfigError, ValueError) as exc:
                print(f"config: {exc}", file=sys.stderr)
                return 2
            if command == "serve":
                logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
                logging.getLogger("httpx").setLevel(logging.WARNING)
                # Access lines carry addresses and query strings; the usage record is the log that matters.
                uvicorn.run(create_app(config), host=config.host, port=config.port, access_log=False, timeout_graceful_shutdown=30)
            return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
