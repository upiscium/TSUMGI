"""Bounded, process-local pre-admission audio input (Issue #174).

This deliberately does not expose a Worker download API or imply that a
filesystem write and a PostgreSQL admission are an atomic transaction.
"""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import replace
from datetime import UTC, datetime
from threading import RLock
import secrets

from ..control.models import JobSubmission, JobStatus
from ..control.repository import (
    _submission_matches,
    ConflictError, DeadlineExceededError, NoCompatibleDeployment,
    NotFoundError, OverloadedError, RepositoryError, StorageUnavailable,
)
from .artifact_spool import ArtifactSpool
from .disk_floor import DiskFloor
from .pcm16 import validate_pcm16_wav


# A Job in one of these states can never again hold a Worker attempt, so its
# staged input is dead weight (and private audio). A retryable failure goes back
# to QUEUED and is not terminal, so its input is kept for the next attempt.
_TERMINAL = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.CANCELLED})


@dataclass(frozen=True)
class _Input:
    artifact_id: str
    scope: str
    receipt: dict
    job_id: str | None = None
    submission: JobSubmission | None = None


class AudioInputChannel:
    """Single-Control staged WAV owner; caller supplies an exclusive spool."""

    def __init__(
        self, repository, spool: ArtifactSpool, *, max_bytes: int,
        max_decoded_bytes: int | None = None, max_duration_seconds: int = 60,
        disk_floor: DiskFloor | None = None,
    ):
        if disk_floor is not None and not isinstance(disk_floor, DiskFloor):
            raise TypeError("expected a DiskFloor")
        self.disk_floor = disk_floor
        if not isinstance(spool, ArtifactSpool):
            raise TypeError("expected an ArtifactSpool")
        if (type(max_bytes) is not int or max_bytes < 44
                or max_bytes > spool._max_bytes):
            raise ValueError("invalid maximum audio input bytes")
        if max_decoded_bytes is None:
            max_decoded_bytes = max_bytes
        if type(max_decoded_bytes) is not int or max_decoded_bytes < 2:
            raise ValueError("invalid decoded PCM16 size limit")
        if type(max_duration_seconds) is not int or max_duration_seconds < 1:
            raise ValueError("invalid PCM16 duration limit")
        if spool._max_total_bytes is None or spool._max_artifacts is None:
            raise ValueError("finite audio input aggregate quotas required")
        self.repository = repository
        self.spool = spool
        self.max_bytes = max_bytes
        self.max_decoded_bytes = max_decoded_bytes
        self.max_duration_seconds = max_duration_seconds
        self._lock = RLock()
        self._inputs: dict[str, _Input] = {}

    def reap_expired(self) -> int:
        """Reclaim verified TTL-expired files and their in-memory receipts."""
        with self._lock:
            count = self.spool.reap_expired()
            for ident in tuple(self._inputs):
                if ident not in self.spool._records:
                    del self._inputs[ident]
            return count

    def _release_terminal_locked(self, job_id: str | None = None) -> int:
        """Delete the input of every bound Job that is durably terminal.

        Authority is the repository read made here, never the caller's belief.
        Uncertainty (repository error, failed deletion) keeps file and receipt;
        the TTL remains the backstop. Idempotent.
        """
        removed = 0
        for ident, staged in tuple(self._inputs.items()):
            try:
                if staged.job_id is not None:
                    if job_id is not None and staged.job_id != job_id:
                        continue
                    job = self.repository.get_job(staged.job_id)
                elif staged.submission is not None and staged.submission.idempotency_key:
                    # A lost COMMIT acknowledgement: find the Job only by the
                    # pinned request identity, exactly as read_for_worker does.
                    job = self.repository.get_job_by_idempotency_key(
                        staged.submission.idempotency_key)
                    if (job is None or (job_id is not None and job.job_id != job_id)
                            or not _submission_matches(job, staged.submission)):
                        continue
                else:
                    continue
            except RepositoryError:
                continue
            if job.status not in _TERMINAL:
                continue
            try:
                self.spool.delete(ident, scope=staged.scope)
            except (OSError, ValueError):
                continue
            del self._inputs[ident]
            removed += 1
        return removed

    def release_terminal(self, job_id: str | None = None) -> int:
        """Release the input of one terminal Job, or of all of them."""
        with self._lock:
            return self._release_terminal_locked(job_id)

    def reap_terminal(self) -> int:
        with self._lock:
            return self._release_terminal_locked()

    def disk_status(self) -> dict | None:
        """Free-space health view for operators; None when no floor is set."""
        return None if self.disk_floor is None else self.disk_floor.status()

    def stage(self, data: bytes) -> dict:
        """Receive verified bounded WAV bytes under an unguessable local ID."""
        with self._lock:
            self.reap_expired()
            validate_pcm16_wav(
                data, max_wire_bytes=self.max_bytes,
                max_decoded_bytes=self.max_decoded_bytes,
                max_duration_seconds=self.max_duration_seconds,
            )
            if (len(self.spool._records) >= self.spool._max_artifacts
                    or self.spool._total_bytes + len(data) > self.spool._max_total_bytes):
                # Quota is tight: free finished Jobs' inputs before refusing, so
                # throughput is not capped by max_artifacts / TTL.
                self._release_terminal_locked()
            if self.disk_floor is not None:
                self.disk_floor.check()  # SpoolDiskLow before any file is written
            scope = "input-stage:" + secrets.token_hex(16)
            receipt = self.spool.stage(data, scope=scope)
            aid = receipt["artifact_id"]
            self._inputs[aid] = _Input(aid, scope, receipt)
            return {
                "uri": "tsumgi-audio-input:" + aid,
                "media_type": "audio/wav",
                "digest": "sha256:" + receipt["sha256"],
                "size_bytes": receipt["size"],
            }

    def submit(
        self, submission: JobSubmission, *, artifact_uri: str,
        queue_depth: int = 0, retain_on_overload: bool = False,
    ):
        """Bind a staged input to a Job; delete it if admission fails.

        queue_depth is passed to the repository (a FIFO queue in Control, #318 G4 option C).
        retain_on_overload keeps a first, overload-refused input for a retry of the same
        submission (an overloaded submission inserts no Job); the caller then removes it with
        discard_unadmitted when its wait ends without admission.

        The per-process lock serializes use of this input receipt. An unusual
        post-admission local filesystem failure must not roll back the DB Job:
        the caller must handle it explicitly, not claim atomicity.
        """
        if (submission.capability != "audio.transcribe"
                or submission.serving is None or submission.deadline_at is None
                or not submission.idempotency_key):
            raise ConflictError("audio input binding rejected")
        if type(artifact_uri) is not str or not artifact_uri.startswith("tsumgi-audio-input:"):
            raise ConflictError("audio input binding rejected")
        ident = artifact_uri[len("tsumgi-audio-input:"):]
        with self._lock:
            staged = self._inputs.get(ident)
            if staged is None:
                raise ConflictError("audio input binding rejected")
            # Persist first request identity before any outcome-uncertain call.
            # A different key/payload cannot commit another Job for this input.
            if "audio_input" in submission.payload:
                raise ConflictError("audio input binding rejected")
            payload = dict(submission.payload)
            payload["audio_input"] = {
                "uri": artifact_uri,
                "media_type": "audio/wav",
                "digest": "sha256:" + staged.receipt["sha256"],
                "size_bytes": staged.receipt["size"],
            }
            bound = replace(submission, payload=payload)
            if staged.submission is not None and staged.submission != bound:
                raise ConflictError("audio input binding rejected")

            self.spool.read(ident, scope=staged.scope)
            # The spool's monotonic TTL must cover the full advertised Job
            # deadline, not just the immediate admission. Future available_at
            # remains bounded because it must precede deadline_at.
            created = self.spool._records[ident][1]
            remaining = self.spool._ttl - (self.spool._now() - created)
            until_deadline = (
                submission.deadline_at.astimezone(UTC) - datetime.now(UTC)
            ).total_seconds()
            if staged.submission is None and (
                until_deadline <= 0 or until_deadline >= remaining
            ):
                # A definitely rejected first admission cannot retain this
                # pre-admission input indefinitely. Pending/bound work is
                # never destroyed by an invalid retry.
                if staged.submission is None:
                    try:
                        self.spool.delete(ident, scope=staged.scope)
                    except (OSError, ValueError):
                        pass
                    else:
                        del self._inputs[ident]
                raise ConflictError("audio input lifetime insufficient")

            first_attempt = staged.submission is None
            if first_attempt:
                staged = replace(staged, submission=bound)
                self._inputs[ident] = staged
            try:
                recorded = self.repository.submit_job(
                    bound, **({"queue_depth": queue_depth} if queue_depth else {}))
                if staged.job_id is not None and recorded.job_id != staged.job_id:
                    raise ConflictError("audio input binding rejected")
            except StorageUnavailable:
                # A lost COMMIT acknowledgement is not proof of rollback.
                # Preserve input for the same idempotency key to reconcile.
                raise
            except OverloadedError:
                # An overloaded submission inserts no Job. With retain_on_overload the first input
                # is kept for a retry of the same submission; the caller discards it when done.
                if first_attempt and not retain_on_overload:
                    try:
                        self.spool.delete(ident, scope=staged.scope)
                    except (OSError, ValueError):
                        pass
                    else:
                        del self._inputs[ident]
                raise
            except (ConflictError, DeadlineExceededError, NoCompatibleDeployment,
                    ValueError, TypeError, KeyError):
                # Only a definitely rejected *first* request can be cleaned.
                # Existing/pending admissions may already have committed.
                if first_attempt:
                    try:
                        self.spool.delete(ident, scope=staged.scope)
                    except (OSError, ValueError):
                        pass
                    else:
                        del self._inputs[ident]
                raise
            self._inputs[ident] = replace(staged, job_id=recorded.job_id)
            return recorded

    def read_for_worker(
        self, job_id: str, *, worker_id: str, attempt: int,
        lease_token: str, runtime_instance_epoch: str,
    ) -> bytes:
        """Only the currently fenced Worker attempt may retrieve bound input."""
        with self._lock:
            self.repository._authorize_audio_artifact_attempt(
                job_id, worker_id=worker_id, attempt=attempt,
                lease_token=lease_token,
                runtime_instance_epoch=runtime_instance_epoch,
            )
            job = self.repository.get_job(job_id)
            binding = job.payload.get("audio_input")
            if not isinstance(binding, dict):
                raise NotFoundError("audio input unavailable")
            uri = binding.get("uri")
            if type(uri) is not str or not uri.startswith("tsumgi-audio-input:"):
                raise NotFoundError("audio input unavailable")
            ident = uri.removeprefix("tsumgi-audio-input:")
            staged = self._inputs.get(ident)
            if (staged is None
                    or (staged.job_id is not None and staged.job_id != job_id)
                    or binding.get("size_bytes") != staged.receipt["size"]
                    or binding.get("digest") != "sha256:" + staged.receipt["sha256"]
                    or binding.get("media_type") != "audio/wav"):
                raise NotFoundError("audio input unavailable")

            if staged.job_id is None:
                # PostgreSQL may commit admission but lose its acknowledgement.
                # Rebind only to the authoritative, current Worker-owned Job
                # whose complete request matches the previously pinned request,
                # using the SAME comparison as repository idempotency handling.
                # Matching URI/digest alone is insufficient.
                if (staged.submission is None
                        or job.idempotency_key != staged.submission.idempotency_key
                        or not _submission_matches(job, staged.submission)):
                    raise NotFoundError("audio input unavailable")
                staged = replace(staged, job_id=job_id)
                self._inputs[ident] = staged

            content = self.spool.read(ident, scope=staged.scope)
            # Do not reuse an authorization granted before disk I/O.
            self.repository._authorize_audio_artifact_attempt(
                job_id, worker_id=worker_id, attempt=attempt,
                lease_token=lease_token,
                runtime_instance_epoch=runtime_instance_epoch,
            )
            return content

    def discard_unadmitted(self, artifact_uri: str) -> None:
        """Remove an input kept across overload-refused attempts; it never became a Job.

        Only for a caller that saw a definite refusal. An input that is bound to a Job is refused.
        """
        ident = artifact_uri.removeprefix("tsumgi-audio-input:")
        with self._lock:
            staged = self._inputs.get(ident)
            if staged is None:
                return
            if staged.job_id is not None:
                raise ConflictError("audio input binding rejected")
            self.spool.delete(ident, scope=staged.scope)
            del self._inputs[ident]

    def discard(self, artifact_uri: str) -> None:
        ident = artifact_uri.removeprefix("tsumgi-audio-input:")
        with self._lock:
            staged = self._inputs.get(ident)
            if (staged is None or staged.job_id is not None
                    or staged.submission is not None):
                raise NotFoundError("staged audio input unavailable")
            self.spool.delete(ident, scope=staged.scope)
            del self._inputs[ident]
