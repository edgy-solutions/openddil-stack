-- link_status gains the link view columns, beside the existing ones.
--
-- Every existing column and constraint stays: link_state keeps its legacy
-- meaning for the consumers that read it today. The new columns carry the
-- parent's decision (state and reason), what it was decided from, and the
-- thresholds used. state and the columns after it may be NULL, so a row
-- written by an older receiver stays valid.
--
-- One transaction, since Atlas applies with --tx-mode none. lock_timeout
-- fails the file cleanly if the table is held; statement_timeout bounds it
-- (squawk: require-lock-timeout, require-statement-timeout). Every statement
-- can run again after a partial apply (prefer-robust-stmts): columns use
-- IF NOT EXISTS, and each check is added only when absent, NOT VALID and then
-- validated (constraint-missing-not-valid). The table holds one row per link,
-- so the validation is instant.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE "public"."link_status"
  ADD COLUMN IF NOT EXISTS "parent_id" text NULL,
  ADD COLUMN IF NOT EXISTS "bearer" text NOT NULL DEFAULT 'default',
  ADD COLUMN IF NOT EXISTS "vantage" text NOT NULL DEFAULT 'parent',
  ADD COLUMN IF NOT EXISTS "state" text NULL,
  ADD COLUMN IF NOT EXISTS "reason" text NULL,
  ADD COLUMN IF NOT EXISTS "last_heard_at" timestamptz NULL,
  -- squawk reads -1 as an expression; it is a constant, so there is no rewrite.
  ADD COLUMN IF NOT EXISTS "backlog" bigint NOT NULL DEFAULT -1, -- squawk-ignore adding-field-with-default
  ADD COLUMN IF NOT EXISTS "loss_ratio" double precision NULL,
  ADD COLUMN IF NOT EXISTS "throughput_bps" double precision NULL,
  ADD COLUMN IF NOT EXISTS "decided_at" timestamptz NULL,
  ADD COLUMN IF NOT EXISTS "imposed" jsonb NOT NULL DEFAULT '[]'::jsonb,
  ADD COLUMN IF NOT EXISTS "thresholds" jsonb NULL;

DO $checks$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'link_status_vantage_check' AND conrelid = 'public.link_status'::regclass) THEN
    ALTER TABLE "public"."link_status" ADD CONSTRAINT "link_status_vantage_check" CHECK (vantage IN ('parent', 'child')) NOT VALID;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'link_status_state_check' AND conrelid = 'public.link_status'::regclass) THEN
    ALTER TABLE "public"."link_status" ADD CONSTRAINT "link_status_state_check" CHECK (state IN ('unknown', 'up', 'idle', 'degraded', 'down')) NOT VALID;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'link_status_reason_check' AND conrelid = 'public.link_status'::regclass) THEN
    ALTER TABLE "public"."link_status" ADD CONSTRAINT "link_status_reason_check" CHECK (reason IN ('unheard', 'silent', 'lagging', 'lossy', 'warm-up', 'restoring')) NOT VALID;
  END IF;
END
$checks$;

ALTER TABLE "public"."link_status" VALIDATE CONSTRAINT "link_status_vantage_check";
ALTER TABLE "public"."link_status" VALIDATE CONSTRAINT "link_status_state_check";
ALTER TABLE "public"."link_status" VALIDATE CONSTRAINT "link_status_reason_check";

COMMIT;
