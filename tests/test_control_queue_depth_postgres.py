"""#318 G4 option C on real PostgreSQL: bounded, FIFO, race-free."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest

from tsumgi.control import JobStatus, OverloadedError, utc_now
from tsumgi.control.postgres import PostgresControlRepository
from test_audio_artifact_authority_postgres import isolated_database  # noqa: F401
from test_serving_control import claim_serving, serving_submission, serving_worker


@pytest.fixture
def busy(isolated_database):  # noqa: F811
    repo = PostgresControlRepository(isolated_database, lease_seconds=30)
    now = utc_now()
    repo.register_worker(serving_worker("worker"), now=now)
    running = repo.submit_job(serving_submission(now=now), now=now)
    assert claim_serving(repo, "worker", now=now).job_id == running.job_id
    return repo, running, now


def test_depth_zero_refuses_and_a_depth_queues_then_refuses(busy):
    repo, _, now = busy
    with pytest.raises(OverloadedError):
        repo.submit_job(serving_submission(now=now), now=now)
    first = repo.submit_job(serving_submission(now=now), now=now, queue_depth=2)
    second = repo.submit_job(serving_submission(now=now), now=now, queue_depth=2)
    assert first.status is JobStatus.QUEUED and second.status is JobStatus.QUEUED
    with pytest.raises(OverloadedError):
        repo.submit_job(serving_submission(now=now), now=now, queue_depth=2)


def test_queued_jobs_are_claimed_in_arrival_order(busy):
    repo, running, now = busy
    ids = [repo.submit_job(serving_submission(now=now), now=now, queue_depth=3).job_id for _ in range(3)]
    repo.cancel_job(running.job_id)
    order = []
    for _ in range(3):
        claimed = claim_serving(repo, "worker", now=now)
        order.append(claimed.job_id)
        repo.cancel_job(claimed.job_id)
    assert order == ids


def test_concurrent_admissions_never_exceed_the_depth(busy):
    repo, _, now = busy

    def submit(_):
        try:
            return repo.submit_job(serving_submission(now=now), now=now, queue_depth=3).job_id
        except OverloadedError:
            return None

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(submit, range(12)))
    assert sum(1 for item in results if item) == 3


def test_an_unclaimed_queued_job_expires_at_its_deadline(busy):
    repo, _, now = busy
    queued = repo.submit_job(serving_submission(now=now), now=now, queue_depth=1)
    expired = repo.expire_deadline_jobs(now=now + timedelta(seconds=31))
    assert queued.job_id in {item.job_id for item in expired}
    assert repo.get_job(queued.job_id).status is JobStatus.FAILED


@pytest.mark.parametrize("depth", [-1, 1025, True, "2"])
def test_an_invalid_queue_depth_is_refused(busy, depth):
    repo, _, now = busy
    with pytest.raises(ValueError):
        repo.submit_job(serving_submission(now=now), now=now, queue_depth=depth)
