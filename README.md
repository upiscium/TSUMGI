# TSUMGI

TSUMGI is a deployment-agnostic compute fabric for scheduling capability-based workloads across heterogeneous compute nodes.

> **Name:** TSUMGI is the project name and, from v0.3.0, the runtime name too (package, commands, units, paths, environment variables and API names). This is a breaking change for installed hosts, which move with `tsumgi-migrate-host`. See [Naming](docs/naming.md) and [Moving a host](docs/host-migration.md).

It is GPU-first, but its control-plane contracts are intentionally not tied to LLMs, a particular accelerator generation, Proxmox, or a one-GPU-per-worker topology.

> **Published stable release:** [v0.5.2](https://github.com/upiscium/TSUMGI/releases/tag/v0.5.2) ([notes](docs/releases/v0.5.2.md)): the Style-Bert-VITS2 child is replaced through a standby child without an admission gap (the JVNV serving identity changes: regenerate the reviewed audio catalog). It does not update any installed host. It follows [v0.5.1](https://github.com/upiscium/TSUMGI/releases/tag/v0.5.1) ([notes](docs/releases/v0.5.1.md)): the Style-Bert-VITS2 child is replaced after a fixed number of jobs (no schema or serving change). It does not update any installed host. It follows [v0.5.0](https://github.com/upiscium/TSUMGI/releases/tag/v0.5.0) ([notes](docs/releases/v0.5.0.md)): sub workers, several Workers on one GPU within declared VRAM budgets (apply migration `009` before starting this Control). It does not update any installed host. It follows [v0.4.5](https://github.com/upiscium/TSUMGI/releases/tag/v0.4.5) ([notes](docs/releases/v0.4.5.md)): the Style-Bert-VITS2 and faster-whisper-ja Workers start from the Nix package (provider sources are trusted by their real path). It does not update any installed host. It follows [v0.4.4](https://github.com/upiscium/TSUMGI/releases/tag/v0.4.4) ([notes](docs/releases/v0.4.4.md)): owned audio Workers may connect to Control over https like the other Workers, so an audio Worker can serve a Control on another host. It does not update any installed host. It follows [v0.4.3](https://github.com/upiscium/TSUMGI/releases/tag/v0.4.3) ([notes](docs/releases/v0.4.3.md)): the audio gateway follows `control.client_auth`, so a site with `client_auth = "none"` can enable audio without a client token (anyone who can reach Control can then use audio). It does not update any installed host. It follows [v0.4.2](https://github.com/upiscium/TSUMGI/releases/tag/v0.4.2) ([notes](docs/releases/v0.4.2.md)): a bounded FIFO queue and an STT admission wait, the VOICEVOX character limit in the serving contract and a reviewed version/voice policy for discovery (a new reviewed VOICEVOX serving revision is needed). It does not update any installed host. It follows [v0.4.1](https://github.com/upiscium/TSUMGI/releases/tag/v0.4.1) ([notes](docs/releases/v0.4.1.md)): Style-Bert-VITS2 (JVNV) support (reproducible pins, a bounded request cost, child-only recovery; a new reviewed serving revision is needed). It does not update any installed host. It follows [v0.4.0](https://github.com/upiscium/TSUMGI/releases/tag/v0.4.0) ([notes](docs/releases/v0.4.0.md)): the pinned faster-whisper-ja STT provider, VOICEVOX and Audio Gateway hardening, release and expiry for audio epoch preparations (migration `008`) and a new operator console look. Audio is off by default and no engine is qualified. It does not update any installed host. It follows [v0.3.0](https://github.com/upiscium/TSUMGI/releases/tag/v0.3.0) ([notes](docs/releases/v0.3.0.md)): the TSUMGI runtime rename (a breaking change), the host migration tool, the operator console and the opt-in audio source series. It does not update any installed host. It follows [v0.2.1](https://github.com/upiscium/TSUMGI/releases/tag/v0.2.1), a patch release that pools Control's PostgreSQL connections ([notes](docs/releases/v0.2.1.md)). It builds on [v0.2.0](https://github.com/upiscium/TSUMGI/releases/tag/v0.2.0) ([notes](docs/releases/v0.2.0.md)): Strata and FreeToken runtimes, llama.cpp KV cache types, and OpenCode-ready streaming. **Breaking since v0.1.x:** the Bonsai 2 runtime flavor is removed, so stored `bonsai2-pq2` manifests no longer load. Native audio engine Serving remains opt-in and unqualified.
>
> **Prior prereleases:** [v0.2.0-rc.2](https://github.com/upiscium/TSUMGI/releases/tag/v0.2.0-rc.2) and [v0.2.0-rc.1](https://github.com/upiscium/TSUMGI/releases/tag/v0.2.0-rc.1) remain immutable historical source candidates. This GA preserves RC2 functional code, and its publication does not update running services.
>
> **Prior releases:** [v0.1.3](https://github.com/upiscium/TSUMGI/releases/tag/v0.1.3) stable ([notes](docs/releases/v0.1.3.md)), [v0.1.2-rc.1](https://github.com/upiscium/TSUMGI/releases/tag/v0.1.2-rc.1) (published prerelease) and [v0.1.1](https://github.com/upiscium/TSUMGI/releases/tag/v0.1.1) stable (Bonsai 2 opt-in). A tag or GitHub Release is a source publication, **not** a production Control/Worker upgrade authorization. Verify actual publication under [GitHub Releases](https://github.com/upiscium/TSUMGI/releases) and use the [operator rollout gate](docs/operator-rollout-gates.md) before site upgrades.
>
> **Support boundary:** x86_64 Linux (NixOS or generic systemd + Nix), PostgreSQL 17 UTF8 and explicitly trusted hosts/clients. Production-grade isolation, an always-on SLA, and fully documented installation-only Real Smoke are not claimed.

## Start here

If you want to **install and run TSUMGI**, start with these two pages:

1. [Installation](docs/installation.md) — choose NixOS or generic systemd and install the Control/Worker packages.
2. [Getting Started](docs/getting-started.md) — bring up Control + one Worker and complete a real `debug.echo` job.

The recommended first deployment is deliberately simple:

```text
PostgreSQL → Control → Worker → debug.echo
```

Verify this path before adding Ollama, llama.cpp, vLLM, FreeToken, or ExLlamaV3.
That keeps base TSUMGI installation problems separate from model-runtime
problems.

Current supported installation paths are:

- **NixOS x86_64-linux:** flake + NixOS module — recommended.
- **Other systemd Linux x86_64:** Nix `#installer` package + first-run TUI.
  The standard llama.cpp RuntimeBackend is provisioned through a separate
  TSUMGI-managed Nix profile; see
  [Installation — RuntimeBackend Nix profile](docs/installation.md#runtimebackend-nix-profile).
- **pip-only:** useful for development, but not currently a complete supported host deployment.

TSUMGI assumes the Linux node, networking, PostgreSQL service, GPU
passthrough/device exposure, and NVIDIA host driver already exist.


## Scope

TSUMGI owns the compute-fabric layer:

- durable job/control state
- worker registration, health, drain, and lifecycle state
- capability- and resource-aware scheduling
- job leases, fencing, retries, and recovery
- accelerator identity verification
- executor lifecycle
- deployment of TSUMGI services onto an existing Linux node
- job result/artifact metadata needed by the fabric

TSUMGI does **not** provision the infrastructure underneath a node. In particular, it does not create or configure:

- virtual machines or containers
- bare-metal operating systems
- Proxmox VM/LXC IDs
- bridges, VLANs, or site routing
- IOMMU or PCI passthrough
- host storage pools
- NVIDIA host drivers

A node enters TSUMGI only after the surrounding infrastructure already satisfies the [Host Prerequisite Contract](docs/host-contract.md).

## Architecture boundary

```text
Infrastructure / virtualization layer
(Proxmox, another hypervisor, bare metal, cloud, ...)
                    │
                    │ already-provisioned Linux node
                    ▼
        ┌────────────────────────┐
        │         TSUMGI         │
        │                        │
        │  Control ─── Workers   │
        │             │          │
        │             └ Executors│
        └────────────────────────┘
```

Proxmox is a supported deployment environment, not a TSUMGI dependency. A Proxmox VM, a Proxmox LXC, a bare-metal Linux host, or another Linux VM may all become workers when they satisfy the same host contract.

## Design principles

- **Worker != GPU.** A worker is the smallest scheduler-visible exclusive compute unit.
- One worker may own one or several accelerator UUIDs.
- Hardware topology and workload capability are separate concepts.
- LLM, System-One/decision, TTS, image generation, and future workload types are executor capabilities, not control-plane special cases.
- Public configuration examples contain placeholders only; real site inventory, addresses, credentials, and GPU UUIDs stay outside the repository.
- Existing development machines may later participate as drainable/borrowable workers without reprovisioning.

## Documentation
- [Documentation site](https://upiscium.github.io/TSUMGI/) — these pages, rendered.
- [Operator console](docs/admin-console.md) — read-only Worker status and Hugging Face model checks (off by default, no authentication).
- [v0.5.2 release notes](docs/releases/v0.5.2.md) (candidate [rc.1](docs/releases/v0.5.2-rc.1.md) stays as history) — Style-Bert standby child (#355).
- [v0.5.1 release notes](docs/releases/v0.5.1.md) (candidate [rc.1](docs/releases/v0.5.1-rc.1.md) stays as history) — Style-Bert child recycling (#351).
- [v0.5.0 release notes](docs/releases/v0.5.0.md) (candidate [rc.1](docs/releases/v0.5.0-rc.1.md) stays as history) — sub workers (#348).
- [v0.4.5 release notes](docs/releases/v0.4.5.md) (candidate [rc.1](docs/releases/v0.4.5-rc.1.md) stays as history) — the Nix packaging fix (#345).
- [v0.4.4 release notes](docs/releases/v0.4.4.md) (candidate [rc.1](docs/releases/v0.4.4-rc.1.md) stays as history) — audio Workers on another host (#342).
- [v0.4.3 release notes](docs/releases/v0.4.3.md) (candidate [rc.1](docs/releases/v0.4.3-rc.1.md) stays as history) — the open audio gateway (#53).
- [v0.4.2 release notes](docs/releases/v0.4.2.md) (candidate [rc.1](docs/releases/v0.4.2-rc.1.md) stays as history) — queueing, STT wait, VOICEVOX limits and discovery policy (#318, #308, #309).
- [v0.4.1 release notes](docs/releases/v0.4.1.md) (candidate [rc.1](docs/releases/v0.4.1-rc.1.md) stays as history) — Style-Bert-VITS2 support (#310).
- [v0.4.0 release notes](docs/releases/v0.4.0.md) (candidates [rc.2](docs/releases/v0.4.0-rc.2.md) and [rc.1](docs/releases/v0.4.0-rc.1.md) stay as history) — audio providers, Gateway hardening, epoch preparation release (migration 008) and the console redesign.
- [v0.3.0 release notes](docs/releases/v0.3.0.md) — the TSUMGI runtime rename, host migration, operator console and opt-in audio sources, with the production evidence. The candidate notes [rc.3](docs/releases/v0.3.0-rc.3.md), [rc.2](docs/releases/v0.3.0-rc.2.md) and [rc.1](docs/releases/v0.3.0-rc.1.md) stay as history.
- [v0.2.1 release notes](docs/releases/v0.2.1.md) — Control PostgreSQL connection pooling.
- [v0.2.0 GA release notes](docs/releases/v0.2.0.md) and [historical RC2](docs/releases/v0.2.0-rc.2.md) / [RC1](docs/releases/v0.2.0-rc.1.md) notes — Qwen3.6 serving runtimes, OpenCode-ready streaming, and the breaking Bonsai 2 removal.
- [v0.1.3 GA release notes](docs/releases/v0.1.3.md) and [historical RC2](docs/releases/v0.1.3-rc.2.md) / [RC1](docs/releases/v0.1.3-rc.1.md) notes — reviewed Chat compatibility and fail-closed audio Worker scope.
- [v0.1.2 GA release notes](docs/releases/v0.1.2.md) and [earlier v0.1.2-rc.1 notes](docs/releases/v0.1.2-rc.1.md) — verified maintenance release scope, version and qualification.
- [v0.1.1 GA](docs/releases/v0.1.1.md) — previous published stable and optional Bonsai 2 contract.
- [v0.1.0 GA release notes](docs/releases/v0.1.0.md) and [historical qualification checklist](docs/ga-qualification-v0.1.0.md) — previously frozen scope and acceptance evidence.
- [Release readiness and deployment decision boundaries](docs/release-readiness.md) — candidate selection, verification and operator gates; not a release authorization.
- [Operator rollout and recovery gates](docs/operator-rollout-gates.md) — service identity, PostgreSQL restoration, existing-version rollback and site go/no-go; production use requires explicit approval.
- [Naming and compatibility](docs/naming.md)

- [Installation](docs/installation.md)
- [Getting Started](docs/getting-started.md)
- [Architecture](docs/architecture.md)
- [Host Prerequisite Contract](docs/host-contract.md)
- [Worker and Resource Contract](docs/worker-contract.md)
- [Job Execution Contract](docs/executor-contract.md)
- [Durable Control Plane](docs/control-plane.md)
- [Existing-Node Deployment](docs/deployment.md)
- [Nix Packaging and NixOS Modules](docs/nix.md)
- [Control / Worker Protocol v1](docs/protocol-v1.md)
- [Borrowable GPU Worker](docs/borrowable-worker.md)
- [Deployment Profiles and v0.1 Acceptance](docs/deployment-profiles.md)
- [Hardware E2E Acceptance](docs/hardware-e2e.md)
- [Runtime Providers and Execution Demand](docs/runtime-providers.md)
- [Runtime Compatibility Matrix](docs/runtime-compatibility.md)
- [Runtime Setup Backend](docs/runtime-setup.md)
- [OpenCode Chat Acceptance](docs/opencode-chat-acceptance.md)
- [Decision Shadow Acceptance](docs/decision-shadow-acceptance.md)
- [Liquid d1-3B System-One Acceptance](docs/decision-d1-3b-acceptance.md) — new experimental text-only profile; prior OpenJev evidence retained
- [Interactive Worker/runtime Setup TUI](docs/setup-tui.md)

## License

See [LICENSE](LICENSE).