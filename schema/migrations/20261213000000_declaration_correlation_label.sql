-- asset_declaration and asset_correlation carry the asset's full label.
--
-- WHAT THIS IS
-- DESIGN-declarations-and-correlations-label (lane 03, 14-17 Dec). A declaration
-- says who holds an asset, where it sits and what it is, so it is exactly as
-- sensitive as the asset: its label is the label the ingest stamp makes from the
-- same nation and dims under the same active policy. A correlation row (serial
-- to asset) names the asset and takes the same label.
--
--   "public"."label_declared_under"  text NULL on both tables: the id of the
--       policy that was active when the row was stamped. NULL when none was.
--   "public"."label_stamp_declaration"()  replaces trg_label_key_stamp on
--       asset_declaration only.
--       Active policy held: label_compile(active body, dims, NULL) where dims is
--       the ingest stamp's own shape (openddil_labels.stamp.declared_from_row):
--       {nation: {author: originator_nation, release: releasable_to or []}}
--       plus the row's dims. A key sets label_key, label and label_declared_under.
--       A no_key sets label_key = 'refused:<reason>', label NULL, the policy id
--       in label_declared_under. The gateway admits a refused row to no one only
--       with its label-key filter on (OPENDDIL_LABEL_KEY_FILTER): no label is
--       registered under a refused: key. With that filter off, the gateway
--       filters this table by originator_nation and releasable_to, which the
--       refusal leaves as written, so the row is served as it would be unrefused
--       (see WHO A HELD ROW IS HIDDEN FROM). The refusal is counted in
--       label_refusal once, when it first appears.
--       No policy active: the body of label_key_stamp() of 20261203000000,
--       copied unchanged below the held branch; label_declared_under NULL.
--       life is NULL: a declaration row carries no life.
--       The store checks vocabulary itself because label_compile checks format
--       only (20261117000000); the Python stamp validates first, and so must
--       the store, or a value outside the vocabulary would get a key.
--   "public"."label_stamp_correlation"()  replaces trg_label_key_stamp on
--       asset_correlation only. Active policy held: label_key, label and
--       label_declared_under are copied from asset_declaration by asset_id. No
--       declaration row, or one with no label_key: label_key =
--       'refused:no_label_record', label NULL. It never falls back to lk1 while
--       a policy is held. No policy active: label_key_stamp() as above.
--   trg_label_stamp_correlation_follow (AFTER INSERT, and AFTER UPDATE when the
--       label columns change) on asset_declaration: restamps that asset's
--       correlation row, so a correlation that landed before its declaration
--       is restamped when the declaration lands, and correlations follow every
--       declaration restamp. The correlation trigger reads asset_declaration
--       and writes nothing there, so there is no loop. It is two triggers
--       because an UPDATE OF column list is tested against the columns the
--       UPDATE names, and a no-op restamp names none of them.
--
-- DEVIATION FROM THE DESIGN PAGE
-- The correlation hold-back is done in the store, not in the projector: a
-- correlation with no declaration is stamped refused:no_label_record and is
-- restamped when its declaration lands, so no projector change is needed.
--
-- WHO A HELD ROW IS HIDDEN FROM
-- The hold hides a declaration or correlation row only with the gateway's
-- label-key filter on. It sets label_key and label; it leaves originator_nation
-- and releasable_to as the writer gave them. With the filter off, the gateway
-- filters both tables by those two columns, so a held row is served to its
-- nation and to the nations it is released to, like any other row. Activating
-- a held policy therefore needs the filter on (ruled 31 December). Readers that
-- go round the gateway's row filter, and database roles, see every row.
--
-- STORED ROWS
-- The file ends with the no-op UPDATE of every declaration row. Rows stored
-- before this migration are stamped once, under the policy active at the time
-- it runs (none, or the one an operator has activated). Activation later
-- restamps them under the new policy in the activation's own transaction
-- (the label policy declare script, its activate step). Correlations follow through the AFTER
-- trigger.
--
-- WHAT STAYS
-- label_key_stamp() and every other table's trigger. Nothing is dropped but the
-- two trg_label_key_stamp triggers named above. Needs 20261203000000.
--
-- ROLLBACK
-- Drop the three new triggers, re-create trg_label_key_stamp on the two tables
-- from label_key_stamp(), drop the two functions. The columns stay, unused.
--
-- HOW IT IS CHECKED
-- tests/test_declaration_correlation_label_sql.py.
--
-- TRANSACTION, LOCKS AND TIMEOUTS
-- Own BEGIN/COMMIT as the files before it (Atlas applies with --tx-mode none).
-- The columns are nullable with no default (no rewrite). The lock timeout is
-- 5 s for the ALTERs; the restamp rewrites every declaration row, so the
-- statement timeout is 10 minutes.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '600s';

