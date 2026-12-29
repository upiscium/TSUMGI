"""The self-declared name of the service that submitted a Job.

A client names itself in the ``X-TSUMGI-Client`` header. The name is stored with the Job so that
usage can be counted per service. It is not authenticated: any client can send any name, so it must
never decide authorization, quota or scheduling. A missing or malformed name never fails a request;
the Job is stored without a name.
"""

from __future__ import annotations

import re
from typing import Any

CLIENT_NAME_HEADER = "x-tsumgi-client"
_CLIENT_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def is_client_name(value: object) -> bool:
    return isinstance(value, str) and _CLIENT_NAME.fullmatch(value) is not None


def client_name_from_request(request: Any) -> str | None:
    """The declared name, or None when it is absent, repeated or malformed. Never raises for a request."""
    # Read the raw ASGI headers: a scope without them is legal and must not fail a submission.
    scope = getattr(request, "scope", None) or {}
    values = [
        value for name, value in scope.get("headers") or ()
        if name.lower() == CLIENT_NAME_HEADER.encode("ascii")
    ]
    if len(values) != 1:
        return None
    name = values[0].decode("latin-1")
    return name if is_client_name(name) else None


__all__ = ["CLIENT_NAME_HEADER", "client_name_from_request", "is_client_name"]
