-- label body verification, the store half of the first dimension slice:
-- label_verify, label_nation_matches, a counted refusal table, the declaration
-- columns, and a replacement label_key_stamp.
--
-- WHAT THIS IS
-- DRAFT-DESIGN-first-dimension-slice sections 2.2, 3.5 and 4.6 (ADR-0055
-- governs where the draft is silent). A row that arrives with a label body is
-- verified from the body alone; a row with no body is keyed from its columns,
-- as in 20261121000000.
--
--   "public"."asset_declaration"."dims"            jsonb NULL
--   "public"."asset_declaration"."declared_under"  text NULL
--       Section 2.2. dims holds every declared dimension except nation; an
--       absent key means nothing was declared and is never read as [].
--       declared_under is the policy id the door checked dims against. Nothing
--       in this migration writes either column.
--   "public"."label_policy"."declaration"          jsonb NULL
--       The tier's copy of its policy's declaration, in the shape label_compile
--       takes (policy_id, dimensions[] of name, type, vocabulary, has_author).
--       NULL keeps every behaviour of 20261121000000. This is additive: it is
--       NOT the multi-row policy table of draft section 1.4, which waits for a
--       ruling.
--   "public"."label_refusal"                       the count of section 3.5
--       One row per (table, reason, dimension): a counter, not a log. No record
--       ids and no label values.
--   "public"."label_verify"(claimed_key, body)     jsonb
--       Section 3.5, "verify it from the body alone". Returns
--       {"form", "label_key", "label"} or {"no_key", "no_key_dimension"}. Reads
--       no table, never raises.
--   "public"."label_nation_matches"(body, originator_nation, releasable_to)
--       boolean. Section 3.5, fields 9 and 10: the body's nation member
--       against the two columns.
--   "public"."label_key_stamp"()                   replaced; the 17 triggers
--       "trg_label_key_stamp" of 20261121000000 stay attached.
--
-- DEVIATION FROM DRAFT SECTION 3.5 (for the ruling)
-- A refused row gets label_key 'refused:<reason>' and label NULL, not NULL and
-- NULL. NULL is indistinguishable from "never stamped" and gets re-keyed from
-- the nation columns by the column path and by the #8 backfill. Follow-up: a
-- policy change's backfill must also select 'refused:label_body_absent' rows,
-- and must SET label_key = NULL on them: a refused row leaves refusal only by
-- a write that supplies a new body or sets label_key to NULL.
--
-- WHAT THIS IS NOT
-- Not the policy table of draft section 1.4, not the door (section 2.3), not a
-- writer of dims or declared_under, not the PEP. The receiving tier's active
-- policy is never used to verify a body (section 3.5); label_policy is read
-- only for the dimension list of a body's own policy (refusal
-- dimension_undeclared) and for the column path.
--
-- HOW IT IS CHECKED
-- tests/test_label_body_verify_sql.py, against tests/vectors/
-- first_dimension_chain.json, lk1.json and lk2.json, one test per refusal
-- (draft section 4.6), and the 20261121000000 tests still run unchanged.
--
-- TRANSACTION, LOCKS AND TIMEOUTS
-- Atlas applies with --tx-mode none, so this file carries its own
-- BEGIN/COMMIT. ADD COLUMN with no default is a catalog change under an
-- ACCESS EXCLUSIVE lock, held to COMMIT like every lock in the file. Each CHECK
-- is added NOT VALID and validated in the same transaction: both columns are
-- new in this file and NULL on every row, so each check holds trivially and the
-- scan runs under the lock already held. A separate transaction would not
-- shorten any lock that matters here, and would split the file's one
-- transaction, so the two VALIDATE statements carry squawk-ignore for
-- constraint-missing-not-valid.
-- lock_timeout 5 s fails the file cleanly if a table is held; statement_timeout
-- 60 s bounds one validation (squawk: require-lock-timeout,
-- require-statement-timeout). No function has an EXCEPTION block, which would
-- make it parallel unsafe; every input is guarded instead.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

DO $guard$
BEGIN
  IF current_setting('server_version_num')::int < 110000 THEN
    RAISE EXCEPTION 'label body verify needs postgres 11 or later (sha256()); server_version_num=%',
      current_setting('server_version_num');
  END IF;
END
$guard$;

-- Section 2.2: the two declaration columns. Nothing writes them here.
ALTER TABLE "public"."asset_declaration"
  ADD COLUMN IF NOT EXISTS "dims" jsonb NULL,
  ADD COLUMN IF NOT EXISTS "declared_under" text NULL;
