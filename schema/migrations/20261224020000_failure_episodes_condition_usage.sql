-- failure_episodes gains the two things ADR-0051 section 2 says an episode
-- freezes when it opens, beside baseline_id and mod_compliance:
--
--   condition_ref   the asset's telemetry window and latest posture, power
--                   and health, copied when the episode opened
--   usage_at_open   the usage meters read at the episode's detected_at
--
-- Each holds the JSON object the failure-episodes record carries under the
-- same name, stored as given. The store does not look inside either object,
-- so a column can hold three kinds of nothing, and they stay distinct:
--
--   SQL NULL       a missing value: the record carried no such key, and
--                  nothing was frozen for that episode.
--   JSON null      a stored value, not a missing one: IS NULL is false for
--                  it and jsonb_typeof gives 'null'.
--   empty object   a stored object with no members. Never read as NULL.
--
-- The projector writes SQL NULL for a record without the key. For a record
-- whose key is present with the value null it writes neither: it refuses the
-- record, so no row reaches this table. A JSON null here came from another
-- writer. A reader that asks "was anything frozen" with IS NOT NULL counts
-- a JSON null as frozen; jsonb_typeof(...) = 'object' does not.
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
