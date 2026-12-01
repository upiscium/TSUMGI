# Sub workers: several Workers on one GPU

**Status:** implemented (v0.5.0). Optional and off unless a Worker declares a VRAM budget.

## Problem

Control gives each GPU to exactly one Worker (`GPU identity overlaps with worker X`, HTTP 409). A site that
wants to run an audio Worker next to an existing Embedding/Decision Worker on the same card could not,
even with plenty of free VRAM. Audio Workers must stay dedicated (they own the file transfer of their
jobs), so putting everything into one Worker is not an option.

## Model

- A **parent** Worker owns the GPU as before and declares `gpu_budget_mb`, the VRAM it reserves for itself.
- A **sub worker** is a Worker record with the **same single GPU**, `gpu_parent_id = <parent>` and its own
  `gpu_budget_mb`. It keeps its own capabilities, serving binding, runtime epoch, leases and health, and runs as
  its own process, so a failure in one does not take down the other.
- Configuration (`[worker]` table):

  ```toml
  # parent (existing Worker)
  gpu_budget_mb = 5120
  # sub worker
  gpu_parent_id = "altair"
  gpu_budget_mb = 4608
  ```

## What Control enforces at registration

1. An overlapping GPU is refused (as before) unless both Workers are members of one declared share: both declare a
   budget, they list the same GPU, and one is the other's parent or both have the same parent.
2. The declared budgets of the whole group, the registering Worker included, may not exceed the GPU's VRAM
   (`409 GPU VRAM budget exceeded: N MiB declared of M MiB`). A parent that restarts with a bigger budget is checked
   against its running sub workers.
3. A sub worker needs its parent registered, online (or holding jobs) and on the same GPU, and a sub worker
   cannot be a parent.
4. An offline Worker without jobs releases its budget.
5. A Worker that declares nothing behaves exactly as before: exclusive.

The budgets are **declarations**. Control does not measure VRAM, so an operator sizes them from the real peaks
(for example Embedding+Decision about 3.4 GiB, faster-whisper-ja about 4.2 GiB on a 11,264 MiB card).

## Storage and wire

Migration `009_worker_gpu_shares.sql` adds two nullable columns to `workers` with a CHECK (positive budget within the
single GPU, a parent implies a budget, not its own parent). Existing rows are unchanged. The two fields are only
present on the wire when set, so a plain Worker's registration is byte-identical to before. In 0.x a schema
step is signalled by the minor version, so this is v0.5.0: apply `009` before starting this Control.

## Not covered

No VRAM measurement or enforcement at runtime, no scheduling by free VRAM, no admin console column yet.
