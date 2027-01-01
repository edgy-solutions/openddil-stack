-- 20261204000000_asset_declaration_history.sql
-- Ruled 2026-12-02 (DRAFT-DESIGN-first-dimension-slice sections 2.4 and 10.5):
-- an amended asset declaration keeps its replaced records.
--
--   "public"."asset_declaration_history"
--       One row per replaced declaration record, keyed by (asset_id,
--       declared_at): the record as it stood, plus replaced_at. The current
--       record stays in asset_declaration and is not copied here. The
--       projector writes both in one statement. Store-only: not published, no
--       PEP route, no label trigger.
--   "public"."asset_declaration"."amend_reason"   text NULL
--       The reason an amend-dims record gives. NULL for a first declaration.
--   "asset_declaration_source_check", "asset_correlation_source_check"
--       Widened by one value, 'amend-dims'. Every row that passed before
--       passes now.
--
-- Additive: no table, column or row is dropped or changed. Each widened check
-- replaces the one of the same name in this one transaction: DROP CONSTRAINT,
-- ADD ... NOT VALID, then VALIDATE. DROP and ADD take ACCESS EXCLUSIVE on the
-- table and hold it to COMMIT, so the validation scan runs under that lock,
-- not SHARE UPDATE EXCLUSIVE. Both are declaration tables, written once per
-- declaration, not per record, so the scan is short. No session ever sees the
-- table without a check: DDL is transactional, and the new check admits every
-- row the old one did. Splitting the file into two transactions would let a
-- failed VALIDATE leave the file half applied, so the DROP statements carry
-- squawk ignore comment for ban-drop-constraint and the VALIDATE statements for
-- constraint-missing-not-valid. lock_timeout 5 s fails the file cleanly if a
-- table is held; statement_timeout 60 s bounds one validation.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS "public"."asset_declaration_history" (
  "asset_id" text NOT NULL,
  "serial" text NULL,
  "unit" text NOT NULL,
  "originator_nation" text NOT NULL,
  "releasable_to" text[] NOT NULL DEFAULT '{}',
  "baseline_id" text NULL,
  "declared_by" text NOT NULL,
  "declared_at" timestamptz NOT NULL,
  "source" text NOT NULL,
  "edge_id" text NOT NULL,
  "region_id" text NULL,
  "owning_tier" text NOT NULL,
  "dims" jsonb NULL,
  "declared_under" text NULL,
  "amend_reason" text NULL,
  "replaced_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("asset_id", "declared_at"),
  CONSTRAINT "asset_declaration_history_dims_check"
    CHECK ("dims" IS NULL OR (jsonb_typeof("dims") = 'object' AND NOT ("dims" ? 'nation')))
);

COMMENT ON TABLE "public"."asset_declaration_history"
  IS 'Replaced asset declaration records, one row per record, never pruned. The current record is in asset_declaration.';
COMMENT ON COLUMN "public"."asset_declaration_history"."replaced_at"
  IS 'When this tier stored the record that replaced this one.';

ALTER TABLE "public"."asset_declaration"
  ADD COLUMN IF NOT EXISTS "amend_reason" text NULL;
COMMENT ON COLUMN "public"."asset_declaration"."amend_reason"
  IS 'The reason the amend-dims record gave; NULL for a first declaration.';

-- squawk-ignore ban-drop-constraint
ALTER TABLE "public"."asset_declaration" DROP CONSTRAINT IF EXISTS "asset_declaration_source_check";
ALTER TABLE "public"."asset_declaration"
  ADD CONSTRAINT "asset_declaration_source_check"
  CHECK (source IN ('declare', 'expect-confirm', 'amend-dims')) NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."asset_declaration" VALIDATE CONSTRAINT "asset_declaration_source_check";

-- squawk-ignore ban-drop-constraint
ALTER TABLE "public"."asset_correlation" DROP CONSTRAINT IF EXISTS "asset_correlation_source_check";
ALTER TABLE "public"."asset_correlation"
  ADD CONSTRAINT "asset_correlation_source_check"
  CHECK (source IN ('declare', 'expect-confirm', 'amend-dims')) NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."asset_correlation" VALIDATE CONSTRAINT "asset_correlation_source_check";

COMMIT;
