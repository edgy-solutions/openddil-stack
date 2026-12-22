-- asset_registry carries the revision of the last registry-sync record applied to it.
--
-- WHAT THIS IS
-- ADR-0032 part (c): HQ publishes the registry to the compacted registry-sync
-- topic and each edge applies it to its local asset_registry. Every record
-- carries a rev, the publisher's epoch milliseconds, strictly increasing per
-- asset. This column lets the edge keep the rev of the record it applied, so a
-- record with an older rev that arrives later is not applied over a newer row.
--
--   "public"."asset_registry"."sync_rev"  bigint, NULL, no default.
--       NULL on every existing row and on every row written by a local writer
--       (nothing has applied a sync record to it).
--
-- SCHEMA.HCL
-- schema.hcl does not declare asset_registry (see 20261214000000), so it is not
-- changed here.
--
-- ROLLBACK
-- ALTER TABLE "public"."asset_registry" DROP COLUMN "sync_rev";
--
-- HOW IT IS CHECKED
-- tests/test_asset_registry_sync_rev_sql.py.
--
-- TRANSACTION, LOCKS AND TIMEOUTS
-- Own BEGIN/COMMIT as the files before it (Atlas applies with --tx-mode none).
-- The column is nullable with no default (no rewrite). The lock timeout is 5 s.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '600s';

ALTER TABLE "public"."asset_registry" ADD COLUMN IF NOT EXISTS "sync_rev" bigint NULL;

COMMIT;
