# Style-Bert-VITS2 (JVNV) support: resolution of #310 and runs on the CPU hosts

**Evidence for the maintainer's decision. It is not a qualification.** It records what changed for
the findings S1 to S8 of [the real-engine note](audio-tts-real-engines.md), and the runs behind the
choices. Scope decided by the maintainer: **CPU only** (S7 stays out of scope), child-only recovery
(S5), a cost bound and a RAM gate from measurement (S2, S4), and reproducible pins (S1). No audio,
transcript, token or private path is recorded.

## Runs

| Item | caspar (workstation) | spica (Proxmox LXC, GTX 1080 Ti host, production Worker running) |
| --- | --- | --- |
| CPU | 8 threads | 8 vCPU, `CPUQuota=400%`, `nice -n 19`, cgroup `MemoryMax=8G`, no swap |
| Stack | the repository Worker daemon, manifest, owned child, Gateway speech router, in-memory Control, run as the invoking user | same, run as `nobody`, from the Nix-built package (`nix build .#default`) of the tested commit |
| Pins | interpreter `0b393656…` (python-build-standalone 20251209, CPython 3.11.14), lock `8b397c2d…`; model, encoder and dictionary files equal the source pins | the same two digests on a second host; all asset digests equal |
| Boot to registered | 7.2 to 11.5 s | 19.6 to 20.7 s |
| 10 sentences | 10 / 10; 3.4 to 6.1 s each; RTF 2.2 | 10 / 10 (twice, 20 / 20); 7.4 to 14.0 s each; RTF 4.9 (low priority, shared host) |
| Client cancel mid-inference, then the next request | 17.5 s and 19.6 s until a request succeeded, same Worker | 30.0 s and 30.0 s, same Worker |

The lock reproduces: a fresh `--copies --without-pip` venv installed from `jvnv_requirements.lock`
listed the same 61 packages as the working environment.

### Cost and memory (caspar, one thread as pinned)

| Input | Time | Audio | Child RSS after |
| --- | --- | --- | --- |
| Japanese 10 / 30 / 60 / 85 characters | 3.3 / 10.8 / 24.0 / 40.1 s | 1.4 / 5.1 / 10.8 / 15.4 s | 2.4 / 2.9 / 3.9 / 5.0 GiB |
| ASCII 32 / 64 / 128 characters | 11.1 / 18.3 / 43.6 s | 5.5 / 8.6 / 16.6 s | 5.0 / 5.5 / 6.9 GiB |
| ASCII 255 characters | refused after 84.5 s (output above 30 s) | none | 10.0 GiB |
| 60 further short requests | 2.7 s each | | 8.9 to 11.1 GiB, still rising |

On spica, the worst legal input (ASCII, the most expensive per byte) took 68.0 s at 96 bytes,
74.5 s at 112 and 87.3 s at 128 against the 90 s inference timeout.

## Resolution of S1 to S8

| Finding | Result |
| --- | --- |
| S1 reproducible set | **Fixed.** `jvnv_requirements.lock` is in the package; `LOCK_SHA256` is its digest and `INTERPRETER_SHA256` is the `python3.11` of python-build-standalone 20251209. A test pins the file to the digest. Both hosts reproduced the digests. The serving identity changes. |
| S2 RAM gate | **Fixed.** `required_host_ram_mb` and the compatibility floor are 16,384 (was 4,096). The child still grows without a measured plateau (11.1 GiB after 60 requests), so a long-running instance needs recycling: the runtime now replaces the child after `RECYCLE_AFTER_JOBS` (20) successful jobs, see "Child recycling". |
| S3 CPU slower than real time | **Not changed.** One thread stays the pinned design. RTF 2.2 (workstation) and 4.9 (shared LXC). Boot 20 s on the LXC against `boot_timeout_seconds=120`. |
| S4 input limit does not bound cost | **Fixed.** The limit is 96 bytes (about 32 Japanese characters): the worst ASCII request took 68 s on the LXC. A request over the limit is refused at the Gateway (413). The serving identity changes. |
| S5 every cancel restarts the Worker | **Fixed for the child.** After a failed, timed-out or cancelled inference the runtime closes admission, replaces the child and reports `STARTING` with `recovering`. The Worker health supervisor accepts that only from a runtime that declares `recovery_window_seconds`, only after it was READY once, and only for that window (boot plus stop timeouts plus 5 s); claims pause and nothing latches. Three failures in a row without a successful job, a failed cleanup, a shutdown in progress, or a recovery longer than the window still latch FAILED. Every other non-READY health still latches. Real engine: 5 cancels recovered on the same Worker (17 to 33 s). |
| S6 non-deterministic output | **Documented, unchanged.** The readiness probe is structural. |
| S7 no GPU path | **Out of scope (decision: CPU only).** The 1080 Ti is held by the production Strata Worker (about 10.6 of 11.3 GiB). |
| S8 library logs request text | **Fixed in the child.** The native loader removes every library log handler; verified on the real engine (no log line with request text on stdout/stderr when run unredirected). The descriptors stay redirected to `/dev/null` as before. |
| D4 (HOME state) for the child | **Fixed.** The child HOME is emptied before every start (the engine writes `.cache` and `.ses` there and preflight demands an empty HOME); a Worker restart no longer fails on it. |

## Child recycling

The child never reaches a memory plateau, so the managed runtime replaces it after a fixed number of
successful jobs (`recycle_after_jobs`, 20 in the production manifest; 0 disables).

**Standby switch (default when a second HOME exists).** After the 20th job a second child is booted in
the second private HOME (`<private_home>-standby`, an empty 0700 directory of the Worker user that the
operator provisions, writable for the unit) while the first keeps serving; nothing is closed and no
client sees a gap. When the standby is ready the runtime switches between two IPC calls (under the
IPC lock) and retires the first child, and the two HOMEs swap roles. A failed standby boot leaves the
serving child untouched and is retried after 5 more jobs. A failure of the serving child during the
boot cancels the standby (the usual recovery applies). Peak memory is two children for the boot time
(old about 5 to 6 GiB at 20 jobs, new about 2.5 GiB), inside the 14 G unit limit; the CPU is shared,
so one job may run somewhat slower while the standby boots.

**Fallback.** Without a usable second HOME the old behaviour stays: admission closes, only the child
is replaced in place through the S5 recovery window (about 20 s unavailable, a request arriving then
can get 502). Neither path counts as a failure.

The interval and both HOMEs are deployment tuning, but the recycling interval and the runtime
code enter the serving identity (see the v0.5.1 erratum).

Measured basis: the 60-request run grew by about 2 GiB over its last 60 short requests (8.9 to 11.1 GiB), so 20 jobs keep a child well inside the 14 G unit limit. History: v0.5.1 shipped the in-place replacement only; on the production Worker the 21st request, arriving during the roughly 20 s replacement, got one 502 (see the production record). The standby switch removes that gap.

## Open

* spica cannot host JVNV next to the production Strata Worker without a memory cap: the Worker
  uses about 19 of 32 GiB and the child peaks above 11 GiB over a long run. These runs were capped at
  8 GiB and used short inputs.
* In-memory Control only; no PostgreSQL, real speakers, listening review or rights review.
* Cold page-cache boot was not measured on the LXC.

## Cleanup

The staged files on spica (`/var/lib/tsumgi-audio-verify`) were deleted after the runs.
