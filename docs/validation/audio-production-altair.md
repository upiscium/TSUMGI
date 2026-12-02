# Audio in production: altair (VOICEVOX, Style-Bert-VITS2 JVNV, STT)

Record of the production rollout on 2026-12-01, requested and approved by the owner (no RCON
notice; timing left to the operator). No tokens, URLs with credentials or database strings are
recorded here.

## Topology

| Part | Where | Notes |
| --- | --- | --- |
| Control | production Control LXC (PostgreSQL at its own host), public gateway `https://tsumgi.arc.upiscium.dev` | one Control, one database, one admin console; audio follows `client_auth` like the LLM gateways (no audio-only token) |
| `altair` Worker | altair LXC, GTX 1080 Ti (11,264 MiB) | existing embedding + decision Worker, now declares `gpu_budget_mb = 5120` |
| `altair-audio-voicevox` | altair, CPU | VOICEVOX 0.26.2, voice `zundamon-normal` |
| `altair-audio-jvnv` | altair, CPU | Style-Bert-VITS2 JVNV, voice `jvnv-f1-neutral` |
| `altair-audio-stt` | altair, GPU **sub worker** of `altair` | faster-whisper-ja, `gpu_parent_id = "altair"`, `gpu_budget_mb = 4608` |

The audio Workers connect to Control over https exactly like the LLM Workers (#342); each audio
runtime is a systemd unit with its own `MemoryMax` (4 G / 14 G / 6 G) and runs as the
`tsumgi-audio` group.

## Releases involved

v0.4.0 to v0.4.5 (audio line, Style-Bert-VITS2, queueing, https audio Workers, Nix path
resolution) and v0.5.0 (GPU sub workers, migration 009). The v0.4.5 serving identities were
corrected by an erratum (catalog regenerated): jvnv `9ba60fa1…`, stt `4dbe5710…`,
voicevox `517a73b6…`.

## Sequence and checks (2026-12-01)

1. Migration `009_worker_gpu_shares.sql` applied after a dump of `workers` and
   `schema_migrations`; the still-running v0.4.3 Control stayed healthy (columns are additive).
2. Control switched to the v0.5.0 profile (systemd drop-in `73-v050.conf`) while no job was queued
   or running. All 7 Workers were `online` within seconds; `/v1/health` ok, `/v1/models` 200.
3. `altair` Worker: `gpu_budget_mb = 5120`, v0.5.0 installer profile, restart. Health `ready`,
   embedding and decision serving unchanged; VRAM 3,415 MiB.
4. STT registered as a sub worker (5,120 + 4,608 = 9,728 of 11,264 MiB, accepted by the
   registration check), started and enabled. VRAM with STT resident: 7,437 MiB.
5. End to end through the public gateway: `POST /v1/audio/speech` (`voicevox-zundamon`,
   `zundamon-normal`) returned 200 `audio/wav`; that audio, converted to 16 kHz mono PCM16,
   was transcribed by `POST /v1/audio/transcriptions` (`stt-fw-ja`) to
   「こんにちは。音声認識のテストです。」 (200).

## Client-facing facts found during the check

* The transcription input must be a canonical 44-byte-header PCM16 WAV: ffmpeg's default output
  adds a `LIST` chunk and is refused with 415 `unsupported_audio_extra_chunk`
  (`-map_metadata -1 -fflags +bitexact -flags:a +bitexact` avoids it).
* The multipart boundary is limited to `[A-Za-z0-9_-]`; `curl -F` boundaries contain dots and
  get 415 `unsupported_media_type`. Both are intentional gateway policy.

## Rollback

Control: remove the `73-v050.conf` drop-in, `daemon-reload`, restart. altair: restore the
`worker.toml` and drop-in saved under `/etc/tsumgi/rollback/pre-v050-*`. Migration 009 is
additive and needs no reversal. Stopping `tsumgi-audio-stt` frees its VRAM.

## Not verified

* Style-Bert-VITS2 and VOICEVOX were not re-synthesised under the sub-worker release beyond the
  Worker restart (both came back `ready`); STT queueing under concurrent load on this GPU was not
  measured.
* A real ENOSPC on the spool disk (the floor check exists, see `audio-e2e-181.md`).

## Addendum: v0.5.1 and child recycling (2026-12-01)

* altair's audio units now run the v0.5.1 installer profile. The JVNV Worker first failed to start
  (`Style-Bert-VITS2 manifest configuration is invalid`): its serving manifest still carried the
  v0.5.0 identity. **The v0.5.1 release notes were wrong to say that no serving identity changes**
  (erratum posted on both GitHub releases): the recycling interval is part of the JVNV execution
  configuration and the adapter digests, so `jvnv-f1` moved from `9ba60fa1…` to `79eaf483…`
  (execution config `ae8a0ebf…` to `a82236e1…`). VOICEVOX and STT are unchanged.
* Fix applied in production: manifests regenerated on altair, the reviewed catalog replaced on
  Control (backup under `/etc/tsumgi/rollback/pre-v051-*`), Control restarted while idle, JVNV
  Worker started and `ready`. Only the JVNV entries of the catalog differ.
* Recycling check through the public gateway: 25 sequential `jvnv-f1` requests all ended 200
  (one needed a retry). After the 20th job the Worker logged `Runtime is recovering; claims paused
  for at most 127 s`, and a new child process (fresh RSS about 2.5 GiB) was serving again within
  about a minute.
* **Cost seen by a client:** request 21, sent while the child was being replaced, got **502** once;
  the retry succeeded. So every 20 jobs one request can fail during the replacement window. This is
  not yet smoothed over (queueing a request through the window, or recycling only when idle for a
  moment, would need a decision).

## Addendum: v0.5.2 and the standby child (2026-12-01)

* altair's audio units run the v0.5.2 installer profile. The notes stated the serving identity change up
  front this time and it matched: only the JVNV entries of the reviewed catalog differ (`jvnv-f1`
  deployment revision `79eaf483…` to `953e3a5c…`, execution config `a82236e1…` to `63527660…`);
  VOICEVOX (`517a73b6…`) and STT (`4dbe5710…`) are unchanged.
* Provisioning: `/var/lib/tsumgi-audio/jvnv-home-standby` (0700, owned by the Worker user) and the
  same path in the JVNV unit's `ReadWritePaths`. The catalog was replaced on Control (backup under
  `/etc/tsumgi/rollback/pre-v052-*`), Control restarted while no job was queued or running, then the
  JVNV Worker came back `ready`. VOICEVOX and STT units were restarted onto the same profile.
* Check through the public gateway: 45 sequential `jvnv-f1` requests, **all 200, no 502**. Two
  recycles happened (after the 20th and 40th job). The child sampling every 3 s showed the old and the
  new child side by side for about 15 s (about 2.7 GiB and 2.4 GiB RSS), the Worker never reported
  `recovering`, and the journal has no failure or error line in that window.
* Not measured: peak memory with a child near the 20-job size under heavier inputs, and a failed standby
  boot on the real Worker (covered by unit tests only).
