-- 20261223000000_asset_declaration_authority.sql
-- A declaration record on the asset-declarations topic may carry an optional
-- member "authority": a JSON object that maps a dimension key to "holder" or
-- "central", who had the authority to widen that dimension. It is present only
-- when a dimension was widened.
--
--   "public"."asset_declaration"."authority"          jsonb NULL
--   "public"."asset_declaration_history"."authority"  jsonb NULL
--       The history copies the column with the rest of the record.
--   "asset_declaration_authority_check", "asset_declaration_history_authority_check"
--       "authority" IS NULL OR jsonb_typeof("authority") = 'object'.
--
-- Additive: no table, column or row is dropped or changed; rows that exist
-- stay NULL. ADD COLUMN with no default is a catalog change. Each check is
-- added NOT VALID, then validated. ADD CONSTRAINT takes ACCESS EXCLUSIVE on
-- the table and holds it to COMMIT, so the validation scan runs under that
-- lock, not SHARE UPDATE EXCLUSIVE. Both are declaration tables, written once
-- per declaration, not per record, so the scan is short, and every existing
-- row is NULL. The DROP IF EXISTS lets the file run twice and removes nothing
-- on a first run; the DROP statements carry squawk-ignore for
-- ban-drop-constraint and the VALIDATE statements for
-- constraint-missing-not-valid. lock_timeout 5 s fails the file cleanly if a
-- table is held; statement_timeout 60 s bounds one validation.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

ALTER TABLE "public"."asset_declaration"
  ADD COLUMN IF NOT EXISTS "authority" jsonb NULL;
COMMENT ON COLUMN "public"."asset_declaration"."authority"
  IS 'Per dimension key, who had the authority to widen it: "holder" or "central". NULL when nothing was widened.';
-- squawk-ignore ban-drop-constraint
ALTER TABLE "public"."asset_declaration" DROP CONSTRAINT IF EXISTS "asset_declaration_authority_check";
ALTER TABLE "public"."asset_declaration"
  ADD CONSTRAINT "asset_declaration_authority_check"
  CHECK ("authority" IS NULL OR jsonb_typeof("authority") = 'object') NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."asset_declaration" VALIDATE CONSTRAINT "asset_declaration_authority_check";

ALTER TABLE "public"."asset_declaration_history"
  ADD COLUMN IF NOT EXISTS "authority" jsonb NULL;
COMMENT ON COLUMN "public"."asset_declaration_history"."authority"
  IS 'Per dimension key, who had the authority to widen it: "holder" or "central". NULL when nothing was widened.';
-- squawk-ignore ban-drop-constraint
ALTER TABLE "public"."asset_declaration_history" DROP CONSTRAINT IF EXISTS "asset_declaration_history_authority_check";
ALTER TABLE "public"."asset_declaration_history"
  ADD CONSTRAINT "asset_declaration_history_authority_check"
  CHECK ("authority" IS NULL OR jsonb_typeof("authority") = 'object') NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."asset_declaration_history" VALIDATE CONSTRAINT "asset_declaration_history_authority_check";

COMMIT;
