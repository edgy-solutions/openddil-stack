-- failure_episodes joins the stamped tables: the trg_label_key_stamp trigger,
-- and label checks that accept every key the trigger can write.
--
-- WHY
-- 20261113000000 created failure_episodes with its label columns filled by the
-- writer alone: no trigger, and two checks that admit only an lk1 key with a
-- body, or neither. Three things follow, and each hides a closed episode at
-- switch-on or loses it:
--   1. A new episode's key is never added to label_registry, and the gateway
--      admits only keys found there.
--   2. A writer that carries a label on the record (an lk2 key under a policy
--      with a second dimension) fails failure_episodes_label_key_form, so the
--      row is not written at all.
--   3. A label the store would refuse cannot be stored as refused: the
--      sentinel 'refused:<reason>' has no body, which fails both checks.
--
-- WHAT
--   "failure_episodes_label_key_form"  replaced: NULL, 'lk1:' or 'lk2:' and 64
--                                      hex, or 'refused:' and a reason.
--   "failure_episodes_label_pair"      replaced: no key, no body; a refused
--                                      key, no body; an lk1 or lk2 key, a body.
--   "trg_label_key_stamp"              the same BEFORE INSERT OR UPDATE trigger
--                                      the 17 tables of 20261121000000 carry,
--                                      running label_key_stamp() as replaced by
--                                      20261202000000. No function changes.
--
-- WHAT A WRITE GETS (label_key_stamp(), unchanged)
--   A row with a body: label_verify, then label_nation_matches against the
--   row's originator_nation and releasable_to, then the declaration check. A
--   body that passes is stored as given and its key registered. One that does
--   not is stored with label NULL and label_key 'refused:<reason>', and the
--   reason is counted in label_refusal under table_name 'failure_episodes'.
--   A row with no body: keyed from the two nation columns when this tier
--   holds a policy row (lk1) and left NULL/NULL when it holds none. Since
--   20261203000000 it is never refused as label_body_absent.
--   The trigger never raises, so a refusal does not stop the episode row.
--   The trigger also runs for an INSERT that then meets ON CONFLICT DO
--   NOTHING: a replayed episode registers its key again (no change) and a
--   replayed refused episode is counted again in label_refusal.
--
-- ROWS ALREADY HERE
-- Not touched. Every existing row passed the old checks, and the new ones
-- admit everything the old ones did. A row with no key stays as it is until
-- scripts/backfill_label_key.py keys it; that script's UPDATE now passes
-- through the trigger, which verifies the body it writes.
--
-- LOCKS
-- Atlas applies migrations with --tx-mode none, so this file carries its own
-- transaction. DROP and ADD CONSTRAINT take ACCESS EXCLUSIVE on
-- failure_episodes; CREATE TRIGGER takes SHARE ROW EXCLUSIVE. Each new check
-- is added NOT VALID and validated in the same transaction: the table is one
-- row per closed episode, the lock is already held, and a second transaction
-- would leave a window with the old checks gone and the new ones unproven. So
-- the two VALIDATE statements carry a squawk ignore comment for
-- constraint-missing-not-valid. lock_timeout 5 s fails the file cleanly if
-- the table is held; statement_timeout 60 s bounds one validation (squawk:
-- require-lock-timeout, require-statement-timeout).
-- The two DROP CONSTRAINT statements are each written on one line, because
-- that comment covers only the line after it, and carry a squawk ignore for
-- ban-drop-constraint: each check is dropped only to be added again, wider, in
-- the same transaction, so no reader or writer ever sees the table without
-- it. The pair check names label_key IS NOT NULL in its second arm because a
-- CHECK passes on NULL: without it a body with no key would be admitted.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- squawk-ignore ban-drop-constraint
ALTER TABLE "public"."failure_episodes" DROP CONSTRAINT IF EXISTS "failure_episodes_label_key_form";
-- squawk-ignore ban-drop-constraint
ALTER TABLE "public"."failure_episodes" DROP CONSTRAINT IF EXISTS "failure_episodes_label_pair";

ALTER TABLE "public"."failure_episodes"
  ADD CONSTRAINT "failure_episodes_label_key_form"
  CHECK ("label_key" IS NULL
         OR "label_key" ~ '^lk[12]:[0-9a-f]{64}$'
         OR "label_key" ~ '^refused:[a-z0-9_]+$') NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."failure_episodes" VALIDATE CONSTRAINT "failure_episodes_label_key_form";

ALTER TABLE "public"."failure_episodes"
  ADD CONSTRAINT "failure_episodes_label_pair"
  CHECK (("label_key" IS NULL AND "label" IS NULL)
         OR ("label_key" IS NOT NULL
             AND (("label_key" ~ '^refused:' AND "label" IS NULL)
                  OR ("label_key" ~ '^lk[12]:' AND "label" IS NOT NULL)))) NOT VALID;
-- squawk-ignore constraint-missing-not-valid
ALTER TABLE "public"."failure_episodes" VALIDATE CONSTRAINT "failure_episodes_label_pair";

CREATE TRIGGER "trg_label_key_stamp"
  BEFORE INSERT OR UPDATE ON "public"."failure_episodes"
  FOR EACH ROW EXECUTE FUNCTION "public"."label_key_stamp"();

COMMENT ON CONSTRAINT "failure_episodes_label_key_form" ON "public"."failure_episodes"
  IS 'NULL, an lk1 or lk2 key, or the refusal sentinel refused:<reason> written by label_key_stamp()';
COMMENT ON CONSTRAINT "failure_episodes_label_pair" ON "public"."failure_episodes"
  IS 'no key and no body; a refused key and no body; an lk1 or lk2 key and a body';

COMMIT;
