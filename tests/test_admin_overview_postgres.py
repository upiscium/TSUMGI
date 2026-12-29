"""The console's Job counts on real PostgreSQL agree with the in-memory reference backend."""
from dataclasses import asdict
from datetime import timedelta

import pytest

from tsumgi.control import InMemoryControlRepository, JobSubmission
from tsumgi.control.models import utc_now
from tsumgi.control.postgres import PostgresControlRepository
from test_audio_artifact_authority_postgres import isolated_database  # noqa: F401

AGES = (timedelta(minutes=1), timedelta(days=3), timedelta(days=20), timedelta(days=90))


@pytest.fixture
def repo(isolated_database):  # noqa: F811
    repository = PostgresControlRepository(isolated_database, lease_seconds=30)
    yield repository
    repository.close()


def rows(items):
    return sorted((asdict(item) for item in items), key=repr)


def test_counts_match_the_reference_backend(repo):
    now, memory = utc_now(), InMemoryControlRepository()
    for backend in (repo, memory):
        for age in AGES:
            for client in ("tasks", None):
                backend.submit_job(JobSubmission("debug.echo", client_name=client), now=now - age)
        backend.submit_job(JobSubmission("debug.other"), now=now)
    assert rows(repo.job_usage(now=now)) == rows(memory.job_usage(now=now))
    assert rows(repo.active_jobs()) == rows(memory.active_jobs())
    [tasks] = [r for r in repo.job_usage(now=now) if r.client_name == "tasks"]
    assert (tasks.count_1h, tasks.count_7d, tasks.count_30d) == (1, 2, 3)
    assert tasks.last_at == now - AGES[0] and tasks.first_at == now - AGES[-1]


def test_model_and_error_come_from_the_result_of_unknown_deployments(repo, isolated_database):  # noqa: F811
    psycopg = pytest.importorskip("psycopg")
    old = repo.submit_job(JobSubmission("debug.echo"))
    failed = repo.submit_job(JobSubmission("debug.echo"))
    with psycopg.connect(isolated_database, autocommit=True) as db:
        db.execute(
            "UPDATE jobs SET status = 'succeeded', result = '{\"metadata\": {\"model_alias\": \"m\"}}' WHERE id::text = %s",
            (old.job_id,),
        )
        db.execute(
            "UPDATE jobs SET status = 'failed', error = '{\"type\": \"deadline_expired\", \"message\": \"x\"}' WHERE id::text = %s",
            (failed.job_id,),
        )
    found = {r.status: r for r in repo.job_usage()}
    assert found["succeeded"].model == "m" and found["succeeded"].last_error is None
    assert found["failed"].last_error == "deadline_expired" and found["failed"].failed_1h == 1
    assert repo.active_jobs() == []
