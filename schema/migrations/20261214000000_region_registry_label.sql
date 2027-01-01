-- The region rollups and asset_registry carry a label in the store.
--
-- WHAT THIS IS
-- DESIGN-region-aggregates-label (lane 03, 14-17 Dec), store half. The
-- aggregator now emits one class row per (region, full label), each carrying
-- provenance.label (key and body; the nation value is the rollup form
-- {"rollup": true, "release": [...]} and has no author, and no
-- originator_nation). This file lets the three region tables keep that label,
-- and gives asset_registry the label of its asset's declaration.
--
--   "public"."label_key", "label", "label_declared_under"  on region_fleet_summary,
--       region_top_factors, region_wear_trends and asset_registry, all NULL, no
--       default (no rewrite).
--   "public"."label_stamp_rollup"()  BEFORE INSERT OR UPDATE on the three region
--       tables (trg_label_stamp_rollup).
--       label_key and label both NULL: nation mode, the row is written exactly as
--       before; label_declared_under NULL.
--       label_key 'refused:...' with no label: kept as is, not counted again.
--       Otherwise the claim is verified, in this order, and the first failure
--       gives label_key = 'refused:<reason>', label NULL, label_declared_under
--       NULL and one label_refusal count (counted only when the key changed):
--         1. label_verify(label_key, label)               its own reason
--         2. the nation value is the rollup form          label_not_rollup
--         3. originator_nation is NULL                    rollup_with_originator
--         4. label_nation_matches(body, NULL, releasable_to)
--                                                         label_columns_mismatch
--         5. no dimension the body's own held policy does not declare
--                                                         dimension_undeclared
--         6. releasability_class equals the verified key  class_key_mismatch
--       Success sets label_key and label from the verify result,
--       label_declared_under to the body's policy, and records the label in
--       label_registry.
--   "public"."label_stamp_registry"()  BEFORE INSERT OR UPDATE on asset_registry
--       (trg_label_stamp_registry). With a held policy active the three columns
--       are copied from asset_declaration by asset_id; no declaration, or one with
--       no label_key, gives 'refused:no_label_record'. With no policy active all
--       three are NULL: the registry has no label, as before. Like the
--       correlation stamp it counts nothing in label_refusal.
--   "public"."label_stamp_correlation_follow"()  now also restamps the asset's
--       asset_registry row. The two AFTER triggers of 20261213000000 are unchanged.
--
-- DEVIATION FROM THE DESIGN PAGE
-- The region tables keep their primary key (region_id, releasability_class).
-- In label mode the projector writes the class's lk2 key into
-- releasability_class, so there is no key change and no DELETE, and nation-mode
-- rows keep working unchanged.
--
-- STORED ROWS
-- The file ends with the no-op UPDATE of every asset_registry row, so stored
-- registry rows are stamped once under the policy active at that moment. The
-- region rows are NOT touched: a rollup's label depends on the set of assets
-- when it was produced, so it is never copied after the fact; the next window
-- rebuilds them. The policy activate script restamps asset_registry in its own
-- transaction, after the declarations.
--
-- schema.hcl describes the three region tables. asset_registry is still absent
-- from it (see 20261006010000), so its columns are not described there.
--
-- WHAT STAYS
-- label_key_stamp() and every other trigger. Nothing is dropped. Needs
-- 20261213000000.
--
-- ROLLBACK
-- Drop trg_label_stamp_rollup (three tables) and trg_label_stamp_registry, drop
-- the two new functions, and re-create label_stamp_correlation_follow() from
-- 20261213000000. The columns stay, unused.
--
-- HOW IT IS CHECKED
-- tests/test_region_registry_label_sql.py.
--
-- TRANSACTION, LOCKS AND TIMEOUTS
-- Own BEGIN/COMMIT as the files before it (Atlas applies with --tx-mode none).
-- The columns are nullable with no default (no rewrite). The lock timeout is
-- 5 s for the ALTERs; the restamp rewrites every registry row, so the statement
-- timeout is 10 minutes.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '600s';

