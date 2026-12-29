-- The self-declared name of the service that submitted a Job (X-TSUMGI-Client), for usage counts.
-- Additive and nullable: NULL means the client sent no usable name, which includes every existing row.
-- Stop Control before applying this file. A running Control holds pooled connections whose prepared
-- "SELECT * FROM jobs" statements PostgreSQL rejects once the column list changes.
BEGIN;

ALTER TABLE jobs ADD COLUMN IF NOT EXISTS client_name text;

COMMIT;
