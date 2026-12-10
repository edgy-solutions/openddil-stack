-- egress_delivered_events -- admit a fourth outcome, 'handed_off', and add
-- egress_oneway_records, the per-route record of what the hand-off process
-- has written to a one-way route's handoff_topic.
--
-- WHAT A 'handed_off' ROW MEANS. On a one-way route there is no destination
-- to answer. The hand-off process produces the record, byte for byte, to
-- the route's handoff_topic, and our own broker acknowledges the write. The
-- row says exactly that and nothing about the far side. http_status and
-- case_id stay NULL: there is no response and no case.
--
-- A 'handed_off' row never blocks a later send and is never downgraded: the
-- one writer (the hand-off process) keeps the forwarder's guard, so a
-- 'delivered' row is never overwritten.
--
-- Atlas applies migrations with --tx-mode none, so this file carries its own
-- transaction. The lock and statement timeouts are SET LOCAL and end at COMMIT.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- The new CHECK admits every value the old one did, so no existing row can
-- fail it; the scan it takes is bounded by the statement timeout above.
ALTER TABLE "public"."egress_delivered_events"
  -- squawk-ignore ban-drop-constraint
  DROP CONSTRAINT "egress_delivered_events_outcome_check",
  -- squawk-ignore constraint-missing-not-valid
  ADD CONSTRAINT "egress_delivered_events_outcome_check" CHECK ("outcome" IN ('held', 'delivered', 'failed', 'handed_off'));

-- egress_oneway_records -- one row per record the hand-off process takes
-- from a one-way route's sink_topic, numbered per route.
--
-- seq is gapless per route and is assigned once per source position: the
-- UNIQUE (route, src_topic, src_partition, src_offset) key lets a replay
-- after a restart find the row and reuse its seq. A new source message with
-- the same key gets a new seq.
--
-- sha256 is the SHA-256 of the record's RFC 8785 canonical JSON bytes, as 64
-- lowercase hex characters. label_key is the lk1 key of the label that the
-- kind's declarations point to, and label is that label body, so a batch can
-- be rebuilt after a restart.
--
-- handed_off_at is set when the broker acknowledges the write to
-- handoff_topic; it is kept here and not on egress_delivered_events, which
-- holds one row per key rather than one per hand-off. manifest_seq is NULL
-- while the record is in the open batch, and set when a manifest lists it.
CREATE TABLE "public"."egress_oneway_records" (
  "route"         text NOT NULL,
  "seq"           bigint NOT NULL,
  "key"           text NOT NULL,
  "kind"          text NOT NULL,
  "kind_version"  text NULL,
  "label_key"     text NOT NULL,
  "label"         jsonb NOT NULL,
  "sha256"        text NOT NULL,
  "src_topic"     text NOT NULL,
  -- a Kafka partition number is a 32-bit int
  -- squawk-ignore prefer-bigint-over-int
  "src_partition" int NOT NULL,
  "src_offset"    bigint NOT NULL,
  "recorded_at"   timestamptz NOT NULL,
  "handed_off_at" timestamptz NULL,
  "manifest_seq"  bigint NULL,
  PRIMARY KEY ("route", "seq"),
  CONSTRAINT "egress_oneway_records_source_key" UNIQUE ("route", "src_topic", "src_partition", "src_offset"),
  CONSTRAINT "egress_oneway_records_sha256_check" CHECK ("sha256" ~ '^[0-9a-f]{64}$')
);
-- The table is created empty in this same transaction.
-- squawk-ignore require-concurrent-index-creation
CREATE INDEX "egress_oneway_records_open_batch_idx"
  ON "public"."egress_oneway_records" ("route", "manifest_seq")
  WHERE "manifest_seq" IS NULL;

COMMIT;
