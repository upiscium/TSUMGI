"""The client name on real PostgreSQL: storage, idempotent replay, old writers and the documented query."""
from dataclasses import replace
from pathlib import Path
import re

import pytest

from tsumgi.control import JobSubmission
from tsumgi.control.postgres import PostgresControlRepository
from test_audio_artifact_authority_postgres import isolated_database  # noqa: F401

DOC = Path(__file__).resolve().parents[1] / "docs" / "control-plane.md"


@pytest.fixture
def repo(isolated_database):  # noqa: F811
    repository = PostgresControlRepository(isolated_database, lease_seconds=30)
    yield repository
    repository.close()


def test_the_name_is_stored_read_back_and_kept_on_replay(repo):
    submission = JobSubmission("debug.echo", idempotency_key="k", client_name="kagari")
    first = repo.submit_job(submission)
    assert first.client_name == repo.get_job(first.job_id).client_name == "kagari"
    replay = repo.submit_job(replace(submission, client_name="other"))
    assert (replay.job_id, replay.client_name) == (first.job_id, "kagari")
    assert repo.submit_job(JobSubmission("debug.echo")).client_name is None


def test_a_control_that_does_not_know_the_column_can_still_write(repo, isolated_database):  # noqa: F811
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(isolated_database, autocommit=True) as db:
        [job_id] = db.execute(
            "INSERT INTO jobs (id, capability, created_at, available_at, updated_at) "
            "VALUES (gen_random_uuid(), 'debug.echo', now(), now(), now()) RETURNING id::text"
        ).fetchone()
    assert repo.get_job(job_id).client_name is None


def test_the_documented_usage_query_counts_per_client(repo, isolated_database):  # noqa: F811
    psycopg = pytest.importorskip("psycopg")
    for name in ("opencode", "opencode", None):
        repo.submit_job(JobSubmission("debug.echo", client_name=name))
    [query] = re.findall(r"```sql\n(.*?)```", DOC.read_text(encoding="utf-8"), re.S)
    with psycopg.connect(isolated_database) as db:
        rows = db.execute(query).fetchall()
    assert [(row[0], row[1], row[3], row[4]) for row in rows] == [
        ("opencode", "debug.echo", 2, 0), (None, "debug.echo", 1, 0),
    ]
