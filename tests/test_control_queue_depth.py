"""#318 G4 option C: a bounded FIFO queue in Control instead of an immediate 429."""
from datetime import timedelta

import pytest

from tsumgi.control import InMemoryControlRepository, JobStatus, OverloadedError, utc_now
from test_serving_control import claim_serving, serving_submission, serving_worker


def busy_repo(now):
    repo = InMemoryControlRepository(worker_ttl_seconds=60)
    repo.register_worker(serving_worker("worker"), now=now)
    running = repo.submit_job(serving_submission(now=now), now=now)
    assert claim_serving(repo, "worker", now=now).job_id == running.job_id
    return repo, running


def test_depth_zero_is_the_unchanged_immediate_refusal():
    now = utc_now()
    repo, _ = busy_repo(now)
    with pytest.raises(OverloadedError):
        repo.submit_job(serving_submission(now=now), now=now)
    with pytest.raises(OverloadedError):
        repo.submit_job(serving_submission(now=now), now=now, queue_depth=0)


def test_a_full_worker_queues_up_to_the_depth_then_refuses():
    now = utc_now()
    repo, _ = busy_repo(now)
    first = repo.submit_job(serving_submission(now=now), now=now, queue_depth=2)
    second = repo.submit_job(serving_submission(now=now), now=now, queue_depth=2)
    assert first.status is JobStatus.QUEUED and second.status is JobStatus.QUEUED
    with pytest.raises(OverloadedError):
        repo.submit_job(serving_submission(now=now), now=now, queue_depth=2)


def test_queued_jobs_are_claimed_in_arrival_order_when_capacity_frees():
    now = utc_now()
    repo, running = busy_repo(now)
    first = repo.submit_job(serving_submission(now=now), now=now, queue_depth=3)
    second = repo.submit_job(serving_submission(now=now), now=now, queue_depth=3)
    third = repo.submit_job(serving_submission(now=now), now=now, queue_depth=3)
    order = []
    repo.cancel_job(running.job_id)
    for _ in range(3):
        claimed = claim_serving(repo, "worker", now=now)
        order.append(claimed.job_id)
        repo.cancel_job(claimed.job_id)
    assert order == [first.job_id, second.job_id, third.job_id]


def test_a_cancelled_queued_job_frees_its_place():
    now = utc_now()
    repo, _ = busy_repo(now)
    queued = repo.submit_job(serving_submission(now=now), now=now, queue_depth=1)
    with pytest.raises(OverloadedError):
        repo.submit_job(serving_submission(now=now), now=now, queue_depth=1)
    repo.cancel_job(queued.job_id)
    again = repo.submit_job(serving_submission(now=now), now=now, queue_depth=1)
    assert again.status is JobStatus.QUEUED


def test_an_unclaimed_queued_job_expires_at_its_deadline():
    now = utc_now()
    repo, _ = busy_repo(now)
    queued = repo.submit_job(serving_submission(now=now), now=now, queue_depth=1)
    expired = repo.expire_deadline_jobs(now=now + timedelta(seconds=31))
    assert queued.job_id in {item.job_id for item in expired}
    assert repo.get_job(queued.job_id).status is JobStatus.FAILED


def test_a_free_worker_never_queues_behind_the_depth():
    now = utc_now()
    repo = InMemoryControlRepository(worker_ttl_seconds=60)
    repo.register_worker(serving_worker("worker"), now=now)
    job = repo.submit_job(serving_submission(now=now), now=now, queue_depth=0)
    assert job.status is JobStatus.QUEUED


@pytest.mark.parametrize("depth", [-1, 1025, True, 1.5, "2", None])
def test_an_invalid_queue_depth_is_refused(depth):
    now = utc_now()
    repo, _ = busy_repo(now)
    with pytest.raises(ValueError):
        repo.submit_job(serving_submission(now=now), now=now, queue_depth=depth)
