"""The gate's own settings: where it listens, where it records, and which machines exist.

Models are NOT listed here. Each machine's llama-swap config is the only place that knows them, so
adding a model touches one file. ``kind = "openai"`` is the exception: a server that is not
llama-swap (the old TSUMGI during the move) cannot describe its models, so they are named here.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

KINDS = ("chat", "embedding", "speech", "transcription")


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class MachineConfig:
    name: str
    url: str
    kind: str = "llama-swap"
    token: str | None = None
    models: tuple[Mapping[str, Any], ...] = ()
    console: str | None = None  # where the old TSUMGI has its own /admin


@dataclass(frozen=True)
class Config:
    database: str
    machines: tuple[MachineConfig, ...]
    host: str = "127.0.0.1"
    port: int = 9000
    client_token: str | None = None
    admin_user: str | None = None
    admin_hash: str | None = None
    trusted_proxies: frozenset[str] = frozenset()
    poll_seconds: float = 5.0
    timeout_seconds: float = 900.0
    max_request_mb: int = 32
    max_upload_mb: int = 200


def _keys(section: Any, allowed: set[str], where: str) -> dict[str, Any]:
    if not isinstance(section, dict):
        raise ConfigError(f"{where} must be a table")
    if unknown := set(section) - allowed:
        raise ConfigError(f"{where} has unknown keys: {', '.join(sorted(unknown))}")
    return section


def _secret(path: Any, where: str) -> str | None:
    """A token lives in its own file, so the config can be shown and backed up."""
    if path is None:
        return None
    try:
        token = Path(path).read_text().strip()
    except (OSError, TypeError) as exc:
        raise ConfigError(f"{where} cannot be read") from exc
    if not token:
        raise ConfigError(f"{where} is empty")
    return token


def _machine(raw: Any) -> MachineConfig:
    data = _keys(raw, {"name", "url", "kind", "token_file", "models", "console"}, "machines")
    name, url, kind = data.get("name"), data.get("url"), data.get("kind", "llama-swap")
    if not isinstance(name, str) or not name:
        raise ConfigError("every machine needs a name")
    console = data.get("console")
    for key, value in (("url", url), ("console", url if console is None else console)):
        if not isinstance(value, str) or urlsplit(value).scheme not in ("http", "https") or not urlsplit(value).hostname:
            raise ConfigError(f"{name}: {key} must be http:// or https://")
    models = data.get("models", [])
    if kind not in ("llama-swap", "openai"):
        raise ConfigError(f"{name}: kind must be llama-swap or openai")
    if (kind == "openai") != bool(models):
        raise ConfigError(f"{name}: models are listed for kind = \"openai\", and only there")
    if console is not None and kind != "openai":
        raise ConfigError(f"{name}: console is only for kind = \"openai\"")
    for model in models:
        _keys(model, {"id", "name", "kind", "limits", "voices"}, f"{name}.models")
        if not isinstance(model.get("id"), str) or model.get("kind") not in KINDS:
            raise ConfigError(f"{name}: a model needs an id and a kind ({', '.join(KINDS)})")
    return MachineConfig(name, url.rstrip("/"), kind, _secret(data.get("token_file"), f"{name}: token_file"), tuple(models),
                         console.rstrip("/") if console else None)


def load(path: str | Path) -> Config:
    try:
        data = tomllib.loads(Path(path).read_text())
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    plain = {"host": str, "port": int, "poll_seconds": (int, float), "timeout_seconds": (int, float),
             "max_request_mb": int, "max_upload_mb": int}
    _keys(data, {"database", "client_token_file", "admin", "machines", *plain}, "the config")
    values = {}
    for key, kind in plain.items():
        if key in data:
            if not isinstance(data[key], kind) or isinstance(data[key], bool) or (kind is not str and data[key] <= 0):
                raise ConfigError(f"{key} is not valid")
            values[key] = data[key]
    if not isinstance(data.get("database"), str):
        raise ConfigError("database is required")
    machines = tuple(_machine(raw) for raw in data.get("machines", []))
    if not machines or len({m.name for m in machines}) != len(machines):
        raise ConfigError("list at least one machine, each with its own name")
    if sum(m.console is not None for m in machines) > 1:
        raise ConfigError("only one machine can have a console")
    admin = _keys(data.get("admin", {}), {"user", "password_hash", "trusted_proxies"}, "admin")
    if admin and not (isinstance(admin.get("user"), str) and isinstance(admin.get("password_hash"), str)):
        raise ConfigError("admin needs user and password_hash (make one with: tsumgi-gate hash-password)")
    if admin:
        from .auth import parse_hash
        parse_hash(admin["password_hash"])
    return Config(
        database=data["database"], machines=machines, client_token=_secret(data.get("client_token_file"), "client_token_file"),
        admin_user=admin.get("user"), admin_hash=admin.get("password_hash"),
        trusted_proxies=frozenset(admin.get("trusted_proxies", ())), **values,
    )
