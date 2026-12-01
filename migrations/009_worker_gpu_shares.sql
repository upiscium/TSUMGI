-- Sub workers: several Workers may share one GPU when each declares a VRAM budget (additive, optional).
-- gpu_budget_mb is the VRAM a Worker declares for itself; gpu_parent_id names the Worker that owns the GPU
-- when this one is a sub worker. Control checks the budgets of a GPU never exceed its capacity at registration.
-- A Worker that declares neither keeps the exclusive-GPU behaviour, so existing rows are unchanged.
BEGIN;

ALTER TABLE workers ADD COLUMN IF NOT EXISTS gpu_parent_id text;
ALTER TABLE workers ADD COLUMN IF NOT EXISTS gpu_budget_mb integer;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'workers_gpu_share_valid') THEN
        ALTER TABLE workers ADD CONSTRAINT workers_gpu_share_valid CHECK (
            (gpu_budget_mb IS NULL OR (gpu_budget_mb > 0 AND gpu_count = 1 AND gpu_budget_mb <= max_single_gpu_vram_mb))
            AND (gpu_parent_id IS NULL OR (gpu_budget_mb IS NOT NULL AND gpu_parent_id <> id))
        );
    END IF;
END
$$;

COMMIT;
