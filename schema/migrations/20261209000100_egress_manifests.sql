-- egress_manifests -- the sending tier's durable copy of every manifest the
-- hand-off process builds for a one-way route. A manifest is never kept only
-- in a journal (ADR-0061).
--
-- A manifest lists the records handed off in one batch. It is chained: the
-- sha256 of the previous manifest's bytes on the route is prev_sha256 (64
-- zeros for seq 1). body is the canonical body; sha256 is the SHA-256 of
-- exactly the bytes produced.
--
-- state is 'pending' (built, not yet acknowledged on the handoff_topic),
-- 'sent' (acknowledged; sent_at set) or 'refused' (the gate refused it at run
-- time; never produced, but its seq and digest still chain). On start the
-- hand-off process produces every 'pending' manifest in seq order before it
-- consumes.
--
-- label_key is NULL for a heartbeat, whose label is the route's declared
-- label. There is no prune in this increment.
--
-- Atlas applies migrations with --tx-mode none, so this file carries its own
-- transaction. The lock and statement timeouts are SET LOCAL and end at COMMIT.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- count is at most the route's manifest.every_records (1..1000).
CREATE TABLE "public"."egress_manifests" (
  "route"       text NOT NULL,
  "seq"         bigint NOT NULL,
  "sha256"      text NOT NULL,
  "prev_sha256" text NOT NULL,
  "label_key"   text NULL,
  "heartbeat"   boolean NOT NULL,
  -- squawk-ignore prefer-bigint-over-int
  "count"       int NOT NULL,
  "body"        jsonb NOT NULL,
  "state"       text NOT NULL,
  "created_at"  timestamptz NOT NULL,
  "sent_at"     timestamptz NULL,
  PRIMARY KEY ("route", "seq"),
  CONSTRAINT "egress_manifests_state_check" CHECK ("state" IN ('pending', 'sent', 'refused')),
  CONSTRAINT "egress_manifests_sha256_check" CHECK ("sha256" ~ '^[0-9a-f]{64}$'),
  CONSTRAINT "egress_manifests_prev_sha256_check" CHECK ("prev_sha256" ~ '^[0-9a-f]{64}$')
);

COMMIT;
