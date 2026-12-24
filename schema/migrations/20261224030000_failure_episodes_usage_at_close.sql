-- failure_episodes gains the value ADR-0051 section 3 says an episode stores
-- when it closes, beside the one it stored at open:
--
--   usage_at_close   the usage meters read when the episode closed
--
-- It holds the JSON object the failure-episodes record carries under the
-- same name, stored as given. The store does not look inside the object.
-- The column can hold the same three kinds of nothing as usage_at_open (SQL
-- NULL, JSON null, empty object) and they stay distinct; the file
-- 20261224020000_failure_episodes_condition_usage.sql gives the full account.
--
-- The column is nullable with no default, so adding it is a metadata-only
-- change: the table is not rewritten, and rows written before this file read
-- NULL in it. A writer that does not name the column works before and after
-- this file.
--
-- One transaction, since Atlas applies with --tx-mode none (README, "Every
-- migration owns its transaction and timeouts"). lock_timeout fails the file
-- cleanly if the table is held; statement_timeout bounds it. The column
-- uses IF NOT EXISTS, so the file can run again after a partial apply.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE "public"."failure_episodes"
  ADD COLUMN IF NOT EXISTS "usage_at_close" jsonb NULL;

COMMIT;
