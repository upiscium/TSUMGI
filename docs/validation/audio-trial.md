# Audio trial record (#181)

Use a disposable, non-production Control database, private spool roots, and
dedicated Workers. Do not point an existing chat Worker at an audio model.
The stock provider registry is not sufficient to run this trial: stop if an
independently qualified provider, STT selection, or rights review is missing.
A standalone preview, direct engine call or synthetic executor is not an E2E
result. Do not enable the registry just to make this checklist pass.

| Before sending traffic | Evidence to keep privately |
| --- | --- |
| Runtime and rights | Exact engine/model/runner revisions and hashes; approved voice and style; applicable terms and credit; consent for all recordings; verify native request logging will not retain input text. |
| Workload identity | Catalog, profile, contract and deployment revisions; Worker class, device/driver, precision, memory; actual model-loaded readiness and exact serving epoch. |
| Containment and rollback | Dedicated test service identities, separate tokens, no production routing, quotas and deadlines, backup of test configuration. Record disabled-state Chat/Embedding/Decision smoke results before changes. |

1. Query `/v1/audio/voices?model=...` with the audio-client credential for
   each synthesis profile. Match alias, style, credit and revision to the
   approved record. An entry in the catalog alone does not establish readiness.
2. Submit the same non-personal Japanese sentence to `/v1/audio/speech`
   for each of the **two distinct** provider profiles. Correlate each request
   privately with a durable Job, claimed Worker, attempt and runtime epoch.
   Verify PCM16 WAV container, sample rate, channels, nonzero duration, size,
   digest and audible speech. A Japanese listener should record whether the
   content is intelligible and matches the sentence. Do not publish WAVs.
3. Use the human-selected STT profile and its frozen #178 thresholds on the
   labelled private fixtures, through `/v1/audio/transcriptions`. Record
   correctness separately from complete-result latency. A JSON response with
   a `text` field does not establish quality.
4. For each provider, separate cold and warm runs, record repetition count,
   p50/p95 of request-to-complete-result time, queue wait, execution time,
   resource usage and contention. Never label complete WAV latency as
   first-audio latency.
5. Disable one trial backend and request its pinned voice. Record the
   rejection and absence of a successful Job on any *other* provider.
   Check ordinary invalid model/voice/format, cancellation and deadline cases,
   and capture disk/Job readback for TTL cleanup. Distinguish synthetic
   regression coverage from what was actually observed on this deployment.
6. Stop trial ingress; drain/cancel trial Jobs and stop **only** test-owned
   Workers. Never stop a user-managed VOICEVOX engine during detach. Verify
   spool disposition, disable trial routing, restore the saved trial config
   and repeat the non-audio smoke checks. Retained Job text/transcripts in the
   database and backups need a separate retention decision.

For each row of the final record use **pass / fail / not run**, with a private
evidence reference. Publish only reviewed, redacted summaries: no transcript,
audio, request body, authorization header, lease token, native query string,
host coordinate or private path. Report operational acceptance, source tests,
and release status separately.
