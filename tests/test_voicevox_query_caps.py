"""#308 D2: the declared input limit and the /audio_query caps are consistent.

The per-byte costs below were MEASURED on the real engine 0.26.2
(docs/validation/audio-tts-real-engines.md, follow-up of 2026-11-28); the
generator here only mirrors their shape, it is not engine output.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager

import pytest
from test_voicevox_provider import FakeMedia, FakeVoicevox, config, job

from tsumgi.execution import JobExecutionError
from tsumgi.runtime.providers import voicevox_manifest as manifest
from tsumgi.runtime.providers.voicevox import (
    DEFAULT_QUERY_BYTES, MAX_QUERY_ITEMS, MAX_QUERY_NODES, QUERY_BYTES_PER_TEXT_BYTE,
    QUERY_ITEMS_PER_TEXT_BYTE, QUERY_NODES_PER_TEXT_BYTE, VoicevoxExecutor,
    VoicevoxQueryTooLarge, _validate_query,
)
from tsumgi.runtime.providers.voicevox_http import (
    VoicevoxHttpConfig, VoicevoxHttpError, VoicevoxLoopbackHttpApi,
)

# Worst sustained cost per UTF-8 input byte over the measured text classes.
MEASURED_NODES_PER_BYTE = 30.5      # "〒 " pairs
MEASURED_BYTES_PER_BYTE = 316       # "〒 " pairs
MEASURED_ITEMS_PER_BYTE = 1.81      # "W " pairs: moras of one accent phrase

def mora() -> dict:
    # Shorter numbers than the engine's 17-digit doubles; the byte budget is topped up
    # separately with one padding string so that nodes and bytes are controlled apart.
    return {"text": "ブ", "consonant": "b", "consonant_length": 0.07,
            "vowel": "u", "vowel_length": 0.11, "pitch": 5.6}


def phrase(moras: int) -> dict:
    return {"moras": [mora() for _ in range(moras)], "accent": 1,
            "pause_mora": None, "is_interrogative": False}


def nodes(value) -> int:
    if isinstance(value, dict):
        return 1 + sum(nodes(k) + nodes(v) for k, v in value.items())
    if isinstance(value, list):
        return 1 + sum(nodes(v) for v in value)
    return 1


def real_shaped_query(*, node_budget: int, longest_list: int, padding_bytes: int = 0) -> dict:
    """One phrase with ``longest_list`` moras, then 100-mora phrases up to the node budget."""
    phrases = [phrase(longest_list)]
    query = {"accent_phrases": phrases, "speedScale": 1.0, "pitchScale": 0.0,
             "intonationScale": 1.0, "volumeScale": 1.0, "prePhonemeLength": 0.1,
             "postPhonemeLength": 0.1, "outputSamplingRate": 24000, "outputStereo": False,
             "kana": "x" * padding_bytes}
    while node_budget - nodes(query) >= 13 * 100 + 9:
        phrases.append(phrase(100))
    return query


def encoded(query: dict) -> int:
    return len(json.dumps(query, ensure_ascii=False, separators=(",", ":")).encode())


def declared_executor(api) -> VoicevoxExecutor:
    return VoicevoxExecutor(config=config(
        max_text_bytes=manifest._INPUT_BYTES, max_query_bytes=DEFAULT_QUERY_BYTES,
        max_output_bytes=4096, synthesis_timeout_seconds=5,
    ), api=api)


def test_declared_limit_is_round_and_provably_fits_every_cap():
    assert manifest._INPUT_BYTES == 1024
    limits = manifest.VoicevoxProviderConfig(
        enabled=True, engine_root="/private/engine", private_home="/private/home", port=12345,
        archive_sha256=manifest.ARCHIVE_SHA256, rights_review_sha256="sha256:" + "1" * 64,
        validation_evidence_sha256="sha256:" + "2" * 64,
    ).serving_declaration().contracts[0].limits
    assert limits["input_bytes"] == 1024
    n = limits["input_bytes"]
    # design costs round the measurements up; the caps leave margin over the design costs
    assert QUERY_NODES_PER_TEXT_BYTE >= MEASURED_NODES_PER_BYTE
    assert QUERY_BYTES_PER_TEXT_BYTE >= MEASURED_BYTES_PER_BYTE
    assert QUERY_ITEMS_PER_TEXT_BYTE >= MEASURED_ITEMS_PER_BYTE
    assert n * QUERY_NODES_PER_TEXT_BYTE <= MAX_QUERY_NODES
    assert n * QUERY_ITEMS_PER_TEXT_BYTE <= MAX_QUERY_ITEMS
    assert n * QUERY_BYTES_PER_TEXT_BYTE <= DEFAULT_QUERY_BYTES
    # the caps stay bounded
    assert MAX_QUERY_NODES <= 64 * 1024 and MAX_QUERY_ITEMS <= 4096
    assert DEFAULT_QUERY_BYTES <= 512 * 1024


@pytest.mark.asyncio
@pytest.mark.parametrize("cost", ["measured", "design"])
async def test_worst_case_answer_at_the_declared_maximum_is_accepted(cost):
    n = manifest._INPUT_BYTES
    if cost == "measured":
        query = real_shaped_query(node_budget=int(MEASURED_NODES_PER_BYTE * n),
                                  longest_list=int(MEASURED_ITEMS_PER_BYTE * n + 1),
                                  padding_bytes=0)
        # pad the encoded size up to the measured per-byte cost
        pad = int(MEASURED_BYTES_PER_BYTE * n) - encoded(query)
    else:
        query = real_shaped_query(node_budget=QUERY_NODES_PER_TEXT_BYTE * n,
                                  longest_list=QUERY_ITEMS_PER_TEXT_BYTE * n)
        pad = QUERY_BYTES_PER_TEXT_BYTE * n - encoded(query)
    assert pad > 0
    query["kana"] = "x" * pad  # one string; bytes grow, node count does not
    assert nodes(query) <= (QUERY_NODES_PER_TEXT_BYTE if cost == "design" else 31) * n
    api, media = FakeVoicevox(), FakeMedia()
    api.return_query = query
    result = await declared_executor(api).execute_audio(
        job(text="あ" * (n // 3)), media)  # a text at (about) the declared maximum
    assert len(result.artifacts) == 1
    assert any(isinstance(x, tuple) and x[0] == "synthesis" for x in api.invocations)


@pytest.mark.asyncio
async def test_the_text_at_exactly_the_declared_limit_is_accepted_and_one_more_is_not():
    n = manifest._INPUT_BYTES
    api, media = FakeVoicevox(), FakeMedia()
    ex = declared_executor(api)
    await ex.execute_audio(job(text="a" * n), media)
    with pytest.raises(JobExecutionError) as caught:
        await ex.execute_audio(job(text="a" * (n + 1)), media)
    assert caught.value.code == "text_exceeded"


def test_node_item_and_byte_caps_are_exact_boundaries_with_a_precise_error():
    base = {"accent_phrases": []}
    overhead = nodes({"accent_phrases": [], "x": []})  # dict + 2 keys + 2 values
    # nodes: exactly MAX passes, one more is query_exceeded
    # lists are capped too: split into sublists below the item cap
    chunk = MAX_QUERY_ITEMS
    parts = [list(range(chunk)) for _ in range((MAX_QUERY_NODES - overhead) // (chunk + 1))]
    rest = (MAX_QUERY_NODES - overhead) - sum(len(p) + 1 for p in parts)
    ok = {"accent_phrases": [], "x": parts + [list(range(rest - 1))]}
    assert nodes(ok) == MAX_QUERY_NODES
    assert _validate_query(ok, 10 * 1024 * 1024) is ok
    over = {"accent_phrases": [], "x": parts + [list(range(rest))]}
    assert nodes(over) == MAX_QUERY_NODES + 1
    with pytest.raises(JobExecutionError) as caught:
        _validate_query(over, 10 * 1024 * 1024)
    assert caught.value.code == "query_exceeded"
    # items: exactly MAX_QUERY_ITEMS passes, one more is query_exceeded
    assert _validate_query({**base, "x": [0] * MAX_QUERY_ITEMS}, 1 << 20)
    with pytest.raises(JobExecutionError) as caught:
        _validate_query({**base, "x": [0] * (MAX_QUERY_ITEMS + 1)}, 1 << 20)
    assert caught.value.code == "query_exceeded"
    # bytes: the encoded size is compared with the byte cap
    probe = {**base, "k": ""}
    size = encoded(probe)
    assert _validate_query({**base, "k": "x" * (1000 - size)}, 1000)
    with pytest.raises(JobExecutionError) as caught:
        _validate_query({**base, "k": "x" * (1001 - size)}, 1000)
    assert caught.value.code == "query_exceeded"


@pytest.mark.parametrize("bad", [
    [], {"accent_phrases": 1}, {"accent_phrases": [], "x": float("nan")},
    {"accent_phrases": [], "x": {1: 2}}, {"accent_phrases": [], "x": b"raw"},
    {"accent_phrases": [[[[[[[[[[[[0]]]]]]]]]]]]},
])
def test_malformed_answers_stay_invalid_query(bad):
    with pytest.raises(JobExecutionError) as caught:
        _validate_query(bad, 1 << 20)
    assert caught.value.code == "invalid_query"


@pytest.mark.asyncio
async def test_an_answer_over_the_cap_is_never_the_generic_engine_unavailable():
    api, media = FakeVoicevox(), FakeMedia()
    api.return_query = {"accent_phrases": [], "x": [0] * (MAX_QUERY_ITEMS + 1)}
    with pytest.raises(JobExecutionError) as caught:
        await declared_executor(api).execute_audio(job(), media)
    assert caught.value.code == "query_exceeded"
    assert not media.calls


class TooLargeEngine(FakeVoicevox):
    async def audio_query(self, *, text, speaker):
        raise VoicevoxQueryTooLarge("private engine url and raw text")


@pytest.mark.asyncio
async def test_transport_level_oversize_maps_to_query_exceeded_without_leaking():
    with pytest.raises(JobExecutionError) as caught:
        await declared_executor(TooLargeEngine()).execute_audio(job(), FakeMedia())
    assert caught.value.code == "query_exceeded"
    assert "private" not in str(caught.value) and "raw text" not in str(caught.value)


@asynccontextmanager
async def raw_server(response: bytes):
    async def handle(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(response)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("framing", ["content-length", "chunked", "until-close"])
async def test_http_audio_query_over_the_byte_cap_is_query_exceeded(framing):
    adapter = config(max_query_bytes=2048)
    body = b'{"accent_phrases":[],"k":"' + b"x" * 4096 + b'"}'
    head = b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
    if framing == "content-length":
        raw = head + b"Content-Length: %d\r\n\r\n" % len(body) + body
    elif framing == "chunked":
        raw = (head + b"Transfer-Encoding: chunked\r\n\r\n" + b"%x\r\n" % len(body)
               + body + b"\r\n0\r\n\r\n")
    else:
        raw = head + b"\r\n" + body
    async with raw_server(raw) as endpoint:
        api = VoicevoxLoopbackHttpApi(VoicevoxHttpConfig(endpoint=endpoint, adapter=adapter))
        with pytest.raises(VoicevoxQueryTooLarge):
            await api.audio_query(text="こんにちは", speaker=3)
        with pytest.raises(VoicevoxHttpError):  # still the transport's redacted error family
            await api.audio_query(text="こんにちは", speaker=3)
        await api.close()


@pytest.mark.asyncio
async def test_http_oversize_of_other_bodies_is_still_the_generic_transport_error():
    adapter = config(max_query_bytes=2048)
    body = b'"' + b"v" * 600 + b'"'
    raw = (b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
           b"Content-Length: %d\r\n\r\n" % len(body) + body)
    async with raw_server(raw) as endpoint:
        api = VoicevoxLoopbackHttpApi(VoicevoxHttpConfig(endpoint=endpoint, adapter=adapter))
        with pytest.raises(VoicevoxHttpError) as caught:
            await api.bounded_json(path="/version", max_bytes=256)
        assert not isinstance(caught.value, VoicevoxQueryTooLarge)
        await api.close()
