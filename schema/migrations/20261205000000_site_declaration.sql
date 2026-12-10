-- 20261205000000_site_declaration.sql
-- DESIGN-2026-11-06-site-declaration section 1.2 (O1 to O5 ruled 2026-11-06),
-- with dims as DRAFT-SPEC-label-dims-site-and-census B1 adds it.
--
--   "public"."site_declaration"
--       One row per declaration id: the latest record of the compacted topic
--       site-declarations, withdrawn ones included. Written by the projector.
--       Never pruned. A change of value is a new declaration that supersedes
--       the old one, so no history table.
--   "site_declaration_dims_check" is the expression asset_declaration carries.
--
-- Two checks are stricter than the design's text, where a NULL would have
-- passed it: records and releasable_to must be present for a site or a rule.
-- A site declaration always states its release, even when it is {}.
--
-- Additive: one new table and its index. Nothing existing is changed.
-- lock_timeout 5 s fails the file cleanly if a lock is held; statement_timeout
-- 60 s bounds any one statement (squawk: require-statement-timeout).

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE IF NOT EXISTS "public"."site_declaration" (
  "declaration_id" text NOT NULL,
  "kind" text NOT NULL,
  "scope_kind" text NULL,
  "scope_id" text NULL,
  "records" text[] NULL,
  "match" jsonb NULL,
  "asset_id" text NULL,
  "originator_nation" text NULL,
  "releasable_to" text[] NULL,
  "dims" jsonb NULL,
  "declared_under" text NULL,
  "declared_by" text NOT NULL,
  "declared_at" timestamptz NOT NULL,
  "declared_role" text NOT NULL,
  "reason" text NOT NULL,
  "status" text NOT NULL,
  "supersedes" text NULL,
  "edge_id" text NOT NULL,
  "region_id" text NULL,
  "owning_tier" text NOT NULL,
  "updated_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("declaration_id"),
  CONSTRAINT "site_declaration_kind_check" CHECK (kind IN ('site', 'rule', 'exemption')),
  CONSTRAINT "site_declaration_status_check" CHECK (status IN ('active', 'withdrawn')),
  CONSTRAINT "site_declaration_scope_kind_check" CHECK (scope_kind IN ('edge', 'tier', 'logistics-site')),
  CONSTRAINT "site_declaration_records_check" CHECK (records <@ ARRAY['entity', 'logistics', 'spares']),
  CONSTRAINT "site_declaration_rule_check" CHECK (kind <> 'rule' OR match IS NOT NULL),
  CONSTRAINT "site_declaration_exemption_check"
    CHECK (kind <> 'exemption' OR (asset_id IS NOT NULL AND originator_nation IS NULL)),
  CONSTRAINT "site_declaration_labelled_check"
    CHECK (kind = 'exemption' OR (scope_kind IS NOT NULL AND originator_nation IS NOT NULL
           AND records IS NOT NULL AND cardinality(records) > 0 AND releasable_to IS NOT NULL)),
  CONSTRAINT "site_declaration_dims_check"
    CHECK ("dims" IS NULL OR (jsonb_typeof("dims") = 'object' AND NOT ("dims" ? 'nation'))),
  CONSTRAINT "site_declaration_exemption_dims_check"
    CHECK (kind <> 'exemption' OR (dims IS NULL AND declared_under IS NULL)),
  CONSTRAINT "site_declaration_declared_under_check" CHECK (dims IS NULL OR declared_under IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS "site_declaration_scope"
  ON "public"."site_declaration" ("scope_kind", "scope_id") WHERE status = 'active';

COMMENT ON TABLE "public"."site_declaration"
  IS 'Site declarations (ADR-0055 section 1a): the latest record per id, withdrawn ones included, never pruned.';
COMMENT ON COLUMN "public"."site_declaration"."dims"
  IS 'Every declared dimension except nation, keyed by name. An absent key means nothing declared, never []. An exemption has none.';
COMMENT ON COLUMN "public"."site_declaration"."declared_under"
  IS 'The policy id the door checked dims against.';

COMMIT;
