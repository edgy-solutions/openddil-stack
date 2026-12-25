-- The store's table for the region withheld tally.
--
-- WHAT THIS IS
-- A composable region rollup splits its contributors into classes by label. A
-- contributor that forms no class is left out of every class row and counted
-- in a tally of its own, so the rollup never hides that it is missing a
-- contributor. This file adds the table that keeps that tally: one row per
-- (region, rollup), the count of left-out contributors by reason, their total
-- and the instant the aggregator counted. It is the store half of the
-- RegionWithheldTally message (openddil.regional.v1).
--
-- WHAT IT HOLDS
-- Counts by reason and nothing else about a contributor: no asset id, no
-- label, no nation, no factor, no severity, and no provenance column: the
-- message's provenance is not stored.
--
-- WHO MAY READ IT
-- The tally is meant for a rollup's owner only. Nothing in this repository
-- keeps that. The table is in no publication, and it has no grant, no policy
-- and no label, so any role that can read the schema can read it. It joins a
-- publication only together with a rule in code that keeps the read to the
-- owner, and a test of that rule.
--
-- WHO KEEPS WHICH RULE
-- The store keeps these, as CHECK constraints: region_id is not empty; rollup
-- is one of fleet_summary, top_factors, wear_trends; withheld_by_reason is a
-- JSON object of whole, non-negative numbers whose sum equals withheld_total;
-- withheld_total is between 0 and 4294967295 (the message's counts are 32-bit
-- unsigned, and every count is a part of the total, so this bounds each count
-- too); every reason name is one lower-case letter followed by up to 63
-- lower-case letters, digits or underscores (64 characters at most). A row that names no total or no time is refused (no default
-- on either).
-- The writer keeps the rest: a reason name is a fixed word written in code
-- and never built from data (the store checks the shape of a name, not where
-- it came from), a reason with a count of 0 is left out of the map, and a
-- reader refuses a tally whose message key and value disagree. The set of
-- reason names is open, so the store does not list them.
--
-- WHAT STAYS
-- Nothing is changed or dropped. The three region rollup tables are untouched.
-- The table is not in the electric publication: see electric/electrify.sql.
-- It uses no table, column or function that another migration adds.
--
-- ROLLBACK
-- DROP TABLE "public"."region_withheld_tally"; then DROP FUNCTION
-- "public"."region_withheld_tally_sum"(jsonb); then DROP FUNCTION
-- "public"."region_withheld_tally_names_ok"(jsonb).
--
-- HOW IT IS CHECKED
-- tests/test_region_withheld_tally_sql.py.
--
-- TRANSACTION, LOCKS AND TIMEOUTS
-- Own BEGIN/COMMIT as the files before it (Atlas applies with --tx-mode none).
-- A new function and a new table take no lock on an existing one.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- The sum of a map of whole, non-negative numbers; NULL for anything else.
CREATE FUNCTION "public"."region_withheld_tally_sum"(m jsonb)
RETURNS bigint
LANGUAGE sql
IMMUTABLE
AS $fn$
  SELECT CASE
    WHEN jsonb_typeof(m) IS DISTINCT FROM 'object' THEN NULL
    WHEN EXISTS (
      SELECT 1 FROM jsonb_each(m) AS e
      WHERE CASE WHEN jsonb_typeof(e.value) <> 'number' THEN true
                 ELSE (e.value)::numeric < 0 OR (e.value)::numeric <> trunc((e.value)::numeric)
            END
    ) THEN NULL
    ELSE (
      SELECT CASE WHEN t <= 9223372036854775807 THEN t::bigint END
      FROM (SELECT coalesce(sum((e.value)::numeric), 0) AS t FROM jsonb_each(m) AS e) AS s
    )
  END
$fn$;

COMMENT ON FUNCTION "public"."region_withheld_tally_sum"(jsonb)
  IS 'Sum of a JSON object of whole, non-negative numbers (0 for {}); NULL when m is not an object or any value is not such a number. Keeps the withheld_total rule of region_withheld_tally.';