ALTER TABLE "public"."region_fleet_summary"
  ADD COLUMN IF NOT EXISTS "label_key" text NULL,
  ADD COLUMN IF NOT EXISTS "label" jsonb NULL,
  ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL;
ALTER TABLE "public"."region_top_factors"
  ADD COLUMN IF NOT EXISTS "label_key" text NULL,
  ADD COLUMN IF NOT EXISTS "label" jsonb NULL,
  ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL;
ALTER TABLE "public"."region_wear_trends"
  ADD COLUMN IF NOT EXISTS "label_key" text NULL,
  ADD COLUMN IF NOT EXISTS "label" jsonb NULL,
  ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL;
ALTER TABLE "public"."asset_registry"
  ADD COLUMN IF NOT EXISTS "label_key" text NULL,
  ADD COLUMN IF NOT EXISTS "label" jsonb NULL,
  ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL;

CREATE OR REPLACE FUNCTION "public"."label_stamp_rollup"()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
DECLARE
  v jsonb;
  decl jsonb;
  stray text;
  v_reason text := NULL;
  v_dim text := '';
BEGIN
  IF NEW.label_key IS NULL AND NEW.label IS NULL THEN
    -- Nation mode: the row is written exactly as before.
    NEW.label_declared_under := NULL;
    RETURN NEW;
  END IF;
  IF NEW.label IS NULL AND NEW.label_key LIKE 'refused:%' THEN
    NEW.label_declared_under := NULL;
    RETURN NEW;
  END IF;

  v := "public"."label_verify"(NEW.label_key, NEW.label);
  IF v ? 'no_key' THEN
    v_reason := v ->> 'no_key';
    v_dim := coalesce(v ->> 'no_key_dimension', '');
  ELSIF (v -> 'label' -> 'dims' -> 'nation' -> 'rollup') IS DISTINCT FROM 'true'::jsonb THEN
    v_reason := 'label_not_rollup';
  ELSIF NEW.originator_nation IS NOT NULL THEN
    v_reason := 'rollup_with_originator';
  ELSIF NOT coalesce("public"."label_nation_matches"(v -> 'label', NULL::text, NEW.releasable_to), false) THEN
    v_reason := 'label_columns_mismatch';
  ELSE
    -- The newest declaration this tier holds of the body's own policy.
    SELECT h.declaration INTO decl
      FROM "public"."label_policy_held" h
     WHERE h.policy_id = v -> 'label' ->> 'policy'
     ORDER BY h.declared_at DESC
     LIMIT 1;
    IF FOUND THEN
      SELECT k INTO stray
        FROM jsonb_object_keys(v -> 'label' -> 'dims') AS k
       WHERE k <> 'nation'
         AND NOT EXISTS (
           SELECT 1
             FROM jsonb_array_elements(
                    CASE WHEN jsonb_typeof(decl -> 'dimensions') = 'array'
                         THEN decl -> 'dimensions' ELSE '[]'::jsonb END) AS d
            WHERE d ->> 'name' = k)
       ORDER BY k COLLATE "C"
       LIMIT 1;
      IF FOUND THEN
        v_reason := 'dimension_undeclared';
        v_dim := stray;
      END IF;
    END IF;
    IF v_reason IS NULL AND NEW.releasability_class IS DISTINCT FROM (v ->> 'label_key') THEN
      v_reason := 'class_key_mismatch';
    END IF;
  END IF;

  IF v_reason IS NULL THEN
    NEW.label_key := v ->> 'label_key';
    NEW.label := v -> 'label';
    NEW.label_declared_under := NEW.label ->> 'policy';
    INSERT INTO "public"."label_registry" ("label_key", "label")
    VALUES (NEW.label_key, NEW.label)
    ON CONFLICT ("label_key") DO NOTHING;
    RETURN NEW;
  END IF;

  NEW.label_key := 'refused:' || v_reason;
  NEW.label := NULL;
  NEW.label_declared_under := NULL;
  IF TG_OP = 'INSERT' OR OLD.label_key IS DISTINCT FROM NEW.label_key THEN
    INSERT INTO "public"."label_refusal" ("table_name", "reason", "dimension", "n")
    VALUES (TG_TABLE_NAME, v_reason, v_dim, 1)
    ON CONFLICT ("table_name", "reason", "dimension")
    DO UPDATE SET "n" = "label_refusal"."n" + 1, "last_at" = now();
  END IF;
  RETURN NEW;
