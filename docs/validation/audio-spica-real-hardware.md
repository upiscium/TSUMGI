# Real-hardware run of STT and VOICEVOX on the GTX 1080 Ti host (spica)

**Evidence for the maintainer's decision. It is not a qualification.** It repeats, on
the production-class host, the open items of
[the faster-whisper real-engine run](audio-stt-179-real-engine.md#open-items-to-repeat-on-the-ubuntu-lxc-with-the-1080-ti)
and the VOICEVOX run of [the TTS real-engine note](audio-tts-real-engines.md). Style-Bert-VITS2
is on hold and was not run. No audio, transcript, token or private path is recorded; the
spoken sentences were written for this run and are not real-speaker audio.

## Environment

| Item | Value |
| --- | --- |
| Host | `spica`, Proxmox LXC, 8 vCPU, 32 GiB RAM, GTX 1080 Ti 11,264 MiB (compute capability 6.1), driver exposed through `/etc/tsumgi/runtime/nvidia-driver` for the production unit |
| Production Worker | `tsumgi-worker.service` (Strata Qwen3.6, about 10.6 GiB of VRAM) was running for the VOICEVOX leg and **stopped for the GPU leg**: 13:12:03 to 13:17:43 JST (about 5 min 40 s including model start-up). GPU memory was 10,593 MiB before and after; `/v1/models` answered 200 afterwards. No job was in flight (journal empty for 30 minutes before) |
| Repository | `origin/main` b2dcd2d, built with `nix build .#default` (version 0.3.0 in the tree); the provider code was imported from a root-owned checkout, see P1 |
| Stack | the repository's own Worker daemon (real GPU preflight `exact-visible`), manifests, managed runtimes, owned children, Gateway routers and spool channels. **In-memory Control** (no PostgreSQL), ASGI transport, health server stubbed as in the repository tests. Run as `nobody`. Harness: `tools/audio_real_hardware_harness.py` |
| Test-purpose records | the same two TEST-PURPOSE ONLY digests as [the end-to-end note](audio-e2e-181.md) |

## Artifact identities (verified before anything ran)

| Artifact | Result |
| --- | --- |
| CPython 3.11.14 (python-build-standalone 20251209) | tarball SHA-256 equals the published `SHA256SUMS` |
| faster-whisper 1.2.1, ctranslate2 4.9.1, cuBLAS 12.9.3.13, cuDNN 9.28.1.4 | installed with `pip` into a `--copies --without-pip` venv; lock written by `pip freeze` (26 lines): pinned, **not hash-locked** |
| Model `deepdml/faster-whisper-large-v3-turbo-ct2` @ `4df90f75…` | all five files equal the source pins |
| VOICEVOX 0.26.2 archive, `run`, `model/0.vvm` | all three equal the pins |

## Results

### VOICEVOX (CPU, production Worker running on the same host)

| Check | Result |
| --- | --- |
| Worker launch to registered | 1.8 s |
| Speech requests through the Gateway | 10 / 10 returned 200; `x-tsumgi-credit` present on all |
| Client complete-result latency | 1.13 to 1.93 s, p50 1.32 s; RTF about 0.51 over 26.7 s of audio (the host was shared, nice level not set) |

### faster-whisper-ja (GTX 1080 Ti, float32, production Worker stopped)

| Check | Result |
| --- | --- |
| Worker launch to registered | 17.0 s; again 16.9 and 16.9 s on later starts (the page cache stayed warm, see "not done") |
| Requests (10 clips, twice) | 20 / 20 returned 200 |
| Latency | first request 1.37 s, then 0.76 to 0.87 s (p50 0.82 s); RTF 0.33 over 53.3 s of audio |
| Device memory | peak 4,187 MiB device-level (floor 11,264 MiB is the declared capacity) |
| Round trip, VOICEVOX output resampled to 16 kHz | mean CER 0.035; 16 / 20 exact (the same two sentences differ in both passes). A pipeline check, not an accuracy claim |
| `libcuda` discovery | found with no harness change (F1 did not occur on this host: `ldconfig` lists it) |
| `SIGKILL` of the Worker process | the child exited, device memory fell to 2 MiB, a stale 12 KiB run directory was left and removed by the next start |
| Orphan / run-directory cleanup | the next start reported a clean `home` directory (0 entries) |

## Findings

* **P1 (medium) — the provider refuses code under `/nix/store`.** `serving_declaration()` requires every
  source file and its parents to be owned by root or the Worker and not group- or other-writable;
  `/nix/store` is mode 1775 (group `nixbld`), so a Worker started from the Nix package would
  refuse its own provider. The run used a root-owned checkout. A packaged deployment must be checked
  for this before the STT provider is enabled (the VOICEVOX provider has no such source check).
* **P2 (low) — staged files must not be group-writable.** `umask 0002` left group-write bits and the
  environment check rejected the venv; `chmod -R go-w` fixed it. The operator procedure has to say so.
* **P3 (low) — startup failures are uninformative by design** (`Faster-Whisper runtime startup
  failed`); finding P2 needed a direct `preflight()` call. Consider a coded reason in the supervision log
  (as #321 did for VOICEVOX).

## Not done

* PostgreSQL, systemd/NixOS unit sandboxing, #318 G2/G3/G7 and ENOSPC (G10) were not re-checked here.
* A cold page-cache boot: `drop_caches` is read-only in the LXC. The 180 s boot timeout was not
  approached (17 s warm).
* The 245-clip labelled set, real speakers, and the F2 re-check on real audio.
* Reproduction from a hash-locked install; the interpreter and lock digests are operator-supplied staging values.
* Style-Bert-VITS2 (on hold).

## Cleanup

All staged files (`/var/lib/tsumgi-audio-verify`: interpreter, venv, model, engine, clips, spool
and result files) were deleted after the run; no production file under `/etc/tsumgi` or
`/var/lib/tsumgi` was changed.
