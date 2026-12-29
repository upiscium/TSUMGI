"""The operator console's overview document: facts nobody reported have no key."""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest

from tsumgi import AcceleratorDevice, JobResult, ResourceShape, WorkerSpec
from tsumgi.control.models import JobStatus, JobSubmission, WorkerRegistration, WorkerState, utc_now
from tsumgi.control.overview import (
    ConsoleNames, ConsoleProfile, build_overview, catalog_profiles, names_from_config,
)
from tsumgi.control.repository import InMemoryControlRepository
from tsumgi.serving import DeploymentIdentity, RuntimeInstance, ServingContract, ServingJobBinding, WorkerServingAdvertisement
from tsumgi.transport import TELEMETRY_METADATA_KEY

NOW = utc_now()
SHA = "sha256:" + "a" * 64


def deployment(name: str) -> str:
    return DeploymentIdentity("llama-cpp", SHA, SHA, SHA, "sha256:" + (name.encode().hex() * 64)[:64], "q").revision


def advertise(name, *capabilities):
    revision = deployment(name)
    return WorkerServingAdvertisement(
        revision, RuntimeInstance(revision, str(uuid4())),
        tuple(ServingContract(revision, capability, f"{capability}-v1", SHA) for capability in capabilities),
    )


def telemetry(*gpus, age=5, **host):
    snapshot = {"collected_at": (NOW - timedelta(seconds=age)).isoformat(), "gpus": [
        {"uuid": u, "memory_used_mb": used, "utilization_percent": busy, "temperature_c": temp} for u, used, busy, temp in gpus
    ]}
    return {TELEMETRY_METADATA_KEY: {**snapshot, "host": host}} if host else {TELEMETRY_METADATA_KEY: snapshot}


def worker(repo, name, serving, *, gpus=(), metadata=None, budget=None, parent=None):
    total = 11264 * len(gpus)
    repo.register_worker(WorkerRegistration(
        spec=WorkerSpec(
            worker_id=name, worker_class="gpu" if gpus else "cpu",
            resources=ResourceShape(gpu_count=len(gpus), total_vram_mb=total, max_single_gpu_vram_mb=11264 if gpus else 0),
            gpu_uuids=tuple(gpus),
            accelerators=tuple(AcceleratorDevice(g, 11264, "6.1", "NVIDIA GeForce GTX 1080 Ti") for g in gpus),
            capabilities=frozenset(c.capability for c in serving.contracts), gpu_budget_mb=budget, gpu_parent_id=parent,
        ),
        metadata=metadata or {}, serving=serving,
    ), now=NOW)


PROFILES = [
    ConsoleProfile("big", "llm.chat", deployment("big"), {"input_tokens": 100, "output_tokens": 20}),
    ConsoleProfile("small", "llm.chat", deployment("small")),
    ConsoleProfile("embed-v1", "text.embed", deployment("dual")),
    ConsoleProfile("decide-v1", "decision.system_one", deployment("dual")),
    ConsoleProfile("voice-a", "audio.synthesize", deployment("voice-a")),
    ConsoleProfile("voice-b", "audio.synthesize", deployment("voice-b")),
    ConsoleProfile("hear", "audio.transcribe", deployment("hear")),
]
NAMES = ConsoleNames(
    labels={"big": "文章を作る"},
    machines={"Rack": ("w-big", "w-dual", "w-hear", "w-voice"), "Spare": ("w-small",), "Unused": ("nobody",)},
)


@pytest.fixture
def repo():
    repository = InMemoryControlRepository()
    worker(repository, "w-big", advertise("big", "llm.chat"), gpus=("g1",), metadata=telemetry(("g1", 9000, 55, 91), disk_free_mb=4096, memory_total_mb=1000, memory_available_mb=900))
    worker(repository, "w-dual", advertise("dual", "text.embed", "decision.system_one"), gpus=("g2",), budget=5000, metadata=telemetry(("g2", 7000, 0, 40)))
    worker(repository, "w-hear", advertise("hear", "audio.transcribe"), gpus=("g2",), budget=4000, parent="w-dual")  # sends no telemetry
    worker(repository, "w-voice", advertise("voice-a", "audio.synthesize"))
    worker(repository, "w-small", advertise("small", "llm.chat"), gpus=("g3",), metadata=telemetry(("g3", 9999, 0, 88)))
    return repository


def submit(repo, name, capability, client=None, *, ago=timedelta(0), status=JobStatus.SUCCEEDED, error=None, alias=None):
    binding = ServingJobBinding(SHA, deployment(name), SHA, capability, f"{capability}-v1")
    record = repo.submit_job(JobSubmission(capability, client_name=client))
    changes = {
        "serving": binding, "deadline_at": NOW + timedelta(days=1), "created_at": NOW - ago, "status": status, "error": error,
    }
    if alias is not None:
        changes["result"] = JobResult(metadata={"model_alias": alias})
    if status is JobStatus.RUNNING:
        changes |= {
            "started_at": NOW - ago, "claimed_deployment_revision": binding.deployment_revision,
            "claimed_serving_contract_revision": SHA, "claimed_runtime_instance_epoch": "e",
        }
    repo._jobs[record.job_id] = replace(record, **changes)