ALTER TABLE "public"."asset_declaration"
  ADD CONSTRAINT "asset_declaration_dims_check"
  CHECK ("dims" IS NULL OR (jsonb_typeof("dims") = 'object' AND NOT ("dims" ? 'nation'))) NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."asset_declaration" VALIDATE CONSTRAINT "asset_declaration_dims_check";

COMMENT ON COLUMN "public"."asset_declaration"."dims"
  IS 'Every declared dimension except nation, keyed by name. An absent key means nothing declared, never []. Nation never appears here. DRAFT-DESIGN-first-dimension-slice section 2.2.';
COMMENT ON COLUMN "public"."asset_declaration"."declared_under"
  IS 'The policy id the door checked dims against; set by the door, never by the body. DRAFT-DESIGN-first-dimension-slice section 2.2.';

-- The tier's copy of its policy's declaration (additive; see the header).
ALTER TABLE "public"."label_policy"
  ADD COLUMN IF NOT EXISTS "declaration" jsonb NULL;
ALTER TABLE "public"."label_policy"
  ADD CONSTRAINT "label_policy_declaration_check"
  CHECK ("declaration" IS NULL OR "declaration" ->> 'policy_id' = "policy_id") NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."label_policy" VALIDATE CONSTRAINT "label_policy_declaration_check";

COMMENT ON COLUMN "public"."label_policy"."declaration"
  IS 'This tier''s copy of the policy declaration (policy_id, dimensions[] of name, type, vocabulary, has_author), the shape label_compile takes. NULL keeps the nation-only behaviour. Additive, not the multi-row table of draft section 1.4. DRAFT-DESIGN-first-dimension-slice sections 1.4 and 3.5.';

-- Section 3.5: a count of refusals, not a log.
CREATE TABLE IF NOT EXISTS "public"."label_refusal" (
  "table_name" text NOT NULL,
  "reason" text NOT NULL,
  "dimension" text NOT NULL DEFAULT '',
  "n" bigint NOT NULL DEFAULT 0,
  "first_at" timestamptz NOT NULL DEFAULT now(),
  "last_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("table_name", "reason", "dimension")
);

COMMENT ON TABLE "public"."label_refusal"
  IS 'Count of rows kept unlabelled, per table, reason and dimension. A counter: no record ids, no label values. DRAFT-DESIGN-first-dimension-slice section 3.5.';

-- label_verify: the body is the only input besides the claimed key.
CREATE OR REPLACE FUNCTION "public"."label_verify"(claimed_key text, body jsonb)
RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
AS $fn$
DECLARE
  v int;
  decl jsonb;
  r jsonb;
BEGIN
  -- 1. The body's shape.
  IF jsonb_typeof(body) IS DISTINCT FROM 'object' THEN
    RETURN "public"."lk2_no_key"('body_malformed', NULL);
  END IF;
  IF EXISTS (SELECT 1 FROM jsonb_object_keys(body) AS k WHERE k NOT IN ('policy', 'v', 'dims', 'life'))
     OR NOT (body ? 'policy' AND body ? 'v' AND body ? 'dims')
     OR jsonb_typeof(body -> 'policy') IS DISTINCT FROM 'string'
     OR jsonb_typeof(body -> 'v') IS DISTINCT FROM 'number'
     OR jsonb_typeof(body -> 'dims') IS DISTINCT FROM 'object'
     OR body -> 'v' NOT IN ('1'::jsonb, '2'::jsonb) THEN
    RETURN "public"."lk2_no_key"('body_malformed', NULL);
  END IF;
  IF body -> 'v' = '1'::jsonb THEN
    v := 1;
  ELSE
    v := 2;
  END IF;
  -- 2. The claimed key and the body's version agree.
  IF claimed_key IS NULL OR claimed_key !~ '^lk[12]:[0-9a-f]{64}$'
     OR substr(claimed_key, 3, 1) <> v::text THEN
    RETURN "public"."lk2_no_key"('label_key_mismatch', NULL);
  END IF;
  -- 3. A declaration built from the body alone. The canonical string depends
  -- only on whether a dimension's value is a string or a set, never on
  -- permissive, restrictive or exclusionary, so this recomputes the same key
  -- the sender computed under its own policy. Nation comes first, then the
  -- other keys in byte order.
  decl := jsonb_build_object(
    'policy_id', body ->> 'policy',
    'dimensions',
    jsonb_build_array(jsonb_build_object(
      'name', 'nation', 'type', 'permissive', 'vocabulary', '[]'::jsonb, 'has_author', true))
    || coalesce(
         (SELECT jsonb_agg(
                   jsonb_build_object(
                     'name', k,
                     'type', CASE WHEN jsonb_typeof(body -> 'dims' -> k) = 'string'
                                  THEN 'hierarchical' ELSE 'permissive' END,
                     'vocabulary', '[]'::jsonb,
                     'has_author', false)
                   ORDER BY k COLLATE "C")
            FROM jsonb_object_keys(body -> 'dims') AS k
           WHERE k <> 'nation'),
         '[]'::jsonb)
  );
  -- 4. Recompile. The form's own reasons come back unchanged.
  r := "public"."label_compile"(decl, body -> 'dims', body -> 'life');
  IF r ? 'no_key' THEN
    RETURN r;
  END IF;
  -- 5. The form must be the one the body's version names.
  IF r ->> 'form' IS DISTINCT FROM ('lk' || v::text) THEN
    RETURN "public"."lk2_no_key"('label_key_mismatch', NULL);
  END IF;
  -- 6. The recomputed key must be the claimed one.
  IF r ->> 'label_key' IS DISTINCT FROM claimed_key THEN
    RETURN "public"."lk2_no_key"('label_key_mismatch', NULL);
  END IF;
  -- 7. The recompiled body is what is stored: canonical form, same key.
  RETURN jsonb_build_object('form', r -> 'form', 'label_key', r -> 'label_key', 'label', r -> 'label');
