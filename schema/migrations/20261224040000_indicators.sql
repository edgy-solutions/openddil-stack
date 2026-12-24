-- indicators: the store for ADR-0053 section 1, one table of indicators and
-- one table of indicator records that were refused. An indicator is the one
-- output shape every detector writes: it names two records that disagree, a
-- left and a right, and it opens and closes like an episode (ADR-0051
-- section 1). This file adds no writer, no reader, no detector and no
-- publication.
--
-- The record's left and right are stored as left_side and right_side, because
-- LEFT and RIGHT are reserved words in SQL. Each holds the JSON object the
-- record carries, stored as given. The two are never merged into one column.
--
-- A row is one open-to-close span of one indicator. closed_at NULL means the
-- span is open. The same indicator_id with a later opened_at is a new span;
-- earlier spans are kept. count is how many times the disagreement was seen
-- in the span.
--
-- asset_id and source: SQL NULL means the record named none. An empty string
-- is never stored for either, and at least one is named.
--
-- The label columns follow failure_episodes: releasable_to is required with
-- no default; label_key and label are compiled by the writer and are both
-- NULL when there is no key. body_sha256 is the sha256 hex of the canonical
-- JSON of the record as last written.
--
-- This file does not stop a writer from changing a closed row, and it does
-- not stop two open rows for one indicator_id. The writer keeps those rules.
--
-- Atlas applies migrations with --tx-mode none, so this file carries its own
-- transaction. The lock and statement timeouts are SET LOCAL and end at COMMIT.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

CREATE TABLE "public"."indicators" (
  "indicator_id" text NOT NULL,
  "opened_at" timestamptz NOT NULL,
  "detector" text NOT NULL,
  "asset_id" text NULL,
  "source" text NULL,
  "owning_tier" text NOT NULL,
  "left_side" jsonb NOT NULL,
  "right_side" jsonb NOT NULL,
  "closed_at" timestamptz NULL,
  "count" bigint NOT NULL,
  "originator_nation" text NOT NULL,
  -- Required, no default.
  "releasable_to" text[] NOT NULL,
  -- Label key and body, compiled at write by the writer. Both NULL when there
  -- is no key.
  "label_key" text NULL,
  "label" jsonb NULL,
  "body_sha256" text NOT NULL,
  "updated_at" timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY ("indicator_id", "opened_at"),
  CONSTRAINT "indicators_label_key_form" CHECK ("label_key" IS NULL OR "label_key" ~ '^lk1:[0-9a-f]{64}$'),
  CONSTRAINT "indicators_label_pair" CHECK (("label_key" IS NULL) = ("label" IS NULL)),
  CONSTRAINT "indicators_names_not_empty" CHECK ("indicator_id" <> '' AND "detector" <> '' AND "owning_tier" <> ''),
  CONSTRAINT "indicators_subject" CHECK (("asset_id" IS NULL OR "asset_id" <> '') AND ("source" IS NULL OR "source" <> '') AND ("asset_id" IS NOT NULL OR "source" IS NOT NULL)),
  CONSTRAINT "indicators_sides_are_objects" CHECK (jsonb_typeof("left_side") = 'object' AND jsonb_typeof("right_side") = 'object'),
  CONSTRAINT "indicators_count_at_least_one" CHECK ("count" >= 1),
  CONSTRAINT "indicators_closed_not_before_opened" CHECK ("closed_at" IS NULL OR "closed_at" >= "opened_at")
);
-- Create index "idx_indicators_asset_id" to table: "indicators"
CREATE INDEX "idx_indicators_asset_id" ON "public"."indicators" ("asset_id");
-- Create index "idx_indicators_label_key" to table: "indicators"
CREATE INDEX "idx_indicators_label_key" ON "public"."indicators" ("label_key");
-- indicators_withheld: indicator records that were refused, kept with their
-- reason (withheld, not dropped). Never pruned. Operator-only: not published
-- and not in any read set.
CREATE TABLE "public"."indicators_withheld" (
  "body_sha256" text NOT NULL,
  "stage" text NOT NULL,
  "reason" text NOT NULL,
  "indicator_id" text NOT NULL DEFAULT '',
  "detector" text NOT NULL DEFAULT '',
  "asset_id" text NOT NULL DEFAULT '',
  "source" text NOT NULL DEFAULT '',
  "opened_at" timestamptz NULL,
  "body" jsonb NOT NULL,
  "owning_tier" text NOT NULL DEFAULT '',
  "first_seen_at" timestamptz NOT NULL DEFAULT now(),
  "last_seen_at" timestamptz NOT NULL DEFAULT now(),
  "times_seen" bigint NOT NULL DEFAULT 1,
  PRIMARY KEY ("body_sha256", "stage", "reason")
);
-- Create index "idx_indicators_withheld_indicator_id" to table: "indicators_withheld"
CREATE INDEX "idx_indicators_withheld_indicator_id" ON "public"."indicators_withheld" ("indicator_id");

COMMIT;