ALTER TABLE "public"."asset_declaration"
  ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL;
ALTER TABLE "public"."asset_correlation"
  ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL;

CREATE OR REPLACE FUNCTION "public"."label_stamp_declaration"()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
DECLARE
  h_policy_id text;
  h_decl jsonb;
  h_dims jsonb;
  h_res jsonb;
  h_reason text;
  h_dim text;
  h_d jsonb;
  h_v jsonb;
  h_vals jsonb;
  h_bad jsonb;
  use_body boolean;
  v jsonb;
  decl jsonb;
  stray text;
  v_reason text := NULL;
  v_dim text := '';
BEGIN
  SELECT h.policy_id, h.declaration INTO h_policy_id, h_decl
    FROM "public"."label_policy_held" h
   WHERE h.active
   LIMIT 1;
  IF FOUND THEN
    -- The ingest stamp's shape: nation first, then the row's own dims.
    h_dims := jsonb_build_object(
      'nation', jsonb_build_object(
        'author', NEW.originator_nation,
        'release', to_jsonb(coalesce(NEW.releasable_to, ARRAY[]::text[]))));
    IF NEW.dims IS NOT NULL THEN
      IF jsonb_typeof(NEW.dims) IS DISTINCT FROM 'object' THEN
        h_res := "public"."lk2_no_key"('dims_malformed', NULL);
      ELSIF NEW.dims ? 'nation' THEN
        h_res := "public"."lk2_no_key"('dimension_undeclared', 'nation');
      ELSE
        h_dims := h_dims || NEW.dims;
      END IF;
    END IF;
    -- Vocabulary, in the declaration's dimension order (admission._validate):
    -- label_compile checks format only, so the first value outside a
    -- dimension's vocabulary is refused here. Other shape faults are left to
    -- label_compile.
    IF h_res IS NULL THEN
      FOR h_d IN
        SELECT t.d FROM jsonb_array_elements(
                 CASE WHEN jsonb_typeof(h_decl -> 'dimensions') = 'array'
                      THEN h_decl -> 'dimensions' ELSE '[]'::jsonb END) WITH ORDINALITY AS t(d, o)
         ORDER BY t.o
      LOOP
        h_v := h_dims -> (h_d ->> 'name');
        h_vals := NULL;
        IF h_v IS NULL OR jsonb_typeof(h_d -> 'vocabulary') IS DISTINCT FROM 'array' THEN
          CONTINUE;
        ELSIF h_d ->> 'type' = 'hierarchical' THEN
          h_vals := jsonb_build_array(h_v);
        ELSIF h_d -> 'has_author' = 'true'::jsonb THEN
          IF jsonb_typeof(h_v) = 'object' THEN
            h_vals := jsonb_build_array(h_v -> 'author')
              || CASE WHEN jsonb_typeof(h_v -> 'release') = 'array' THEN h_v -> 'release' ELSE '[]'::jsonb END;
          END IF;
        ELSIF jsonb_typeof(h_v) = 'array' THEN
          h_vals := h_v;
        END IF;
        IF h_vals IS NOT NULL THEN
          SELECT x.e INTO h_bad
            FROM jsonb_array_elements(h_vals) WITH ORDINALITY AS x(e, o)
           WHERE jsonb_typeof(x.e) = 'string' AND NOT (h_d -> 'vocabulary') @> jsonb_build_array(x.e)
           ORDER BY x.o LIMIT 1;
          IF FOUND THEN
            h_res := "public"."lk2_no_key"('value_out_of_vocabulary', h_d ->> 'name');
            EXIT;
          END IF;
        END IF;
      END LOOP;
    END IF;
    IF h_res IS NULL THEN
      h_res := "public"."label_compile"(h_decl, h_dims, NULL::jsonb);
    END IF;
    IF h_res ? 'no_key' THEN
      h_reason := h_res ->> 'no_key';
      h_dim := coalesce(h_res ->> 'no_key_dimension', '');
      NEW.label_key := 'refused:' || h_reason;
      NEW.label := NULL;
      NEW.label_declared_under := h_policy_id;
      IF TG_OP = 'INSERT' OR OLD.label_key IS DISTINCT FROM NEW.label_key THEN
        INSERT INTO "public"."label_refusal" ("table_name", "reason", "dimension", "n")
        VALUES (TG_TABLE_NAME, h_reason, h_dim, 1)
        ON CONFLICT ("table_name", "reason", "dimension")
        DO UPDATE SET "n" = "label_refusal"."n" + 1, "last_at" = now();
      END IF;
    ELSE
      NEW.label_key := h_res ->> 'label_key';
      NEW.label := h_res -> 'label';
      NEW.label_declared_under := h_policy_id;
      INSERT INTO "public"."label_registry" ("label_key", "label")
      VALUES (NEW.label_key, NEW.label)
      ON CONFLICT ("label_key") DO NOTHING;
    END IF;
    RETURN NEW;
  END IF;
  -- No policy is active: label_key_stamp() of 20261203000000, unchanged.
  NEW.label_declared_under := NULL;
  IF TG_OP = 'INSERT' THEN
    IF NEW.label IS NULL AND NEW.label_key LIKE 'refused:%' THEN
      RETURN NEW;
    END IF;
    use_body := NEW.label IS NOT NULL;
  ELSIF NEW.label IS NOT DISTINCT FROM OLD.label AND NEW.label_key IS NOT DISTINCT FROM OLD.label_key THEN
    IF OLD.label_key LIKE 'refused:%' THEN
      RETURN NEW;
    END IF;
    IF NEW.originator_nation IS NOT DISTINCT FROM OLD.originator_nation
       AND NEW.releasable_to IS NOT DISTINCT FROM OLD.releasable_to
       AND OLD.label IS NOT NULL AND OLD.label_key IS NOT NULL THEN
      RETURN NEW;
    END IF;
    -- Nation moved under a stored lk2 body: re-verify that body, never
    -- re-key it from the columns (that would drop its other dimensions).
    use_body := coalesce(OLD.label_key LIKE 'lk2:%', false);
  ELSIF NEW.label IS NULL AND NEW.label_key LIKE 'refused:%' THEN
    RETURN NEW;
  ELSE
    use_body := NEW.label IS NOT NULL;
  END IF;

  IF NOT use_body THEN
    -- No declaration is read: a row with no body is the nation-only policy's,
    -- whichever policy is active.
    NEW.label_key := "public"."label_key_of"(NEW.originator_nation, NEW.releasable_to);
    IF NEW.label_key IS NULL THEN
      NEW.label := NULL;
    ELSE
      NEW.label := "public"."label_body_of"(NEW.originator_nation, NEW.releasable_to);
      INSERT INTO "public"."label_registry" ("label_key", "label")
      VALUES (NEW.label_key, NEW.label)
      ON CONFLICT ("label_key") DO NOTHING;
    END IF;
    RETURN NEW;
  ELSE
    v := "public"."label_verify"(NEW.label_key, NEW.label);
    IF v ? 'no_key' THEN
      v_reason := v ->> 'no_key';
      v_dim := coalesce(v ->> 'no_key_dimension', '');
    ELSIF NOT coalesce("public"."label_nation_matches"(v -> 'label', NEW.originator_nation, NEW.releasable_to), false) THEN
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
    END IF;
    IF v_reason IS NULL THEN
      NEW.label_key := v ->> 'label_key';
      NEW.label := v -> 'label';
      INSERT INTO "public"."label_registry" ("label_key", "label")
      VALUES (NEW.label_key, NEW.label)
      ON CONFLICT ("label_key") DO NOTHING;
      RETURN NEW;
    END IF;
  END IF;

  NEW.label_key := 'refused:' || v_reason;
  NEW.label := NULL;
  INSERT INTO "public"."label_refusal" ("table_name", "reason", "dimension", "n")
  VALUES (TG_TABLE_NAME, v_reason, coalesce(v_dim, ''), 1)
  ON CONFLICT ("table_name", "reason", "dimension")
  DO UPDATE SET "n" = "label_refusal"."n" + 1, "last_at" = now();
  RETURN NEW;
