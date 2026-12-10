-- failure_episodes_withheld: released_at.
--
-- WHAT THIS IS
-- A withheld close that is later written to failure_episodes (same episode_id,
-- same detected_at) is marked with the time it was seen released. NULL means
-- the close is still withheld, so a withheld count is
-- WHERE released_at IS NULL. Nothing in this migration writes the column.
--
-- Nullable, no default, no index: a metadata-only change that takes its lock
-- briefly. Own transaction with local timeouts, as the migrations around it.
BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';
ALTER TABLE "public"."failure_episodes_withheld" ADD COLUMN "released_at" timestamptz NULL;
COMMIT;
