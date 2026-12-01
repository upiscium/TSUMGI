"""#247 R1: bounded discovery of *user-managed* local VOICEVOX, no admission.

A successful compatibility observation is NOT process ownership, license proof,
loaded-model attestation, a ManagedRuntime, or Worker serving readiness.
Only the user's already-running local engine is queried; no installation,
launch, config-write endpoint, provider registry, Control or Worker access.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
from dataclasses import dataclass, field
from enum import Enum
from urllib.parse import urlsplit
from uuid import UUID

from .voicevox_http import _decoded_json, _read_response

_DEFAULT_ENDPOINT = "http://127.0.0.1:50021"
_VERSION_LIMIT = 256
_SPEAKERS_LIMIT = 256 * 1024
_MAX_STYLES = 1024
_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}\Z")


def _invalid() -> ValueError:
    return ValueError("VOICEVOX discovery config is invalid")


def _uuid(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        parsed = UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return parsed.int != 0 and str(parsed) == value


@dataclass(frozen=True, slots=True)
class VoicevoxEnginePolicy:
    """Reviewed identity an observed engine must show before anything is built on it (#309 D7).

    Neither field proves process ownership or the bytes of the engine; they only refuse a server
    that is plainly not the reviewed one: another version, or a catalog without the reviewed voice.
    """

    versions: frozenset
    required_styles: tuple  # ((speaker_uuid, style_id), ...), each must be present

    def __post_init__(self) -> None:
        if (
            type(self.versions) is not frozenset or not self.versions
            or any(type(v) is not str or _VERSION.fullmatch(v) is None for v in self.versions)
            or type(self.required_styles) is not tuple
            or any(
                type(pair) is not tuple or len(pair) != 2 or not _uuid(pair[0])
                or type(pair[1]) is not int for pair in self.required_styles
            )
        ):
            raise _invalid()


# The engine and voice of the managed provider (voicevox_manifest: _VERSION, _PIN); a test pins equality.
REVIEWED_POLICY = VoicevoxEnginePolicy(
    frozenset({"0.26.2"}), (("388f246b-8c41-4ac1-8e2d-5d79f3ff56d9", 3),),
)


class VoicevoxDiscoveryStatus(str, Enum):
    """Discovery observations, none of which grants Worker admission."""

    DISABLED = "disabled"
    ABSENT = "absent"
    INCOMPATIBLE = "incompatible"
    COMPATIBLE = "compatible_observed"


@dataclass(frozen=True, slots=True, repr=False)
class VoicevoxDiscoveryConfig:
    """Single opt-in local HTTP authority, never an arbitrary remote URL."""

    enabled: bool = False
    endpoint: str = _DEFAULT_ENDPOINT
    timeout_seconds: float = 2.0
    # Evaluated when a config is built, so a deployment-wide decision is one module value.
    policy: VoicevoxEnginePolicy = field(default_factory=lambda: REVIEWED_POLICY)

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise _invalid()
        if not self.enabled:
            # Disabled means *no candidate inspection*, including malformed
            # private parameters, and no network access.
            return
        if type(self.endpoint) is not str:
            raise _invalid()
        if type(self.policy) is not VoicevoxEnginePolicy:
            raise _invalid()
        try:
            parsed = urlsplit(self.endpoint)
            port = parsed.port
        except ValueError:
            raise _invalid() from None
        if (
            parsed.scheme != "http"
            or parsed.hostname != "127.0.0.1"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path
            or parsed.query
            or parsed.fragment
            or port is None
            or not 1024 <= port <= 65535
            or self.endpoint != f"http://127.0.0.1:{port}"
            or type(self.timeout_seconds) not in (int, float)
            # Compare before converting to float: huge integer inputs must
            # fail with the same redacted config error, not OverflowError.
            or not 0 < self.timeout_seconds <= 5.0
            or not math.isfinite(self.timeout_seconds)
        ):
            raise _invalid()


@dataclass(frozen=True, slots=True)
class VoicevoxObservedStyle:
    """Observed, non-authorized speaker UUID and global numeric style ID."""

    speaker_uuid: str
    style_id: int


@dataclass(frozen=True, slots=True)
class VoicevoxObservedCatalog:
    """Deterministic observation; digest is NOT native artifact attestation."""

    version: str
    styles: tuple[VoicevoxObservedStyle, ...]
    observed_digest: str


@dataclass(frozen=True, slots=True)
class VoicevoxDiscoveryResult:
    status: VoicevoxDiscoveryStatus
    reason: str
    snapshot: VoicevoxObservedCatalog | None = None

    @property
    def ready(self) -> bool:
        """R1 never grants audio readiness from discovery alone."""
        return False

    @property
    def can_apply(self) -> bool:
        return False


class _EndpointAbsent(Exception):
    pass


class _UnreviewedVersion(Exception):
    pass


class _ReviewedVoiceMissing(Exception):
    pass


def _catalog(
    version: object, speakers: object, endpoint: str
) -> VoicevoxObservedCatalog:
    if type(version) is not str or _VERSION.fullmatch(version) is None:
        raise ValueError("invalid version")
    if type(speakers) is not list or not 1 <= len(speakers) <= _MAX_STYLES:
        raise ValueError("invalid speakers")
    ids: set[int] = set()
    uuids: set[str] = set()
    styles: list[VoicevoxObservedStyle] = []
    for speaker in speakers:
        if type(speaker) is not dict:
            raise ValueError("invalid speaker entry")
        speaker_uuid = speaker.get("speaker_uuid")
        choices = speaker.get("styles")
        if (
            not _uuid(speaker_uuid)
            or speaker_uuid in uuids
            or type(choices) is not list
            or not 1 <= len(choices) <= 256
        ):
            raise ValueError("invalid speaker identity")
        uuids.add(speaker_uuid)
        for choice in choices:
            if type(choice) is not dict:
                raise ValueError("invalid style entry")
            style_id = choice.get("id")
            if (
                type(style_id) is not int
                or not 0 <= style_id < 2**31
                or style_id in ids
                or choice.get("type", "talk") not in ("talk", "streaming_talk")
            ):
                # Both upstream talk and streaming_talk support synthesis;
                # omit-type defaults to talk. Reject singers and unknown styles.
                raise ValueError("incompatible style")
            ids.add(style_id)
            styles.append(
                VoicevoxObservedStyle(speaker_uuid=speaker_uuid, style_id=style_id)
            )
            if len(styles) > _MAX_STYLES:
                raise ValueError("too many styles")

    canonical_styles = tuple(sorted(styles, key=lambda x: (x.speaker_uuid, x.style_id)))
    payload = {
        "schema": "voicevox-external-observation-v1",
        "endpoint": endpoint,
        "version": version,
        "styles": [[s.speaker_uuid, s.style_id] for s in canonical_styles],
    }
    # This fingerprint detects *observed* changes; it does not vouch for
    # executable bytes, loaded models, process identity, or voice rights.
    digest = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    return VoicevoxObservedCatalog(
        version=version,
        styles=canonical_styles,
        observed_digest="sha256:" + digest,
    )


class VoicevoxDiscoveryProbe:
    """One read-only HTTP probe on the opt-in loopback candidate.

    R1 intentionally has NO scheduler, background poller, ManagedRuntime,
    Provider Registry or Client/Control integration. A later coordinator
    may repeat probe_once but must separately qualify immutable serving
    identity, user trust, rights, and Worker epoch before admission.
    """

    def __init__(self, config: VoicevoxDiscoveryConfig) -> None:
        if type(config) is not VoicevoxDiscoveryConfig:
            raise _invalid()
        self._config = config
        self._port = urlsplit(config.endpoint).port if config.enabled else None
        self._probe_lock = asyncio.Lock()

    async def _get_json(self, target: str, *, max_bytes: int) -> object:
        try:
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", self._port, limit=8192
            )
        except OSError:
            raise _EndpointAbsent() from None
        try:
            request = (
                f"GET {target} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{self._port}\r\n"
                "Connection: close\r\n"
                "Accept: application/json\r\n"
                "Content-Length: 0\r\n\r\n"
            ).encode("ascii")
            writer.write(request)
            await writer.drain()
            raw = await _read_response(
                reader, media_type="application/json", max_bytes=max_bytes
            )
            return _decoded_json(raw)
        finally:
            # Never signal, terminate or configure the user-managed engine.
            # Only the discovery connection opened by TSUMGI is closed.
            writer.close()

    async def probe_once(self) -> VoicevoxDiscoveryResult:
        if not self._config.enabled:
            return VoicevoxDiscoveryResult(VoicevoxDiscoveryStatus.DISABLED, "disabled")
        try:
            async with asyncio.timeout(self._config.timeout_seconds):
                # A concurrent caller must not overlap two endpoint scans.
                # Waiting for the lock consumes the caller's probe budget.
                async with self._probe_lock:
                    version = await self._get_json("/version", max_bytes=_VERSION_LIMIT)
                    if type(version) is not str or _VERSION.fullmatch(version) is None:
                        raise ValueError("invalid version")
                    if version not in self._config.policy.versions:
                        # A foreign or other-version server is refused before its catalog is read.
                        raise _UnreviewedVersion()
                    speakers = await self._get_json(
                        "/speakers", max_bytes=_SPEAKERS_LIMIT
                    )
                    snapshot = _catalog(version, speakers, self._config.endpoint)
                    present = {(s.speaker_uuid, s.style_id) for s in snapshot.styles}
                    if not set(self._config.policy.required_styles) <= present:
                        raise _ReviewedVoiceMissing()
        except asyncio.CancelledError:
            raise
        except _EndpointAbsent:
            return VoicevoxDiscoveryResult(
                VoicevoxDiscoveryStatus.ABSENT, "endpoint_unreachable"
            )
        except _UnreviewedVersion:
            return VoicevoxDiscoveryResult(
                VoicevoxDiscoveryStatus.INCOMPATIBLE, "unreviewed_version"
            )
        except _ReviewedVoiceMissing:
            return VoicevoxDiscoveryResult(
                VoicevoxDiscoveryStatus.INCOMPATIBLE, "reviewed_voice_missing"
            )
        except TimeoutError:
            return VoicevoxDiscoveryResult(
                VoicevoxDiscoveryStatus.INCOMPATIBLE, "probe_timeout"
            )
        except Exception:  # noqa: BLE001 - raw native HTTP and paths are private
            return VoicevoxDiscoveryResult(
                VoicevoxDiscoveryStatus.INCOMPATIBLE, "incompatible_response"
            )
        return VoicevoxDiscoveryResult(
            VoicevoxDiscoveryStatus.COMPATIBLE, "observed_compatible", snapshot
        )
