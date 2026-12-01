# Bounded FIFO queue, STT admission wait and the VOICEVOX character limit: checks on the 1080 Ti host

**Evidence for the maintainer's decision. It is not a qualification.** It records the checks behind
#318 (G4 option C, the STT admission wait, a real ENOSPC) and #308 (E2, the character limit).
No audio, transcript, token or private path is recorded.

## What was added

| Item | Change |
| --- | --- |
| #318 G4 option C | `speech.queue_depth`, `transcriptions.queue_depth` (default `0`, the unchanged 429). When every compatible Worker is full, up to that many Jobs per serving deployment wait `QUEUED` and are claimed in arrival order (priority, then sequence) instead of getting an immediate 429. PostgreSQL serializes the admission of one deployment with an advisory lock, so concurrent requests cannot exceed the depth; the in-memory repository does the same. No migration. |
| #318 STT wait | `transcriptions.admission_wait_seconds`, `max_admission_waiters` (default off). The staged input is **held** while waiting and removed when the wait ends without admission (`AudioInputChannel.submit(retain_on_overload=…)`, `discard_unadmitted`). Not FIFO; the queue is. |
| #308 E2 | The VOICEVOX serving contract declares `input_chars: 2730` next to `input_bytes`; the Gateway answers 413 before admission. The profile accepts `input_chars` only for speech, at most `input_bytes`. The VOICEVOX serving identity changes; other providers are unchanged. |

## Checks

| Check | Result |
| --- | --- |
| Unit tests | in-memory repository (depth, FIFO claim order, cancel frees a place, deadline expiry, invalid depth), speech and STT gateways, the input channel (held input, `discard_unadmitted` refuses a bound input), config keys, `input_chars` |
| Real PostgreSQL 17 (local cluster) | 12 concurrent admissions at depth 3 admitted exactly 3; queued Jobs were claimed in arrival order; an unclaimed queued Job expired at its deadline |
| Real VOICEVOX 0.26.2 on the 1080 Ti host (CPU, one slot, production Worker running, nice 19) | 6 staggered requests: depth 0 gave `200, 200, 429 x4` with `Retry-After: 2`; depth 3 gave four `200` completing in arrival order (2.7, 4.1, 5.4, 6.8 s) and two `429` |
| Real ENOSPC (300 KB tmpfs output spool, 52 KB free) | floor off: 10 / 10 requests returned 502 `backend_failure` after the job ran (the publish hit ENOSPC), the Worker kept serving and no partial file was left (free space unchanged); floor on (200 KB): 10 / 10 returned 503 `spool_disk_low` in 1 to 2 ms without running a job |
| The spool with room (300 KB, nothing else on it) | 10 / 10 succeeded: outputs are released once read (#318 G3), so the spool did not fill |

## Not done

* The STT queue and wait were **not** run on the GPU (it needs the production Worker stopped);
  they are covered by the tests above and share the Control code with speech.
* In-memory Control on the host; PostgreSQL was a local cluster, not the host's.
* `max_pending_admissions` still bounds the requests in flight: it must be at least the Worker
  slots plus `queue_depth` for the queue to fill. Admission before a Worker claims its Job is not
  counted (the poll interval, 0.2 s), so the first two requests in the depth 0 run were both admitted.
* The input spool ENOSPC on the host and the free-disk floor of the input spool were not repeated;
  only the output spool was.

## Cleanup

The staged files on the host (`/var/lib/tsumgi-audio-verify`, the tmpfs, the engine) were removed.