-- True when every key of a JSON object is one lower-case letter followed by up
-- to 63 lower-case letters, digits or underscores (and so is not empty). It answers true for a value that is not an
-- object on purpose: the total check is the one that refuses that, so each
-- constraint keeps one rule. The store checks the shape and the length; it
-- cannot check that a name was not built from data, which stays with the writer
-- and its tests.
CREATE FUNCTION "public"."region_withheld_tally_names_ok"(m jsonb)
RETURNS boolean LANGUAGE sql IMMUTABLE AS $fn$
  SELECT CASE
    WHEN jsonb_typeof(m) IS DISTINCT FROM 'object' THEN true
    ELSE NOT EXISTS (SELECT 1 FROM jsonb_object_keys(m) AS k WHERE k COLLATE "C" !~ '^[a-z][a-z0-9_]{0,63}$')
  END
$fn$;

COMMENT ON FUNCTION "public"."region_withheld_tally_names_ok"(jsonb)
  IS 'True when every key of a JSON object is one lower-case letter followed by up to 63 of a-z, 0-9 and underscore, or when m is not an object (the total check refuses that). Keeps the reason-name rule of region_withheld_tally.';

CREATE TABLE "public"."region_withheld_tally" (
  "region_id" text NOT NULL,
  "rollup" text NOT NULL,
  "withheld_by_reason" jsonb NOT NULL DEFAULT '{}',
  "withheld_total" bigint NOT NULL,
  "observed_at" timestamptz NOT NULL,
  "updated_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("region_id", "rollup"),
  CONSTRAINT "region_withheld_tally_region_id_check" CHECK ("region_id" <> ''),
  CONSTRAINT "region_withheld_tally_rollup_check"
    CHECK ("rollup" IN ('fleet_summary', 'top_factors', 'wear_trends')),
  CONSTRAINT "region_withheld_tally_total_check"
    CHECK ("public"."region_withheld_tally_sum"("withheld_by_reason") IS NOT NULL
           AND "public"."region_withheld_tally_sum"("withheld_by_reason") = "withheld_total"),
  -- A count is 32-bit unsigned in the message. Every count is a part of the
  -- total, so bounding the total bounds each count too.
  CONSTRAINT "region_withheld_tally_total_width_check"
    CHECK ("withheld_total" BETWEEN 0 AND 4294967295),
  CONSTRAINT "region_withheld_tally_reason_name_check"
    CHECK ("public"."region_withheld_tally_names_ok"("withheld_by_reason"))
);

COMMENT ON TABLE "public"."region_withheld_tally"
  IS 'Contributors a region rollup left out of every class row, counted by reason. One row per (region, rollup). Counts only: no asset id, label, nation, factor or severity. Meant for a rollup''s owner only; no rule here keeps that, so it is in no publication.';
COMMENT ON COLUMN "public"."region_withheld_tally"."region_id" IS 'The region. Never empty; may hold any character, including "|".';
COMMENT ON COLUMN "public"."region_withheld_tally"."rollup" IS 'The rollup: fleet_summary, top_factors or wear_trends.';
COMMENT ON COLUMN "public"."region_withheld_tally"."withheld_by_reason" IS 'Reason name to count, whole numbers. A name is one lower-case letter followed by up to 63 lower-case letters, digits or underscores; the set of names is open.';
COMMENT ON COLUMN "public"."region_withheld_tally"."withheld_total" IS 'The sum of withheld_by_reason, from 0 to 4294967295 (a count is 32-bit unsigned, and each count is a part of the total). Equality and width are CHECKs; no default.';
COMMENT ON COLUMN "public"."region_withheld_tally"."observed_at" IS 'When the aggregator counted. No default: a tally with no time is refused.';
COMMENT ON COLUMN "public"."region_withheld_tally"."updated_at" IS 'When the row was last written.';

COMMIT;