def overview(repo, names=NAMES, profiles=PROFILES):
    known = {p.deployment_revision for p in profiles}
    return build_overview(
        repo.list_workers(), repo.job_usage(known_deployments=known, now=NOW), repo.active_jobs(), profiles, names, NOW,
    )


def by_id(document):
    return {f["id"]: f for f in document["functions"]}


def test_functions_group_by_what_a_caller_chooses(repo):
    found = by_id(overview(repo))
    assert set(found) == {"llm.chat:big", "llm.chat:small", "text.embed", "decision.system_one", "audio.synthesize", "audio.transcribe"}
    # One deployment that serves two operations keeps both names (they used to overwrite each other).
    assert found["text.embed"]["models"] == ["embed-v1"] and found["decision.system_one"]["models"] == ["decide-v1"]
    assert found["audio.synthesize"]["models"] == ["voice-a", "voice-b"]
    assert found["llm.chat:big"]["label"] == "文章を作る" and found["llm.chat:small"]["label"] == "small"
    assert found["llm.chat:big"]["limits"] == {"input_tokens": 100, "output_tokens": 20}


def test_missing_facts_have_no_key_anywhere(repo):
    document = overview(repo)
    assert "last_used" not in by_id(document)["llm.chat:big"] and "names_from" not in document
    text = json.dumps(document, ensure_ascii=False)
    assert "null" not in text and "不明" not in text and "—" not in text


def test_machines_group_workers_and_shared_gpus(repo):
    document = overview(repo)
    rack = next(m for m in document["machines"] if m["name"] == "Rack")
    assert [g["functions"] for g in rack["gpus"]] == [["文章を作る"], ["検索用に数値化する", "選択肢から選ぶ", "音声を文字にする"]]
    assert rack["gpus"][1] == {
        "functions": rack["gpus"][1]["functions"], "name": "GTX 1080 Ti", "used_mb": 7000, "total_mb": 11264, "busy": False,
    }
    assert rack["gpus"][0]["busy"] is True and rack["cpu_functions"] == ["文字を読み上げる"]
    assert [m["name"] for m in document["machines"]] == ["Rack", "Spare"]


def test_without_names_a_sub_worker_sits_with_its_gpu_owner(repo):
    machines = {m["name"]: m for m in overview(repo, ConsoleNames())["machines"]}
    assert "w-hear" not in machines and "音声を文字にする" in machines["w-dual"]["gpus"][0]["functions"]


def test_only_trouble_becomes_an_alert(repo):
    kinds = {(a["kind"], a["machine"]) for a in overview(repo)["alerts"]}
    assert kinds == {("hot_gpu", "Rack"), ("low_disk", "Rack"), ("hot_gpu", "Spare")}


@pytest.mark.parametrize("reason, state", [("operator", "off"), ("heartbeat_timeout", "stopped")])
def test_a_stopped_worker_shows_since_when_and_no_old_readings(repo, reason, state):
    small = repo.get_worker("w-small")
    repo._workers["w-small"] = replace(
        small, state=WorkerState.OFFLINE, last_seen_at=NOW - timedelta(days=6),
        metadata={**small.metadata, "_tsumgi_control_offline_reason": reason},
    )
    document = overview(repo)
    function = by_id(document)["llm.chat:small"]
    spare = next(m for m in document["machines"] if m["name"] == "Spare")
    assert function["state"] == state and function["since"] == spare["since"] and spare["state"] == state
    assert spare["gpus"] == [{"functions": [], "name": "GTX 1080 Ti"}]
    assert not any(a.get("machine") == "Spare" for a in document["alerts"])
    assert document["machines"][-1] is spare


def test_one_of_two_workers_down_keeps_the_function_usable(repo):
    worker(repo, "w-big-2", advertise("big", "llm.chat"), gpus=("g9",))
    repo._workers["w-big-2"] = replace(repo.get_worker("w-big-2"), state=WorkerState.OFFLINE)
    function = by_id(overview(repo))["llm.chat:big"]
    assert function["state"] == "ready" and function["workers"] == ["w-big"] and function["runs_on"] == ["Rack"]


def test_a_model_no_worker_serves_is_off_without_a_time(repo):
    function = by_id(overview(repo, profiles=[*PROFILES, ConsoleProfile("gone", "llm.chat", deployment("gone"))]))["llm.chat:gone"]
    assert function["state"] == "off" and "since" not in function and "runs_on" not in function


def test_old_telemetry_is_not_shown_as_live():
    repository = InMemoryControlRepository()
    worker(repository, "w-big", advertise("big", "llm.chat"), gpus=("g1",), metadata=telemetry(("g1", 9000, 1, 91), age=600))
    document = overview(repository)
    assert document["machines"][0]["gpus"] == [{"functions": ["文章を作る"], "name": "GTX 1080 Ti"}] and document["alerts"] == []


