"""tsumgi-control service entrypoint."""

from __future__ import annotations

import argparse
import os
import tomllib
from pathlib import Path
from typing import Any

import uvicorn

from ..gateway.api import create_chat_router, load_chat_catalog
from ..gateway.embedding_api import (
    create_embedding_router,
    load_embedding_catalog,
)
from ..gateway.decision_api import (
    create_decision_router,
    load_decision_catalog,
)
from .api import create_app
from .audio_gateway_config import load_audio_gateway_config
from .auth import ClientAuthMode
from .overview import ConsoleProfile, catalog_profiles, names_from_config
from .postgres import PostgresControlRepository
from .worker_auth import load_worker_credentials


def _load_toml(path: str) -> dict[str, Any]:
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def _catalog_profile_names(catalog: object) -> dict[str, str]:
    """deployment revision -> profile id, for the operator console."""
    names: dict[str, str] = {}
    for profile in getattr(catalog, "profiles", ()):
        try:
            names[profile.resolved.deployment.revision] = profile.profile_id
        except AttributeError:
            continue
    return names


def build_app(config_path: str):
    try:
        config = _load_toml(config_path)
    except (OSError, ValueError):
        raise RuntimeError("Control configuration is invalid") from None
    section = dict(config.get("control") or {})
    chat_section = dict(config.get("chat_gateway") or {})
    embedding_section = dict(config.get("embedding_gateway") or {})
    decision_section = dict(config.get("decision_gateway") or {})

    database_url = os.environ.get("TSUMGI_DATABASE_URL", "")
    client_token = os.environ.get("TSUMGI_CLIENT_TOKEN", "")
    worker_token = os.environ.get("TSUMGI_WORKER_TOKEN", "")
    try:
        client_auth = ClientAuthMode(
            str(section.get("client_auth", ClientAuthMode.BEARER.value))
        )
    except ValueError as exc:
        raise RuntimeError(
            "control.client_auth must be bearer or none"
        ) from exc

    audio_config = load_audio_gateway_config(
        config.get("audio_gateway", {}), client_auth=client_auth,
    )

    if not database_url:
        raise RuntimeError("TSUMGI_DATABASE_URL is required")
    if (
        client_auth is ClientAuthMode.BEARER
        and not client_token
    ):
        raise RuntimeError(
            "TSUMGI_CLIENT_TOKEN is required when "
            "control.client_auth=bearer"
        )
    # Under control.client_auth=none the audio gateway is open like the other gateways (issue #53):
    # access control is the network boundary. Under bearer it needs its own distinct token.
    if (audio_config is not None and client_auth is ClientAuthMode.BEARER
            and client_token == worker_token):
        raise RuntimeError("audio_gateway requires distinct client and worker tokens")
    fence_section = config.get("audio_epoch_fencing", {})
    if (not isinstance(fence_section, dict) or set(fence_section) - {"enabled"}
            or type(fence_section.get("enabled", False)) is not bool):
        raise RuntimeError("audio_epoch_fencing configuration is invalid")
    epoch_operator_token = None
    if fence_section.get("enabled", False):
        epoch_operator_token = os.environ.get("TSUMGI_AUDIO_EPOCH_OPERATOR_TOKEN", "")
        if (client_auth is not ClientAuthMode.BEARER or not epoch_operator_token
                or epoch_operator_token in (client_token, worker_token)
                or (audio_config is not None and audio_config.token is not None
                    and epoch_operator_token == audio_config.token)):
            raise RuntimeError("audio epoch fencing requires a distinct operator bearer token")
    prep_section = config.get("audio_epoch_preparation", {})
    if (not isinstance(prep_section, dict) or set(prep_section) - {"enabled", "ttl_seconds"}
            or type(prep_section.get("enabled", False)) is not bool
            or (type(prep_section.get("ttl_seconds", 60)) is not int
                or not 1 <= prep_section.get("ttl_seconds", 60) <= 300)):
        raise RuntimeError("audio_epoch_preparation configuration is invalid")
    preparation_ttl = prep_section.get("ttl_seconds", 60) if prep_section.get("enabled", False) else None
    worker_auth = config.get("worker_auth", {})
    if (not isinstance(worker_auth, dict)
            or set(worker_auth) - {"mode", "credentials_file"}
            or worker_auth.get("mode", "shared") not in ("shared", "per-worker")):
        raise RuntimeError("invalid worker authentication configuration")
    worker_credentials = None
    if worker_auth.get("mode", "shared") == "per-worker":
        if client_auth is not ClientAuthMode.BEARER:
            raise RuntimeError("per-worker authentication requires client bearer authentication")
        try:
            worker_credentials = load_worker_credentials(worker_auth.get("credentials_file"))
            worker_credentials.reject_token_collisions((
                worker_token, client_token, epoch_operator_token,
                None if audio_config is None else audio_config.token,
            ))
        except ValueError:
            raise RuntimeError("invalid worker credentials configuration") from None
    else:
        if "credentials_file" in worker_auth:
            raise RuntimeError("worker credentials require per-worker authentication mode")
        if not worker_token:
            raise RuntimeError("TSUMGI_WORKER_TOKEN is required")

    repository = PostgresControlRepository(
        database_url,
        worker_ttl_seconds=int(section.get("worker_ttl_seconds", 60)),
        lease_seconds=int(section.get("lease_seconds", 300)),
        audio_lease_seconds=(
            None if audio_config is None else audio_config.claim_lease_seconds
        ),
        event_max_count=int(section.get("event_max_count", 4096)),
        event_max_payload_bytes=int(
            section.get("event_max_payload_bytes", 65536)
        ),
        event_max_total_bytes=int(
            section.get("event_max_total_bytes", 4 * 1024 * 1024)
        ),
        event_max_read=int(section.get("event_max_read", 512)),
        pool_min_size=int(section.get("db_pool_min_size", 1)),
        pool_max_size=int(section.get("db_pool_max_size", 10)),
        pool_timeout_seconds=float(section.get("db_pool_timeout_seconds", 2.0)),
    )
    audio_setup = audio_config.build(repository) if audio_config is not None else None
    audio_input_channel = audio_setup.input_channel if audio_setup is not None else None
    audio_output_channel = audio_setup.output_channel if audio_setup is not None else None
    audio_routers = audio_setup.routers if audio_setup is not None else ()
    admin_section = dict(config.get("admin_ui") or {})
    if type(admin_section.get("enabled", False)) is not bool:
        raise RuntimeError("admin_ui.enabled must be boolean")
    admin_hosts = admin_section.get("allowed_hosts", [])
    if not isinstance(admin_hosts, list) or not all(isinstance(h, str) for h in admin_hosts):
        raise RuntimeError("admin_ui.allowed_hosts must be a list of host names")
    try:
        admin_names = names_from_config(admin_section)
    except ValueError as exc:
        raise RuntimeError(str(exc)) from None
    admin_auth = None
    admin_user = admin_section.get("username")
    admin_hash = admin_section.get("password_hash")
    admin_file = admin_section.get("credentials_file")
    if (admin_user is None) != (admin_hash is None):
        raise RuntimeError("admin_ui.username and admin_ui.password_hash must be set together")
    if admin_user is not None and admin_file is not None:
        raise RuntimeError("admin_ui: use either username + password_hash or credentials_file, not both")
    if admin_user is not None or admin_file is not None:
        if admin_file is not None and (not isinstance(admin_file, str) or not admin_file.strip()):
            raise RuntimeError("admin_ui.credentials_file must be a path")
        if admin_user is not None and (not isinstance(admin_user, str) or not isinstance(admin_hash, str)):
            raise RuntimeError("admin_ui.username and admin_ui.password_hash must be text")
        from .admin_auth import BasicAuth, CredentialsFile, StaticCredentials

        proxies = admin_section.get("trusted_proxies", [])
        if not isinstance(proxies, list) or not all(isinstance(p, str) for p in proxies):
            raise RuntimeError("admin_ui.trusted_proxies must be a list of addresses")
        try:
            if admin_section.get("enabled", False):  # a disabled console writes no setup code
                source = (
                    CredentialsFile(admin_file) if admin_file is not None
                    else StaticCredentials(admin_user, admin_hash)
                )
                admin_auth = BasicAuth(source, trusted_proxies=proxies)
                if not proxies:
                    import logging

                    logging.getLogger(__name__).warning(
                        "admin_ui.trusted_proxies is empty: behind a reverse proxy every client shares "
                        "one login lockout, so set it to the proxy address"
                    )
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
    if preparation_ttl is not None and worker_credentials is None:
        raise RuntimeError("audio_epoch_preparation requires worker_auth.mode = per-worker")
    profile_names: dict[str, str] = {}
    console_profiles: list[ConsoleProfile] = []
    try:
        app = create_app(
            repository,
            audio_input_channel=audio_input_channel,
            audio_output_channel=audio_output_channel,
            client_token=client_token or None,
            worker_token=worker_token,
            client_auth=client_auth,
            maintenance_interval_seconds=float(section.get("maintenance_interval_seconds", 5.0)),
            audio_epoch_operator_token=epoch_operator_token,
            worker_credentials=worker_credentials,
            audio_preparation_ttl_seconds=preparation_ttl,
            audio_text_retention_seconds=(
                None if audio_config is None else audio_config.text_retention_seconds
            ),
        )

        enabled = chat_section.get("enabled", False)
        if type(enabled) is not bool:
            raise RuntimeError("chat_gateway.enabled must be boolean")
        if enabled:
            catalog_path = str(chat_section.get("catalog", "")).strip()
            if not catalog_path:
                raise RuntimeError(
                    "chat_gateway.catalog is required when chat gateway is enabled"
                )
            catalog = load_chat_catalog(catalog_path)
            profile_names.update(_catalog_profile_names(catalog))
            console_profiles.extend(catalog_profiles(catalog))
            app.include_router(
                create_chat_router(
                    repository,
                    catalog,
                    client_auth=client_auth,
                    client_token=client_token or None,
                    poll_interval_seconds=float(
                        chat_section.get("poll_interval_seconds", 0.05)
                    ),
                    max_pending_admissions=chat_section.get(
                        "max_pending_admissions", 8
                    ),
                    admission_wait_seconds=chat_section.get(
                        "admission_wait_seconds", 0.0
                    ),
                    max_admission_waiters=chat_section.get(
                        "max_admission_waiters", 16
                    ),
                )
            )

        embedding_enabled = embedding_section.get("enabled", False)
        if type(embedding_enabled) is not bool:
            raise RuntimeError("embedding_gateway.enabled must be boolean")
        if embedding_enabled:
            catalog_path = str(
                embedding_section.get("catalog", "")
            ).strip()
            if not catalog_path:
                raise RuntimeError(
                    "embedding_gateway.catalog is required when "
                    "embedding gateway is enabled"
                )
            embedding_catalog = load_embedding_catalog(catalog_path)
            profile_names.update(_catalog_profile_names(embedding_catalog))
            console_profiles.extend(catalog_profiles(embedding_catalog))
            app.include_router(
                create_embedding_router(
                    repository,
                    embedding_catalog,
                    client_auth=client_auth,
                    client_token=client_token or None,
                    poll_interval_seconds=float(
                        embedding_section.get(
                            "poll_interval_seconds",
                            0.05,
                        )
                    ),
                )
            )

        decision_enabled = decision_section.get("enabled", False)
        if type(decision_enabled) is not bool:
            raise RuntimeError("decision_gateway.enabled must be boolean")
        if decision_enabled:
            catalog_path = str(
                decision_section.get("catalog", "")
            ).strip()
            if not catalog_path:
                raise RuntimeError(
                    "decision_gateway.catalog is required when "
                    "decision gateway is enabled"
                )
            decision_catalog = load_decision_catalog(catalog_path)
            profile_names.update(_catalog_profile_names(decision_catalog))
            console_profiles.extend(catalog_profiles(decision_catalog))
            app.include_router(
                create_decision_router(
                    repository,
                    decision_catalog,
                    client_auth=client_auth,
                    client_token=client_token or None,
                    poll_interval_seconds=float(
                        decision_section.get(
                            "poll_interval_seconds",
                            0.05,
                        )
                    ),
                )
            )
        for router in audio_routers:
            app.include_router(router)
        if audio_config is not None:
            profile_names.update(_catalog_profile_names(audio_config.catalog))
            console_profiles.extend(catalog_profiles(audio_config.catalog))
        if admin_section.get("enabled", False):
            # Basic authentication when username and password_hash are set;
            # without them there is none (see control/admin.py). Off unless asked for.
            from .admin import create_admin_router

            app.include_router(
                create_admin_router(
                    repository,
                    profile_names=profile_names,
                    profiles=console_profiles,
                    names=admin_names,
                    allowed_hosts=admin_hosts,
                    auth=admin_auth,
                )
            )
        return app
    except Exception:
        if audio_setup is not None:
            audio_setup.rollback()
        raise


def main() -> None:
    parser = argparse.ArgumentParser(prog="tsumgi-control")
    parser.add_argument("--config", required=True)
    args = parser.parse_args()

    config = _load_toml(args.config)
    section = dict(config.get("control") or {})
    host = str(section.get("host", "127.0.0.1"))
    port = int(section.get("port", 9000))

    app = build_app(args.config)
    uvicorn.run(
        app,
        host=host,
        port=port,
        access_log=bool(section.get("access_log", False)),
    )


if __name__ == "__main__":
    main()