END
$fn$;

COMMENT ON FUNCTION "public"."label_stamp_declaration"()
  IS 'asset_declaration stamp: with a held policy active, label_compile of the nation and dims; refused:<reason> on no_key; with none active, label_key_stamp behaviour. DESIGN-declarations-and-correlations-label.';

CREATE OR REPLACE FUNCTION "public"."label_stamp_correlation"()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
DECLARE
  c_key text;
  c_label jsonb;
  c_under text;
  use_body boolean;
  v jsonb;
  decl jsonb;
  stray text;
  v_reason text := NULL;
  v_dim text := '';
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
  -- No policy is active: label_key_stamp() of 20261203000000, unchanged.
  NEW.label_declared_under := NULL;
  IF TG_OP = 'INSERT' THEN
    IF NEW.label IS NULL AND NEW.label_key LIKE 'refused:%' THEN
      RETURN NEW;
    END IF;
    use_body := NEW.label IS NOT NULL;
  ELSIF NEW.label IS NOT DISTINCT FROM OLD.label AND NEW.label_key IS NOT DISTINCT FROM OLD.label_key THEN
    IF OLD.label_key LIKE 'refused:%' THEN
      RETURN NEW;
    END IF;
    IF NEW.originator_nation IS NOT DISTINCT FROM OLD.originator_nation
       AND NEW.releasable_to IS NOT DISTINCT FROM OLD.releasable_to
       AND OLD.label IS NOT NULL AND OLD.label_key IS NOT NULL THEN
      RETURN NEW;
    END IF;
    -- Nation moved under a stored lk2 body: re-verify that body, never
    -- re-key it from the columns (that would drop its other dimensions).
    use_body := coalesce(OLD.label_key LIKE 'lk2:%', false);
  ELSIF NEW.label IS NULL AND NEW.label_key LIKE 'refused:%' THEN
    RETURN NEW;
  ELSE
    use_body := NEW.label IS NOT NULL;
  END IF;

  IF NOT use_body THEN
    -- No declaration is read: a row with no body is the nation-only policy's,
    -- whichever policy is active.
    NEW.label_key := "public"."label_key_of"(NEW.originator_nation, NEW.releasable_to);
    IF NEW.label_key IS NULL THEN
      NEW.label := NULL;
    ELSE
      NEW.label := "public"."label_body_of"(NEW.originator_nation, NEW.releasable_to);
      INSERT INTO "public"."label_registry" ("label_key", "label")
      VALUES (NEW.label_key, NEW.label)
      ON CONFLICT ("label_key") DO NOTHING;
    END IF;
    RETURN NEW;
  ELSE
    v := "public"."label_verify"(NEW.label_key, NEW.label);
    IF v ? 'no_key' THEN
      v_reason := v ->> 'no_key';
      v_dim := coalesce(v ->> 'no_key_dimension', '');
    ELSIF NOT coalesce("public"."label_nation_matches"(v -> 'label', NEW.originator_nation, NEW.releasable_to), false) THEN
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
    END IF;
    IF v_reason IS NULL THEN
      NEW.label_key := v ->> 'label_key';
      NEW.label := v -> 'label';
      INSERT INTO "public"."label_registry" ("label_key", "label")
      VALUES (NEW.label_key, NEW.label)
      ON CONFLICT ("label_key") DO NOTHING;
      RETURN NEW;
    END IF;
  END IF;

  NEW.label_key := 'refused:' || v_reason;
  NEW.label := NULL;
  INSERT INTO "public"."label_refusal" ("table_name", "reason", "dimension", "n")
  VALUES (TG_TABLE_NAME, v_reason, coalesce(v_dim, ''), 1)
  ON CONFLICT ("table_name", "reason", "dimension")
  DO UPDATE SET "n" = "label_refusal"."n" + 1, "last_at" = now();
  RETURN NEW;