@pytest.mark.parametrize("raw", [5, {"gpus": "x", "host": []}, {"collected_at": 3}, {"gpus": [None, {"uuid": []}, {"uuid": "g1", "memory_used_mb": float("nan")}]}])
def test_malformed_telemetry_never_breaks_the_page(raw):
    if isinstance(raw, dict):
        raw = {"collected_at": NOW.isoformat(), **raw}
    repository = InMemoryControlRepository()
    worker(repository, "w-big", advertise("big", "llm.chat"), gpus=("g1",), metadata={TELEMETRY_METADATA_KEY: raw})
    assert "used_mb" not in overview(repository)["machines"][0]["gpus"][0]


def test_usage_counts_per_client_with_measurements_apart(repo):
    day = timedelta(days=1)
    for ago in (day, 2 * day, 20 * day):
        submit(repo, "big", "llm.chat", "notes", ago=ago)
    submit(repo, "big", "llm.chat", "notes", ago=3 * day, status=JobStatus.FAILED, error={"type": "deadline_expired"})
    submit(repo, "big", "llm.chat", "bench-1", ago=timedelta(minutes=5))
    submit(repo, "big", "llm.chat", "bench-2", ago=timedelta(minutes=5))
    submit(repo, "dual", "text.embed", ago=2 * day)
    submit(repo, "small", "llm.chat", "old", ago=40 * day)
    document = overview(repo)
    week, month = document["usage"]["d7"], document["usage"]["d30"]
    assert [(u.get("client"), u.get("kind"), sum(b["count"] for b in u["by"])) for u in week] == [
        ("notes", None, 3), (None, None, 1), (None, "bench", 2),
    ]
    assert week[0]["by"] == [{"count": 3, "function": "llm.chat:big", "label": "文章を作る", "failed": 1}]
    assert week[0]["last_error"] == "時間切れ" and sum(b["count"] for b in month[0]["by"]) == 4
    big, small = by_id(document)["llm.chat:big"], by_id(document)["llm.chat:small"]
    assert big["uses_7d"] == 3 and big["last_used"]["client"] == "notes"  # not the newer measurement
    assert small["uses_7d"] == 0 and small["last_used"]["client"] == "old"  # last use has no window
    assert document["names_from"].startswith((NOW - 40 * day).date().isoformat())


def test_jobs_of_an_older_deployment_are_found_by_model_name(repo):
    submit(repo, "big-before", "llm.chat", alias="big")
    submit(repo, "removed", "llm.chat", alias="removed-model")
    document = overview(repo)
    assert by_id(document)["llm.chat:big"]["uses_7d"] == 1
    assert sorted(document["usage"]["d7"][0]["by"], key=lambda b: "label" in b) == [
        {"count": 1}, {"count": 1, "function": "llm.chat:big", "label": "文章を作る"},
    ]


def test_running_and_waiting_jobs(repo):
    submit(repo, "big", "llm.chat", "tasks", ago=timedelta(seconds=34), status=JobStatus.RUNNING)
    submit(repo, "big", "llm.chat", status=JobStatus.QUEUED)
    submit(repo, "big", "llm.chat", status=JobStatus.QUEUED)
    function = by_id(overview(repo))["llm.chat:big"]
    assert function["state"] == "busy" and function["waiting"] == 2 and function["running"]["client"] == "tasks"


def test_recent_failures_raise_an_alert_without_quoting_worker_text(repo):
    submit(repo, "big", "llm.chat", status=JobStatus.FAILED, error={"type": "RuntimeError", "message": "secret prompt"})
    submit(repo, "small", "llm.chat", status=JobStatus.FAILED, error={"message": "worker lease expired"})
    submit(repo, "dual", "text.embed", status=JobStatus.FAILED, error={"type": "deadline_expired"}, ago=timedelta(hours=2))
    document = overview(repo)
    alerts = {a["label"]: a for a in document["alerts"] if a["kind"] == "failures"}
    assert set(alerts) == {"文章を作る", "small"}
    assert "error" not in alerts["文章を作る"] and alerts["small"]["error"] == "処理中に機械の応答が途切れた"
    assert "secret" not in json.dumps(document)


def test_an_empty_control_has_an_empty_overview():
    document = overview(InMemoryControlRepository(), profiles=[])
    assert document["functions"] == document["machines"] == document["alerts"] == [] and document["usage"] == {"d7": [], "d30": []}


@pytest.mark.parametrize("section", [
    {"labels": []}, {"labels": {"a": ""}}, {"labels": {"a": 1}}, {"machines": []}, {"machines": {"m": "w"}},
    {"machines": {"m": []}}, {"machines": {"m": [1]}}, {"machines": {"m": ["w"], "n": ["w"]}},
])
def test_malformed_names_are_refused(section):
    with pytest.raises(ValueError, match="admin_ui"):
        names_from_config(section)


def test_names_are_optional_and_unknown_catalogs_have_no_profiles():
    assert names_from_config({"enabled": True}) == ConsoleNames()
    assert catalog_profiles(object()) == []
