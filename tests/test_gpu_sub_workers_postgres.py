"""Sub workers on real PostgreSQL: the migration, the share rules and the stored declaration."""
import pytest

from tsumgi.control import ConflictError, WorkerRegistration, WorkerState, utc_now
from tsumgi.control.postgres import PostgresControlRepository
from test_audio_artifact_authority_postgres import isolated_database  # noqa: F401
from test_gpu_sub_workers import CAPACITY, GPU, OTHER_GPU, spec


@pytest.fixture
def repo(isolated_database):  # noqa: F811
    return PostgresControlRepository(isolated_database, lease_seconds=30)


def register(repo, *args, **kwargs):
    return repo.register_worker(WorkerRegistration(spec=spec(*args, **kwargs)), now=utc_now())


def test_the_declaration_is_stored_and_read_back(repo):
    register(repo, "altair", budget=5120)
    stored = register(repo, "stt", budget=4608, parent="altair", capability="audio.transcribe")
    assert (stored.spec.gpu_parent_id, stored.spec.gpu_budget_mb) == ("altair", 4608)
    assert repo.get_worker("altair").spec.gpu_budget_mb == 5120 and repo.get_worker("altair").spec.gpu_parent_id is None
    plain = register(repo, "plain", gpu=OTHER_GPU)
    assert (plain.spec.gpu_parent_id, plain.spec.gpu_budget_mb) == (None, None)


def test_exclusive_ownership_is_unchanged_without_a_declaration(repo):
    register(repo, "a")
    with pytest.raises(ConflictError, match="GPU identity overlaps with worker a"):
        register(repo, "b")
    with pytest.raises(ConflictError, match="overlaps"):
        register(repo, "c", budget=1024)


def test_budgets_may_not_exceed_the_gpu_and_the_rest_fits_exactly(repo):
    register(repo, "altair", budget=5120)
    register(repo, "stt", budget=4608, parent="altair")
    with pytest.raises(ConflictError, match="budget exceeded"):
        register(repo, "llm", budget=CAPACITY - 5120 - 4608 + 1, parent="altair")
    register(repo, "llm", budget=CAPACITY - 5120 - 4608, parent="altair")


def test_a_sub_worker_needs_its_parent_and_a_restarting_parent_is_checked(repo):
    with pytest.raises(ConflictError, match="parent"):
        register(repo, "stt", budget=1024, parent="altair")
    register(repo, "altair", budget=5120)
    register(repo, "stt", budget=4608, parent="altair")
    with pytest.raises(ConflictError, match="budget exceeded"):
        register(repo, "altair", budget=5120 + 2000)
    register(repo, "altair", budget=5120 + 1536)


def test_an_offline_sub_worker_releases_its_budget(repo):
    register(repo, "altair", budget=5120)
    register(repo, "stt", budget=6144, parent="altair")
    with pytest.raises(ConflictError, match="budget exceeded"):
        register(repo, "llm", budget=1024, parent="altair")
    epoch = None
    repo.set_worker_state("stt", WorkerState.OFFLINE, runtime_instance_epoch=epoch, now=utc_now())
    register(repo, "llm", budget=1024, parent="altair")


def test_the_database_refuses_an_inconsistent_declaration(isolated_database):  # noqa: F811
    psycopg = pytest.importorskip("psycopg")
    repo = PostgresControlRepository(isolated_database, lease_seconds=30)
    register(repo, "altair", budget=5120)
    with psycopg.connect(isolated_database, autocommit=True) as db:
        for column, value in (("gpu_budget_mb", 0), ("gpu_budget_mb", CAPACITY + 1)):
            with pytest.raises(psycopg.errors.CheckViolation):
                db.execute(f"UPDATE workers SET {column} = %s WHERE id = 'altair'", (value,))
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute("UPDATE workers SET gpu_parent_id = 'altair' WHERE id = 'altair'")
        with pytest.raises(psycopg.errors.CheckViolation):
            db.execute("UPDATE workers SET gpu_budget_mb = NULL, gpu_parent_id = 'x' WHERE id = 'altair'")
