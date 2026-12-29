"""X-TSUMGI-Client on every client-facing submission route (in-memory repository, no provider)."""
import asyncio
from dataclasses import replace
import json
from types import SimpleNamespace

import httpx
import pytest

import test_audio_speech_api as speech
import test_audio_transcriptions_api as stt
import test_chat_gateway_api as chat
import test_decision_gateway_api as decision
import test_embedding_gateway_api as embedding
from test_audio_speech_api import env as speech_env  # noqa: F401
from test_audio_transcriptions_api import env as stt_env  # noqa: F401
from tsumgi.control import ConflictError, InMemoryControlRepository, JobSubmission
from tsumgi.control.api import create_app
from tsumgi.control.client_name import client_name_from_request, is_client_name
from tsumgi.transport import job_record_to_dict, job_request_from_record

HEADER = "X-TSUMGI-Client"
NAME = "obsidian-automation"
# (headers sent, name stored): a missing, malformed or repeated name is never an error.
CASES = [
    ([(HEADER, NAME)], NAME),
    ([], None),
    ([(HEADER, "")], None),
    ([(HEADER, "Not A Name")], None),
    ([(HEADER, "x" * 65)], None),
    ([(HEADER, NAME), (HEADER, "other")], None),
]


def chat_body(_, *, stream=False):
    return {"model": "local-code-v1", "messages": [{"role": "user", "content": "hello"}], "stream": stream}


def embedding_body(profile):
    return {
        "model": "notes-embed-v1", "input": ["alpha", "beta"], "encoding_format": "float",
        "x_tsumgi_input_type": "query", "x_tsumgi_embedding_space_id": profile.embedding_space_id,
    }


CHAT_RESULT = {
    "id": "x", "object": "chat.completion", "created": 1, "model": "backend",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}
JSON_ROUTES = {
    "chat": (chat, "/v1/chat/completions", chat_body, lambda: CHAT_RESULT),
    "embedding": (embedding, "/v1/embeddings", embedding_body, embedding.provider_result),
    "decision": (decision, "/v1/decisions", decision.request, decision.provider_result),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("route", JSON_ROUTES)
@pytest.mark.parametrize("headers,stored", CASES)
async def test_json_gateways_store_the_name_and_never_refuse_a_request(route, headers, stored):
    module, path, body, result = JSON_ROUTES[route]
    repository = InMemoryControlRepository()
    profile, advertisement = module.serving_values()
    module.register_worker(repository, advertisement)
    transport = httpx.ASGITransport(app=module.app_with_gateway(repository, profile))
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        pending = asyncio.create_task(client.post(
            path, json=body(profile), headers=[("authorization", f"Bearer {module.CLIENT_TOKEN}"), *headers],
        ))
        await module.complete_next(repository, result())
        response = await pending
    assert response.status_code == 200, response.text
    [job] = repository.list_jobs()
    assert job.client_name == stored


@pytest.mark.asyncio
async def test_a_streamed_chat_stores_the_name():
    repository = InMemoryControlRepository()
    profile, advertisement = chat.serving_values()
    chat.register_worker(repository, advertisement)
    transport = httpx.ASGITransport(app=chat.app_with_gateway(repository, profile))
    async with httpx.AsyncClient(transport=transport, base_url="http://control") as client:
        pending = asyncio.create_task(client.post(
            "/v1/chat/completions", json=chat_body(profile, stream=True),
            headers={"authorization": f"Bearer {chat.CLIENT_TOKEN}", HEADER: "opencode"},
        ))
        await chat.stream_next(repository, [], fail=True)
        await pending
    [job] = repository.list_jobs()
    assert job.client_name == "opencode"


# The strict audio ingress already refuses any repeated header, so that case is left out here.
@pytest.mark.asyncio
@pytest.mark.parametrize("headers,stored", CASES[:-1])
async def test_speech_stores_the_name(speech_env, headers, stored):
    env = speech_env
    env.repo.after_submit = lambda record: speech.publish(env, record)
    response = await speech.post(speech.app(env), headers={**speech.AUTH, **dict(headers)})
    assert response.status_code == 200, response.text
    assert env.repo.list_jobs()[0].client_name == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,stored", CASES[:-1])
async def test_transcription_stores_the_name(stt_env, headers, stored):
    env = stt_env
    env.repo.after_submit = lambda record: stt.finish(env, record)
    response = await stt.post(stt.app(env), headers={
        **stt.AUTH, "Content-Type": "multipart/form-data; boundary=test", **dict(headers),
    })
    assert response.status_code == 200, response.text
    assert env.repo.list_jobs()[0].client_name == stored


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,stored", CASES)
async def test_generic_jobs_take_the_name_from_the_header_only(headers, stored):
    repository = InMemoryControlRepository()
    app = create_app(repository, client_token="client-secret", worker_token="worker-secret")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://control") as client:
        response = await client.post(
            "/v1/jobs", headers=[("authorization", "Bearer client-secret"), *headers],
            json={"protocol_version": "v1", "capability": "debug.echo", "payload": {}, "client_name": "from-body"},
        )
    assert response.status_code == 201, response.text
    assert repository.list_jobs()[0].client_name == stored
    # Neither the client response nor what a Worker receives carries the name.
    assert "client_name" not in response.json()


def test_the_name_reaches_no_worker():
    repository = InMemoryControlRepository()
    record = repository.submit_job(JobSubmission("debug.echo", client_name=NAME))
    assert record.client_name == NAME
    assert NAME not in json.dumps(job_record_to_dict(record))
    assert NAME not in repr(job_request_from_record(record))


def test_a_replay_under_another_name_is_the_same_job_and_keeps_the_first_name():
    repository = InMemoryControlRepository()
    submission = JobSubmission("debug.echo", idempotency_key="k", client_name=NAME)
    first = repository.submit_job(submission)
    for name in ("other", None):
        again = replace(submission, client_name=name)
        assert again == submission
        replay = repository.submit_job(again)
        assert (replay.job_id, replay.client_name) == (first.job_id, NAME)
    with pytest.raises(ConflictError):
        repository.submit_job(replace(submission, priority=1))


@pytest.mark.parametrize("value,valid", [
    ("a", True), ("0", True), ("bench-qwen3.8_27b", True), ("x" * 64, True),
    ("x" * 65, False), ("", False), ("-a", False), (".a", False), ("A", False), ("a b", False),
    ("a\n", False), ("日本語", False), (None, False), (b"a", False),
])
def test_name_format(value, valid):
    assert is_client_name(value) is valid
    if value is not None and not valid:
        with pytest.raises(ValueError, match="client_name"):
            JobSubmission("debug.echo", client_name=value)


@pytest.mark.parametrize("request_", [
    SimpleNamespace(), SimpleNamespace(scope={"type": "http"}),
    SimpleNamespace(scope={"headers": [(b"x-tsumgi-client", b"\xff\xfe")]}),
])
def test_a_request_without_usable_headers_has_no_name(request_):
    assert client_name_from_request(request_) is None