END
$fn$;

COMMENT ON FUNCTION "public"."label_stamp_correlation"()
  IS 'asset_correlation stamp: with a held policy active, the label of the asset_declaration row by asset id, or refused:no_label_record; with none active, label_key_stamp behaviour. DESIGN-declarations-and-correlations-label.';

CREATE OR REPLACE FUNCTION "public"."label_stamp_correlation_follow"()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
BEGIN
  UPDATE "public"."asset_correlation" SET "updated_at" = "updated_at" WHERE "asset_id" = NEW.asset_id;
  RETURN NULL;
END
$fn$;

COMMENT ON FUNCTION "public"."label_stamp_correlation_follow"()
  IS 'Restamps the correlation row of a declaration whose label changed or that just landed.';

DROP TRIGGER IF EXISTS "trg_label_key_stamp" ON "public"."asset_declaration";
DROP TRIGGER IF EXISTS "trg_label_key_stamp" ON "public"."asset_correlation";
DROP TRIGGER IF EXISTS "trg_label_stamp_declaration" ON "public"."asset_declaration";
DROP TRIGGER IF EXISTS "trg_label_stamp_correlation" ON "public"."asset_correlation";
DROP TRIGGER IF EXISTS "trg_label_stamp_correlation_follow_ins" ON "public"."asset_declaration";
DROP TRIGGER IF EXISTS "trg_label_stamp_correlation_follow_upd" ON "public"."asset_declaration";

CREATE TRIGGER "trg_label_stamp_declaration"
  BEFORE INSERT OR UPDATE ON "public"."asset_declaration"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_stamp_declaration"();
CREATE TRIGGER "trg_label_stamp_correlation"
  BEFORE INSERT OR UPDATE ON "public"."asset_correlation"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_stamp_correlation"();
CREATE TRIGGER "trg_label_stamp_correlation_follow_ins"
  AFTER INSERT ON "public"."asset_declaration"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_stamp_correlation_follow"();
CREATE TRIGGER "trg_label_stamp_correlation_follow_upd"
  AFTER UPDATE ON "public"."asset_declaration"
  FOR EACH ROW
  WHEN (OLD."label_key" IS DISTINCT FROM NEW."label_key"
        OR OLD."label" IS DISTINCT FROM NEW."label"
        OR OLD."label_declared_under" IS DISTINCT FROM NEW."label_declared_under")
  EXECUTE FUNCTION "public"."label_stamp_correlation_follow"();

-- Stored rows are stamped once, under the policy active at this moment; the
-- correlations follow through the AFTER trigger.
UPDATE "public"."asset_declaration" SET "updated_at" = "updated_at";

COMMIT;
