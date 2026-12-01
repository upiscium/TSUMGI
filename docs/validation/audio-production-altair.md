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
