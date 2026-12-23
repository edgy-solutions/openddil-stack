-- label_policy_held: several label policies held at one tier, and a
-- label_key_stamp that reads them.
--
-- WHAT THIS IS
-- DRAFT-DESIGN-first-dimension-slice section 5.2 and the trigger part of 5.4.
--
--   "public"."label_policy_held"
--       One row per declaration of a policy. A policy's current declaration is
--       its newest row by declared_at; a re-declaration under the same id (an
--       added vocabulary value) is a new row and the earlier rows stay. At most
--       one row is active, by a partial unique index. Activation clears the
--       flag and sets it on the newest row of the new id in one transaction.
--       declaration is the shape label_compile takes (policy_id, dimensions[]
--       of name, type, vocabulary, has_author), with each dimension's owner
--       beside them; label_compile ignores the extra member.
--   "public"."label_key_stamp"()     replaced; the 17 triggers stay attached.
--       A row with a body: dimension_undeclared reads the newest
--       label_policy_held row of the body's own policy. A policy this tier does
--       not hold is not refused: the key needs only the body.
--       A row with no body: always keyed from the two nation columns under
--       label_policy.policy_id. No declaration is read, so label_body_absent is
--       no longer raised. Rows refused as label_body_absent earlier stay
--       refused until a person clears them.
--       Everything else is 20261202000000's function, unchanged, including its
--       update rule and its refusal sentinel (written out above that function).
--
-- WHAT STAYS
-- Nothing is dropped. "label_policy" keeps its one row and its meaning: the id
-- for a row with no body. That id is the nation-only one, and activation never
-- changes it. "label_policy"."declaration" stays and is read by nothing after
-- this file; a non-NULL one is copied, not active, if its id is not held yet.
-- If label_policy.policy_id named a policy with a second dimension, a row with
-- no body would get an lk1 key under it, which the PEP admits for nobody.
--
-- WHAT THIS IS NOT
-- Not the writer of these rows: that is a script a person runs, from the same
-- files the PEP and the ingest stamp mount. No migration declares or activates
-- a policy.
--
-- ROLLBACK
-- The function of 20261202000000 can be put back over this table; the table
-- then stays, unused.
--
-- HOW IT IS CHECKED
-- tests/test_label_policy_held_sql.py, and the 20261202000000 tests over this
-- chain. Running this file twice gives one result.
--
-- TRANSACTION, LOCKS AND TIMEOUTS
-- As 20261202000000: this file carries its own BEGIN/COMMIT. A new empty table,
-- an index on it and a function replacement take no lock on a table that holds
-- rows; the copy reads one row.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS "public"."label_policy_held" (
  "policy_id" text NOT NULL,
  "declared_at" timestamptz NOT NULL,
  "declaration" jsonb NOT NULL,
  "policy_identifier" text NULL,
  "exports_4774" boolean NOT NULL,
  "review_period" text NULL,
  "supersedes" text NULL,
  "declared_by" text NOT NULL,
  "reason" text NOT NULL,
  "active" boolean NOT NULL DEFAULT false,
  PRIMARY KEY ("policy_id", "declared_at"),
  CONSTRAINT "label_policy_held_id_check"
    CHECK ("declaration" ->> 'policy_id' IS NOT DISTINCT FROM "policy_id")
);
CREATE UNIQUE INDEX IF NOT EXISTS "label_policy_held_one_active"
  ON "public"."label_policy_held" ("active") WHERE "active";

COMMENT ON TABLE "public"."label_policy_held"
  IS 'Label policies this tier holds, one row per declaration; the newest row of an id is current, at most one row is active. DRAFT-DESIGN-first-dimension-slice section 5.2.';

INSERT INTO "public"."label_policy_held"
  ("policy_id", "declared_at", "declaration", "exports_4774", "declared_by", "reason")
SELECT p."policy_id", p."declared_at", p."declaration", false, p."declared_by",
       'copied from label_policy.declaration by migration 20261203000000'
  FROM "public"."label_policy" p
 WHERE p."declaration" IS NOT NULL
   AND NOT EXISTS (SELECT 1 FROM "public"."label_policy_held" h WHERE h."policy_id" = p."policy_id");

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

COMMENT ON FUNCTION "public"."label_key_stamp"()
  IS 'With a body: verify it and keep or refuse it, counting the refusal. With no body: key from the two columns under label_policy.policy_id, whichever policy is active. DRAFT-DESIGN-first-dimension-slice sections 3.5 and 5.4.';

COMMIT;