END
$fn$;

-- label_nation_matches: the body's nation member against the two columns.
-- Takes the body after label_verify, so the release list is already sorted and
-- distinct. lk1_sorted_release maps SQL NULL to '{}' (unnest of NULL gives no
-- rows), so NULL and '{}' are told apart here before it is called: JSON null
-- matches SQL NULL only, and JSON [] matches '{}' only. That is the split
-- lk1_canonical makes (tail '~' for NULL, empty for '{}').
CREATE OR REPLACE FUNCTION "public"."label_nation_matches"(body jsonb, originator_nation text, releasable_to text[])
RETURNS boolean
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE
AS $fn$
DECLARE
  n jsonb;
  rel jsonb;
  a jsonb;
BEGIN
  n := body #> '{dims,nation}';
  IF jsonb_typeof(n) IS DISTINCT FROM 'object' THEN
    RETURN false;
  END IF;
  rel := n -> 'release';
  IF jsonb_typeof(rel) = 'null' THEN
    IF releasable_to IS NOT NULL THEN
      RETURN false;
    END IF;
  ELSIF jsonb_typeof(rel) = 'array' THEN
    IF releasable_to IS NULL THEN
      RETURN false;
    END IF;
    IF "public"."lk1_sorted_release"(ARRAY(SELECT jsonb_array_elements_text(rel)))
       IS DISTINCT FROM "public"."lk1_sorted_release"(releasable_to) THEN
      RETURN false;
    END IF;
  ELSE
    RETURN false;
  END IF;
  -- Rollup form: the release is the whole claim; originator_nation is not compared.
  IF n -> 'rollup' = 'true'::jsonb THEN
    RETURN true;
  END IF;
  IF originator_nation IS NULL THEN
    RETURN false;
  END IF;
  a := n -> 'author';
  IF jsonb_typeof(a) = 'string' THEN
    RETURN (a #>> '{}') = originator_nation;
  ELSIF jsonb_typeof(a) = 'array' THEN
    RETURN a ? originator_nation;
  END IF;
  RETURN false;
END
$fn$;

-- The one trigger function, replaced. The 17 triggers of 20261121000000 name it
-- and are not touched.
--
-- Which path a write takes:
--   INSERT: NEW.label IS NULL AND NEW.label_key LIKE 'refused:%' -> kept as
--   is and not counted (a copy or restore of a refused row stays refused).
--   Otherwise a label (NEW.label IS NOT NULL) -> body path; else column path.
--   UPDATE where the writer supplied no label (NEW.label and NEW.label_key are
--   not distinct from OLD's): if OLD.label_key LIKE 'refused:%' the row is
--   left exactly as it is, whatever the nation columns do (fail closed). Else
--   if both nation columns are unchanged and OLD.label and OLD.label_key are
--   both NOT NULL it is left as it is. Else if OLD.label_key LIKE 'lk2:%'
--   (nation moved under a stored lk2 body) the stored body takes the body
--   path again against the new columns: it is kept if it still agrees with
--   them, else refused as label_columns_mismatch. Re-keying it from the
--   columns would drop every dimension but nation (fail open), and under a
--   nation-only or NULL declaration nothing else would stop that. Every
--   other such UPDATE takes the column path: an lk1 body is nation alone,
--   so the columns re-key it without loss. This keeps the 20261121000000
--   backfill working: its no-op SET originator_nation = originator_nation
--   runs against rows with a NULL key, and those are re-stamped from the
--   columns.
--   UPDATE where the writer supplied a different value:
--     NEW.label IS NULL AND NEW.label_key LIKE 'refused:%': kept as is and not
--       counted again. This is the INSERT trigger's decision arriving through
--       EXCLUDED in INSERT ... ON CONFLICT DO UPDATE.
--     NEW.label IS NOT NULL: body path.
--     otherwise: column path.
--
-- Refusal sentinel (a deviation from draft section 3.5, which says NULL).
-- A refusal writes label = NULL and label_key = 'refused:' || reason. NULL
-- cannot be told apart from "never stamped", and a NULL-keyed row is exactly
-- what the column path and the backfill (WHERE label_key IS NULL) re-key from
-- the nation columns. In an upsert the BEFORE INSERT trigger refuses a body
-- and writes NULL/NULL; EXCLUDED then carries NULL into the BEFORE UPDATE
-- trigger, which would key the refused row by nation alone and make it
-- visible. The sentinel is never a valid key: it has no label_registry row
-- and is never in an admitted set. A policy change's backfill must also
-- select 'refused:label_body_absent' rows.
-- A refused row leaves refusal only by a write that supplies a new body, or
-- one that explicitly sets label_key to NULL (the column path then runs). The
-- policy-change backfill must therefore SET label_key = NULL on the
-- 'refused:label_body_absent' rows it selects.
--
-- Column path: 20261121000000's behaviour, plus one rule. If label_policy's
-- declaration is not NULL and declares more than one dimension, the row gets
-- label NULL, label_key 'refused:label_body_absent', and counts it (draft section 3.5:
-- under a policy with a second dimension, a row with no body gets no key).
--
-- Body path: label_verify, then label_nation_matches, then, if this tier holds
-- the body's own policy with a declaration, that the body carries no dimension
-- the declaration lacks (dimension_undeclared, first in byte order). A policy
-- this tier does not hold is not refused: the key needs only the body, and
-- admitting it to anyone is the PEP's job. The active policy is never used to
-- verify a body.
--
-- A refused row is still written: label is NULL, label_key is the sentinel,
-- and the reason is counted in label_refusal. The function never raises.
CREATE OR REPLACE FUNCTION "public"."label_key_stamp"()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
DECLARE
  use_body boolean;
  v jsonb;
  decl jsonb;
  stray text;
  v_reason text := NULL;
  v_dim text := '';
BEGIN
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
    SELECT p.declaration INTO decl FROM "public"."label_policy" p WHERE p.singleton;
    IF decl IS NOT NULL AND jsonb_typeof(decl -> 'dimensions') = 'array'
       AND jsonb_array_length(decl -> 'dimensions') > 1 THEN
      v_reason := 'label_body_absent';
    ELSE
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
    END IF;
  ELSE
    v := "public"."label_verify"(NEW.label_key, NEW.label);
    IF v ? 'no_key' THEN
      v_reason := v ->> 'no_key';
      v_dim := coalesce(v ->> 'no_key_dimension', '');
    ELSIF NOT coalesce("public"."label_nation_matches"(v -> 'label', NEW.originator_nation, NEW.releasable_to), false) THEN
      v_reason := 'label_columns_mismatch';
    ELSE
      SELECT p.declaration INTO decl
        FROM "public"."label_policy" p
       WHERE p.policy_id = v -> 'label' ->> 'policy' AND p.declaration IS NOT NULL;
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

COMMENT ON FUNCTION "public"."label_verify"(text, jsonb)
  IS 'Verifies a label body from the body alone: the form''s own reasons, body_malformed, or label_key_mismatch; reads no table, never raises. DRAFT-DESIGN-first-dimension-slice section 3.5.';
COMMENT ON FUNCTION "public"."label_nation_matches"(jsonb, text, text[])
  IS 'True when the body''s nation member agrees with originator_nation and releasable_to (author form: author and release; rollup form: release). DRAFT-DESIGN-first-dimension-slice section 3.5.';
COMMENT ON FUNCTION "public"."label_key_stamp"()
  IS 'With a body: verify it and keep or refuse it, counting the refusal. With no body: key from the two columns. DRAFT-DESIGN-first-dimension-slice sections 3.5 and 4.6.';

COMMIT;
