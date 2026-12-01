"""Sub workers: several Workers share one GPU when each declares a VRAM budget that fits."""
import pytest

from tsumgi import ResourceShape, WorkerSpec
from tsumgi.control import ConflictError, InMemoryControlRepository, WorkerRegistration, WorkerState, utc_now
from tsumgi.control.serde import worker_spec_from_dict, worker_spec_to_dict
from tsumgi.worker import daemon

GPU = "GPU-b70ecdc0-424b-bd6d-2b00-2f688a5eb667"
OTHER_GPU = "GPU-11111111-2222-3333-4444-555555555555"
CAPACITY = 11264


def spec(worker_id, *, budget=None, parent=None, gpu=GPU, capability="text.embed", capacity=CAPACITY):
    return WorkerSpec(
        worker_id=worker_id, worker_class="gpu-single",
        resources=ResourceShape(gpu_count=1, total_vram_mb=capacity, max_single_gpu_vram_mb=capacity),
        gpu_uuids=(gpu,), capabilities=frozenset({capability}),
        gpu_budget_mb=budget, gpu_parent_id=parent,
    )


def register(repo, *args, **kwargs):
    return repo.register_worker(WorkerRegistration(spec=spec(*args, **kwargs)), now=utc_now())


# --- the declaration -------------------------------------------------------------------------------

@pytest.mark.parametrize("kwargs", [
    {"gpu_budget_mb": 0}, {"gpu_budget_mb": -1}, {"gpu_budget_mb": CAPACITY + 1}, {"gpu_budget_mb": True},
    {"gpu_budget_mb": 1.5}, {"gpu_parent_id": "p"},                       # a sub worker needs a budget
    {"gpu_parent_id": "w", "gpu_budget_mb": 100},                          # not its own parent
    {"gpu_parent_id": " ", "gpu_budget_mb": 100},
])
def test_an_invalid_share_declaration_is_refused(kwargs):
    with pytest.raises(ValueError):
        WorkerSpec(worker_id="w", worker_class="gpu", capabilities=frozenset({"x"}),
                   resources=ResourceShape(gpu_count=1, total_vram_mb=CAPACITY, max_single_gpu_vram_mb=CAPACITY),
                   gpu_uuids=(GPU,), **kwargs)


def test_a_budget_needs_exactly_one_gpu():
    with pytest.raises(ValueError):
        WorkerSpec(worker_id="w", worker_class="cpu", gpu_budget_mb=100)


def test_a_plain_worker_wire_form_is_unchanged_and_a_share_round_trips():
    plain = worker_spec_to_dict(spec("plain"))
    assert "gpu_budget_mb" not in plain and "gpu_parent_id" not in plain
    shared = spec("sub", budget=4608, parent="parent")
    data = worker_spec_to_dict(shared)
    assert data["gpu_budget_mb"] == 4608 and data["gpu_parent_id"] == "parent"
    assert worker_spec_from_dict(data) == shared
    assert worker_spec_from_dict(plain) == spec("plain")


def test_the_worker_daemon_reads_the_share_from_its_config():
    section = {"id": "altair-audio-stt", "class": "gpu-single", "gpu_count": 1, "gpu_uuids": [GPU],
               "total_vram_mb": CAPACITY, "max_single_gpu_vram_mb": CAPACITY,
               "capabilities": ["audio.transcribe"], "gpu_parent_id": "altair", "gpu_budget_mb": 4608}
    built = daemon._build_spec(section)
    assert built.gpu_parent_id == "altair" and built.gpu_budget_mb == 4608
    plain = daemon._build_spec({k: v for k, v in section.items() if not k.startswith("gpu_p") and k != "gpu_budget_mb"})
    assert plain.gpu_parent_id is None and plain.gpu_budget_mb is None


# --- Control: the in-memory repository ---------------------------------------------------------------

def test_workers_without_a_declaration_still_own_their_gpu_exclusively():
    repo = InMemoryControlRepository()
    register(repo, "a")
    with pytest.raises(ConflictError, match="GPU identity overlaps with worker a"):
        register(repo, "b")
    with pytest.raises(ConflictError, match="overlaps"):
        register(repo, "c", budget=1024)      # a stranger with a budget still cannot join a plain Worker


def test_a_sub_worker_shares_the_gpu_of_its_parent_within_the_budget():
    repo = InMemoryControlRepository()
    register(repo, "altair", budget=5120)
    register(repo, "altair/stt", budget=4608, parent="altair", capability="audio.transcribe")
    assert {w.worker_id for w in repo.list_workers()} == {"altair", "altair/stt"}


def test_the_declared_budgets_may_not_exceed_the_gpu():
    repo = InMemoryControlRepository()
    register(repo, "altair", budget=5120)
    register(repo, "stt", budget=4608, parent="altair")
    with pytest.raises(ConflictError, match="GPU VRAM budget exceeded: 11264 MiB declared of 11264 MiB|budget exceeded"):
        register(repo, "llm", budget=CAPACITY - 5120 - 4608 + 1, parent="altair")
    register(repo, "llm", budget=CAPACITY - 5120 - 4608, parent="altair")     # exactly the rest is fine


def test_a_sub_worker_needs_its_parent_on_the_same_gpu():
    repo = InMemoryControlRepository()
    with pytest.raises(ConflictError, match="parent"):
        register(repo, "stt", budget=1024, parent="altair")                    # no parent yet
    register(repo, "altair", budget=5120)
    with pytest.raises(ConflictError, match="parent"):
        register(repo, "stt", budget=1024, parent="altair", gpu=OTHER_GPU)     # parent holds another GPU
    other = InMemoryControlRepository()    # a parent must declare a budget
    register(other, "plain-parent", gpu=OTHER_GPU)
    with pytest.raises(ConflictError):
        register(other, "stt", budget=1024, parent="plain-parent", gpu=OTHER_GPU)


def test_a_sub_worker_cannot_be_a_parent_and_siblings_must_share_the_parent():
    repo = InMemoryControlRepository()
    register(repo, "altair", budget=4000)
    register(repo, "stt", budget=2000, parent="altair")
    with pytest.raises(ConflictError, match="parent|overlaps"):
        register(repo, "grandchild", budget=1000, parent="stt")
    # a Worker declaring a budget but belonging to nobody cannot join the group
    with pytest.raises(ConflictError, match="overlaps"):
        register(repo, "stranger", budget=1000)


def test_a_parent_restarting_with_a_bigger_budget_is_checked_against_its_sub_workers():
    repo = InMemoryControlRepository()
    register(repo, "altair", budget=5120)
    register(repo, "stt", budget=4608, parent="altair")
    with pytest.raises(ConflictError, match="budget exceeded"):
        register(repo, "altair", budget=5120 + 2000)
    register(repo, "altair", budget=5120 + 1536)                               # still fits (11264)


def test_an_offline_sub_worker_releases_its_budget():
    repo = InMemoryControlRepository()
    register(repo, "altair", budget=5120)
    stt = register(repo, "stt", budget=6144, parent="altair")
    with pytest.raises(ConflictError, match="budget exceeded"):
        register(repo, "llm", budget=1024, parent="altair")
    repo.set_worker_state("stt", WorkerState.OFFLINE, now=utc_now())
    register(repo, "llm", budget=1024, parent="altair")
    assert stt.worker_id == "stt"


def test_a_shared_gpu_does_not_widen_what_the_other_gpus_allow():
    repo = InMemoryControlRepository()
    register(repo, "altair", budget=5120)
    register(repo, "other", gpu=OTHER_GPU)       # another GPU is independent
    register(repo, "stt", budget=4608, parent="altair")