END
$fn$;

COMMENT ON FUNCTION "public"."label_stamp_rollup"()
  IS 'Region rollup stamp: a row with no label is nation mode and unchanged; a labelled class row is verified (key, rollup form, no originator, release matches releasable_to, declared dimensions, class equals key) or refused:<reason>. DESIGN-region-aggregates-label.';

CREATE OR REPLACE FUNCTION "public"."label_stamp_registry"()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
DECLARE
  c_key text;
  c_label jsonb;
  c_under text;
BEGIN
  IF EXISTS (SELECT 1 FROM "public"."label_policy_held" h WHERE h.active) THEN
    SELECT d.label_key, d.label, d.label_declared_under INTO c_key, c_label, c_under
      FROM "public"."asset_declaration" d
     WHERE d.asset_id = NEW.asset_id;
    IF NOT FOUND OR c_key IS NULL THEN
      NEW.label_key := 'refused:no_label_record';
      NEW.label := NULL;
      NEW.label_declared_under := NULL;
    ELSE
      NEW.label_key := c_key;
      NEW.label := c_label;
      NEW.label_declared_under := c_under;
    END IF;
    RETURN NEW;
  END IF;
  -- No policy is active: the registry has no label.
  NEW.label_key := NULL;
  NEW.label := NULL;
  NEW.label_declared_under := NULL;
  RETURN NEW;
END
$fn$;

COMMENT ON FUNCTION "public"."label_stamp_registry"()
  IS 'asset_registry stamp: with a held policy active, the label of the asset_declaration row by asset id, or refused:no_label_record; with none active, no label. DESIGN-region-aggregates-label.';

CREATE OR REPLACE FUNCTION "public"."label_stamp_correlation_follow"()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
BEGIN
  UPDATE "public"."asset_correlation" SET "updated_at" = "updated_at" WHERE "asset_id" = NEW.asset_id;
  UPDATE "public"."asset_registry" SET "asset_id" = "asset_id" WHERE "asset_id" = NEW.asset_id;
  RETURN NULL;
END
$fn$;

COMMENT ON FUNCTION "public"."label_stamp_correlation_follow"()
  IS 'Restamps the correlation row and the asset_registry row of a declaration whose label changed or that just landed.';

DROP TRIGGER IF EXISTS "trg_label_stamp_rollup" ON "public"."region_fleet_summary";
DROP TRIGGER IF EXISTS "trg_label_stamp_rollup" ON "public"."region_top_factors";
DROP TRIGGER IF EXISTS "trg_label_stamp_rollup" ON "public"."region_wear_trends";
DROP TRIGGER IF EXISTS "trg_label_stamp_registry" ON "public"."asset_registry";

CREATE TRIGGER "trg_label_stamp_rollup"
  BEFORE INSERT OR UPDATE ON "public"."region_fleet_summary"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_stamp_rollup"();
CREATE TRIGGER "trg_label_stamp_rollup"
  BEFORE INSERT OR UPDATE ON "public"."region_top_factors"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_stamp_rollup"();
CREATE TRIGGER "trg_label_stamp_rollup"
  BEFORE INSERT OR UPDATE ON "public"."region_wear_trends"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_stamp_rollup"();
CREATE TRIGGER "trg_label_stamp_registry"
  BEFORE INSERT OR UPDATE ON "public"."asset_registry"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_stamp_registry"();

-- Stored registry rows are stamped once, under the policy active at this
-- moment. The region rows are not touched.
UPDATE "public"."asset_registry" SET "asset_id" = "asset_id";

COMMIT;
