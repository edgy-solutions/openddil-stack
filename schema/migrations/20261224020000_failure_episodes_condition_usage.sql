-- failure_episodes gains the two things ADR-0051 section 2 says an episode
-- freezes when it opens, beside baseline_id and mod_compliance:
--
--   condition_ref   the asset's telemetry window and latest posture, power
--                   and health, copied when the episode opened
--   usage_at_open   the usage meters read at the episode's detected_at
--
-- Each holds the JSON object the failure-episodes record carries under the
-- same name, stored as given. NULL means the record carried no such key:
-- nothing was frozen for that episode. NULL is never read as an empty object.
-- The store does not look inside either object.
--
-- Both columns are nullable with no default, so adding them is a
-- metadata-only change: the table is not rewritten, and rows written before
-- this file read NULL in both. A writer that names neither column works
-- before and after this file.
--
-- One transaction, since Atlas applies with --tx-mode none (README, "Every
-- migration owns its transaction and timeouts"). lock_timeout fails the file
-- cleanly if the table is held; statement_timeout bounds it. Each column
-- uses IF NOT EXISTS, so the file can run again after a partial apply.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE "public"."failure_episodes"
  ADD COLUMN IF NOT EXISTS "condition_ref" jsonb NULL,
  ADD COLUMN IF NOT EXISTS "usage_at_open" jsonb NULL;

COMMIT;
