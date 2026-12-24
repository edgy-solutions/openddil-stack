-- telemetry_latest_state gains the two states ADR-0052 asks the projector to
-- store: emitting and launcher_raised, each with the time it was observed.
--
-- Each boolean holds the value last observed. NULL means not observed, and
-- is never read as false. Each _at column holds when that value was
-- observed. Neither state feeds posture_status.
--
-- All four columns are nullable with no default, so adding them is a
-- metadata-only change: the table is not rewritten, and rows written before
-- this file read NULL in all four.
--
-- One transaction, since Atlas applies with --tx-mode none (README, "Every
-- migration owns its transaction and timeouts"). lock_timeout fails the file
-- cleanly if the table is held; statement_timeout bounds it. Every column
-- uses IF NOT EXISTS, so the file can run again after a partial apply.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE "public"."telemetry_latest_state"
  ADD COLUMN IF NOT EXISTS "emitting" boolean NULL,
  ADD COLUMN IF NOT EXISTS "emitting_at" timestamptz NULL,
  ADD COLUMN IF NOT EXISTS "launcher_raised" boolean NULL,
  ADD COLUMN IF NOT EXISTS "launcher_raised_at" timestamptz NULL;

COMMIT;
