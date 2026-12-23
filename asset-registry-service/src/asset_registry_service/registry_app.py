"""Faust Apps + HQ producer sidecar for asset-registry-service.

Mirrors the multi-broker shape of openddil-tactical-agents/regional/
source_app.py: one Faust App per source edge consumes that edge's
telemetry-latest-state topic; assignment decisions hit a shared
postgres pool; resulting registry events are published to HQ's
asset-registry-events topic via an aiokafka sidecar.

Per-edge composition is intentional. asset-registry-service is the
authoritative writer for the public.asset_registry table -- a single
writer pod composing multiple-broker Apps via faust.Worker(...) gives
one observability target, one postgres pool, one HQ producer.

See ADR-0028 for the assignment priority + divergence handling that
db.upsert_observation encodes.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Callable, Optional

import aiokafka
import faust

from . import db
from . import edge_assignment as ea


log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# HQ producer sidecar -- writes asset-registry-events on the HQ cluster.
# Lifecycle-managed by faust.Worker (start/stop with the other Apps).
# Same shape as source_app's _HqProducerService.
# ---------------------------------------------------------------------------
class _HqProducerService(faust.Service):
    """Wraps an aiokafka.AIOKafkaProducer pointed at the HQ cluster.

    One instance shared by every per-edge App so all assignment events
    land on the same HQ topic. faust.Worker starts/stops it alongside
    the Apps.
    """
    def __init__(self, *, hq_brokers: str, label: str) -> None:
        super().__init__()
        self._hq_brokers = hq_brokers
        self._label = label
        self._producer: Optional[aiokafka.AIOKafkaProducer] = None

    async def on_start(self) -> None:
        self._producer = aiokafka.AIOKafkaProducer(
            bootstrap_servers=self._hq_brokers,
            client_id=f"{self._label}-hq-producer",
            acks="all",
        )
        await self._producer.start()
        log.info("%s: hq producer started (brokers=%s)",
                 self._label, self._hq_brokers)

    async def on_stop(self) -> None:
        if self._producer is not None:
            await self._producer.stop()
            self._producer = None
            log.info("%s: hq producer stopped", self._label)

    async def send(self, topic: str, key: str, value: Optional[bytes]) -> None:
        if self._producer is None:
            raise RuntimeError("HQ producer not started")
        await self._producer.send_and_wait(
            topic, value=value, key=key.encode("utf-8"),
        )


# ---------------------------------------------------------------------------
# Telemetry-event payload extraction.
# ---------------------------------------------------------------------------
#
# The input topic telemetry-latest-state carries one event per asset
# update. The projector writes binary EntityTelemetryEvent (proto) on
# raw-sensor-stream; faust-edge republishes as latest-state with the
# same proto shape.
#
# asset-registry-service ONLY needs: asset_id + position + (the edge
# this event arrived from). We deliberately avoid taking a hard
# protobuf dependency here -- the schema may evolve, and we don't want
# the registry to crash on every contract bump.
#
# Strategy: try to decode as proto if proto bindings are present;
# otherwise fall back to parsing whatever subset of fields we can find
# in a JSON-ish encoding. The projector pod already extracts kinematics
# via the same pattern; we mirror it here.
def _try_decode_event(raw: bytes) -> Optional[dict]:
    """Decode an event payload into a dict containing at minimum
    {'asset_id': str, 'lat': float, 'lon': float} when possible, plus
    whatever labels/platform_variant the event carries (empty string/
    list when absent -- the registry records what it is told, it does
    not go looking for more).
    Returns None if neither decode path yields position-bearing data.
    """
    # Try JSON first (cheap, deterministic). Some upstream pipelines
    # serialize EntityTelemetryEvent as JSON for debugging; supporting
    # that lets us test the service without a proto runtime.
    try:
        if raw.startswith(b"{"):
            data = json.loads(raw)
            asset_id = (data.get("asset") or {}).get("asset_id") or data.get("asset_id")
            if not asset_id:
                return None
            pos = (((data.get("kinematics") or {}).get("position") or {}).get("wgs84") or {})
            lat = ((pos.get("lat") or {}).get("value") if isinstance(pos.get("lat"), dict) else pos.get("lat"))
            lon = ((pos.get("lon") or {}).get("value") if isinstance(pos.get("lon"), dict) else pos.get("lon"))
            prov = data.get("provenance") or {}
            platform_variant = (data.get("asset") or {}).get("platform_variant") or ""
            return {"asset_id": asset_id, "lat": lat, "lon": lon,
                    "originator_nation": prov.get("originator_nation") or "",
                    "releasable_to": list(prov.get("releasable_to") or []),
                    "platform_variant": platform_variant}
    except Exception:
        pass
    # Proto path. Imported lazily so the service doesn't hard-require
    # the proto bindings at import time -- the bundle init-container
    # populates /proto at pod startup, but a unit-test environment may
    # not have it.
    try:
        from openddil.telemetry.v1 import telemetry_pb2  # type: ignore
        ev = telemetry_pb2.EntityTelemetryEvent()
        ev.ParseFromString(raw)
        asset_id = ev.asset.asset_id
        if not asset_id:
            return None
        wgs = ev.kinematics.position.wgs84
        lat = wgs.lat.value if wgs.HasField("lat") else None
        lon = wgs.lon.value if wgs.HasField("lon") else None
        # ADR-0029: the labels ride with the observation. This service is the
        # authoritative writer of asset_registry, so a row it creates without
        # them is a row the §4 filter can never serve -- and since the
        # regional rollups are now composed by releasability class, ONE
        # unlabelled asset takes its class to the empty audience and blanks a
        # regional screen rather than hiding a single row. Carried, never
        # re-derived: the earliest tier that knows states it.
        return {"asset_id": asset_id, "lat": lat, "lon": lon,
                "originator_nation": ev.provenance.originator_nation or "",
                "releasable_to": list(ev.provenance.releasable_to),
                "platform_variant": ev.asset.platform_variant or ""}
    except Exception as exc:
        log.debug("proto decode failed: %s", exc)
        return None


class _PublishGate:
    """Decides whether a registry event needs publishing.

    Per asset_id, remembers the last payload successfully sent and when.
    due() is true for a never-seen asset, a changed payload, or when
    republish_seconds have elapsed since the last successful send
    (0 = always due). Callers record a send with mark_sent() only after
    the send returned without raising. In-memory: a restart publishes
    every asset again on its first observation.
    """

    def __init__(self, republish_seconds: float = 300.0) -> None:
        self.republish_seconds = republish_seconds
        self._last: dict[str, tuple[bytes, float]] = {}

    def due(self, asset_id: str, payload: bytes, now: float) -> bool:
        last = self._last.get(asset_id)
        if last is None:
            return True
        last_payload, last_time = last
        if payload != last_payload:
            return True
        return (now - last_time) >= self.republish_seconds

    def mark_sent(self, asset_id: str, payload: bytes, now: float) -> None:
        self._last[asset_id] = (payload, now)

    def forget(self, asset_id: str) -> None:
        self._last.pop(asset_id, None)


# ---------------------------------------------------------------------------
# registry-sync: the registry as a compacted topic for the edges (ADR-0032 c).
# ---------------------------------------------------------------------------
SYNC_RECORD_VERSION = 1


def _rfc3339(moment) -> Optional[str]:
    """A timestamptz as RFC 3339 in UTC; None stays None."""
    if moment is None:
        return None
    if isinstance(moment, str):
        return moment
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


class _SyncPublisher:
    """Publishes registry rows to the compacted registry-sync topic.

    One record per asset, key = asset_id. The value is v1 JSON: v, asset_id,
    edge_id, region_id, assignment_source, assigned_at, assigned_by,
    observed_edge_id, divergent, platform_variant, rev. It carries no label
    and no releasability: an edge stamps its rows from its own declarations.

    rev is the publisher's epoch milliseconds, made strictly increasing per
    asset in memory (max(now_ms, last + 1)), so an edge can reject a record
    older than the one it holds. It is left out of the bytes the gate
    compares, or every record would look changed.
    """

    def __init__(self, producer, topic: str, republish_seconds: float = 300.0,
                 now_ms: Optional[Callable[[], int]] = None) -> None:
        self._producer = producer
        self.topic = topic
        self.gate = _PublishGate(republish_seconds)
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._last_rev: dict[str, int] = {}

    def _next_rev(self, asset_id: str) -> int:
        rev = max(self._now_ms(), self._last_rev.get(asset_id, -1) + 1)
        self._last_rev[asset_id] = rev
        return rev

    async def publish(self, row, now: float) -> None:
        """Send the row when it changed or republish_seconds have passed.
        Never raises: a failed send is logged and left unrecorded in the
        gate, so the next observation retries it."""
        if not self.topic:
            return
        record = {
            "v": SYNC_RECORD_VERSION,
            "asset_id": row.asset_id,
            "edge_id": row.edge_id,
            "region_id": row.region_id,
            "assignment_source": row.assignment_source,
            "assigned_at": _rfc3339(row.assigned_at),
            "assigned_by": row.assigned_by,
            "observed_edge_id": row.observed_edge_id,
            "divergent": row.divergent,
            "platform_variant": row.platform_variant,
        }
        comparable = json.dumps(record).encode("utf-8")
        if not self.gate.due(row.asset_id, comparable, now):
            return
        record["rev"] = self._next_rev(row.asset_id)
        try:
            # produces: "${ASSET_REGISTRY_SYNC_TOPIC:-registry-sync}"
            await self._producer.send(
                self.topic, key=row.asset_id,
                value=json.dumps(record).encode("utf-8"),
            )
        except Exception as exc:
            log.warning("registry-sync publish failed for %s: %s",
                        row.asset_id, exc)
        else:
            self.gate.mark_sent(row.asset_id, comparable, now)

    async def publish_tombstone(self, asset_id: str) -> None:
        """Delete the asset's record from the compacted topic: key = asset_id,
        value None. Nothing calls this yet; the service has no delete path."""
        if not self.topic:
            return
        self.gate.forget(asset_id)
        # produces: "${ASSET_REGISTRY_SYNC_TOPIC:-registry-sync}"
        await self._producer.send(self.topic, key=asset_id, value=None)


async def _handle_observation(
    raw: bytes,
    *,
    edge_id: str,
    static_region: Optional[str],
    output_topic: str,
    hq_producer,
    gate: _PublishGate,
    clock: Callable[[], float] = time.monotonic,
    sync: Optional[_SyncPublisher] = None,
    db=db,
    ea=ea,
) -> None:
    """Process one telemetry record: upsert always, publish when due."""
    event = _try_decode_event(raw)
    if event is None:
        # Couldn't extract asset_id -- skip silently. Unknown
        # shapes are noise here; the projector is the
        # authoritative consumer of EntityTelemetryEvent.
        return
    asset_id = event["asset_id"]
    lat = event.get("lat")
    lon = event.get("lon")

    # Run the configured assignment strategy. resolve_for()
    # always returns an EdgeAssignment -- the strategy chain
    # falls back to the configured fallback (typically
    # edge-unspecified / region-unspecified) when no strategy
    # in the chain succeeds.
    result = ea.resolve_for(
        asset_id=asset_id, lat=lat, lon=lon,
        handler_label=f"asset-registry/{edge_id}",
    )

    # Decide the assignment_source label for postgres. The chain
    # may have fired any strategy -- we map back to one of the
    # ADR-0028-defined source values for the registry row.
    method = result.derivation_basis.get("method", "")
    if method in ("nearest_fob",):
        proposed_source = "position"
    elif method == "static_map":
        # static_map is operator-supplied static config -- it
        # ARRIVES via YAML, not telemetry observation, so treat
        # it as a static assignment for priority purposes.
        proposed_source = "static"
    else:
        proposed_source = "unspecified"

    # Static region override for the "no overlay" path. When
    # edge_assignment hit its fallback (chain empty / no match)
    # and the operator provided a per-edge static_region, use
    # that instead of the configured fallback region. Marked as
    # "connection" source (priority between position and
    # unspecified) so a real overlay-driven assignment still
    # wins per ADR-0028.
    proposed_region = result.region_id
    if static_region and proposed_source == "unspecified":
        proposed_region = static_region
        proposed_source = "connection"

    try:
        row = await db.upsert_observation(
            asset_id=asset_id,
            observed_edge_id=edge_id,
            proposed_edge_id=result.edge_id,
            proposed_region_id=proposed_region,
            proposed_source=proposed_source,
            proposed_by=f"edge_assignment.yaml/{method}",
            originator_nation=event.get("originator_nation") or "",
            releasable_to=event.get("releasable_to") or [],
            platform_variant=event.get("platform_variant") or "",
        )
    except Exception as exc:
        log.error("upsert failed for %s: %s", asset_id, exc)
        return

    # Publish (on change, or every republish_seconds) to
    # asset-registry-events on HQ broker. Consumers
    # (cm-service, logistics-fusion, faust-regional source-app,
    # projector) subscribe to this topic to keep their caches
    # current per ADR-0028.
    payload = json.dumps({
        "asset_id": row.asset_id,
        "edge_id": row.edge_id,
        "region_id": row.region_id,
        "assignment_source": row.assignment_source,
        "observed_edge_id": row.observed_edge_id,
        "divergent": row.divergent,
        "platform_variant": row.platform_variant,
    }).encode("utf-8")
    now = clock()
    if gate.due(asset_id, payload, now):
        try:
            # produces: "${ASSET_REGISTRY_OUTPUT_TOPIC:-asset-registry-events}"
            await hq_producer.send(output_topic, key=asset_id, value=payload)
        except Exception as exc:
            # A failed publish is recoverable -- the row IS in
            # postgres; consumers will catch up at startup via the
            # bulk SELECT. Nothing was recorded in the gate, so the next
            # observation retries even if byte-identical, and the periodic
            # re-publish covers consumers that missed an event.
            log.warning("publish failed for %s: %s", asset_id, exc)
        else:
            gate.mark_sent(asset_id, payload, now)

    # The registry-sync record goes out after, and its failure cannot reach
    # the send above or the upsert: publish() does not raise.
    if sync is not None:
        await sync.publish(row, now)


# ---------------------------------------------------------------------------
# Per-edge App factory.
# ---------------------------------------------------------------------------
def make_edge_app(
    *,
    edge_id: str,
    edge_broker_url: str,
    input_topic: str,
    output_topic: str,
    hq_producer: _HqProducerService,
    web_port: int,
    static_region: Optional[str] = None,
    republish_seconds: float = 300.0,
    sync_topic: str = "",
) -> faust.App:
    """Build a Faust App bound to ONE edge broker.

    Reads telemetry-latest-state from that edge. For each event:
      * decode asset_id + (lat, lon)
      * run edge_assignment to compute proposed (edge_id, region_id)
      * upsert into asset_registry (postgres) per ADR-0028 priority rules
      * publish the resulting row to asset-registry-events on HQ, only
        when it changed or republish_seconds have passed (0 = always)
      * when sync_topic is set, also publish a v1 record to it (registry-sync)

    static_region: optional fallback region_id used when
    edge_assignment yields the configured fallback (no FOB list / no
    overlay). Lets OSS/demo deployments produce real region mappings
    without mounting an edge_assignment.yaml. A non-fallback strategy
    result always wins -- this is strictly a backstop for the
    "no overlay" path.
    """
    gate = _PublishGate(republish_seconds)
    sync = (_SyncPublisher(hq_producer, sync_topic, republish_seconds)
            if sync_topic else None)
    app_id = f"asset-registry-{edge_id}"
    app = faust.App(
        app_id,
        broker=f"kafka://{edge_broker_url}",
        store="memory://",
        value_serializer="raw",
        web_port=web_port,
    )
    in_topic = app.topic(input_topic, value_type=bytes)

    @app.agent(in_topic)
    async def on_telemetry(stream):
        async for raw in stream:
            await _handle_observation(
                raw,
                edge_id=edge_id,
                static_region=static_region,
                output_topic=output_topic,
                hq_producer=hq_producer,
                gate=gate,
                sync=sync,
            )

    # Faust requires agents to be named in the module scope so the
    # @app.agent decorator-registered function isn't garbage-collected.
    # Reference it on the app to keep the linter happy.
    app._registry_agent = on_telemetry  # type: ignore[attr-defined]
    return app
