"""#309 D7: discovery refuses a server that is not the reviewed engine and voice."""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest

from tsumgi.runtime.providers import voicevox_discovery as discovery
from tsumgi.runtime.providers import voicevox_manifest as manifest
from tsumgi.runtime.providers.voicevox_discovery import (
    VoicevoxDiscoveryConfig, VoicevoxDiscoveryProbe, VoicevoxDiscoveryStatus, VoicevoxEnginePolicy,
)

PINNED_UUID = "388f246b-8c41-4ac1-8e2d-5d79f3ff56d9"


def speakers(uuid=PINNED_UUID, style=3, kind="streaming_talk"):
    return [{"name": "x", "speaker_uuid": uuid, "styles": [{"name": "y", "id": style, "type": kind}]}]


@asynccontextmanager
async def engine(version, catalog, requests):
    async def handle(reader, writer):
        line = (await reader.readline()).decode().split(" ")[1]
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        requests.append(line)
        body = json.dumps(version if line == "/version" else catalog).encode()
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "
                     + str(len(body)).encode() + b"\r\nConnection: close\r\n\r\n" + body)
        await writer.drain()
        writer.close()
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


async def probe(version, catalog):
    requests = []
    async with engine(version, catalog, requests) as port:
        result = await VoicevoxDiscoveryProbe(
            VoicevoxDiscoveryConfig(enabled=True, endpoint=f"http://127.0.0.1:{port}")).probe_once()
    return result, requests


def test_the_reviewed_policy_equals_the_managed_provider_pins():
    assert discovery.REVIEWED_POLICY.versions == frozenset({manifest._VERSION})
    assert discovery.REVIEWED_POLICY.required_styles == ((manifest._PIN.speaker_uuid, manifest._PIN.style_id),)


@pytest.mark.asyncio
async def test_the_reviewed_engine_and_voice_are_compatible_observed():
    result, _ = await probe("0.26.2", speakers())
    assert result.status is VoicevoxDiscoveryStatus.COMPATIBLE
    assert result.snapshot.version == "0.26.2" and not result.ready and not result.can_apply


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["0.14.4", "0.26.1", "0.26.2-dev", "1.0.0"])
async def test_a_foreign_or_other_version_is_refused_before_its_catalog_is_read(version):
    result, requests = await probe(version, speakers())
    assert result.status is VoicevoxDiscoveryStatus.INCOMPATIBLE and result.reason == "unreviewed_version"
    assert requests == ["/version"]


@pytest.mark.asyncio
@pytest.mark.parametrize("catalog", [
    speakers(uuid="7ffcb7ce-00ec-4bdc-82cd-45a8889e43ff"),  # another speaker
    speakers(style=8),                                       # the reviewed speaker, another style
])
async def test_the_right_version_without_the_reviewed_voice_is_refused(catalog):
    result, _ = await probe("0.26.2", catalog)
    assert result.status is VoicevoxDiscoveryStatus.INCOMPATIBLE and result.reason == "reviewed_voice_missing"


@pytest.mark.asyncio
async def test_extra_voices_next_to_the_reviewed_one_are_fine():
    result, _ = await probe("0.26.2", speakers() + speakers(uuid="7ffcb7ce-00ec-4bdc-82cd-45a8889e43ff", style=8))
    assert result.status is VoicevoxDiscoveryStatus.COMPATIBLE


def test_the_policy_is_validated():
    for versions, styles in ((frozenset(), ()), ({"0.26.2"}, ()), (frozenset({"bad version"}), ()),
                             (frozenset({"0.26.2"}), [("x", 3)]), (frozenset({"0.26.2"}), (("not-a-uuid", 3),)),
                             (frozenset({"0.26.2"}), ((PINNED_UUID, True),))):
        with pytest.raises(ValueError, match="^VOICEVOX discovery config is invalid$"):
            VoicevoxEnginePolicy(versions, styles)
    with pytest.raises(ValueError, match="^VOICEVOX discovery config is invalid$"):
        VoicevoxDiscoveryConfig(enabled=True, policy="0.26.2")
