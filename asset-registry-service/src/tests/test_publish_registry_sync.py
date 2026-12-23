"""Registry rows publish to the compacted registry-sync topic.

Drives registry_app with fakes (no Faust, no postgres, no Kafka): a fixed-row
db, a recording producer, a fixed assignment result and injectable clocks.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from asset_registry_service.registry_app import (
    _PublishGate, _SyncPublisher, _handle_observation,
)

REPUBLISH = 300.0
KEYS = {"v", "asset_id", "edge_id", "region_id", "assignment_source", "assigned_at",
        "assigned_by", "observed_edge_id", "divergent", "platform_variant", "rev"}
ASSIGNED = datetime(2026, 12, 1, 12, 30, 0, 250000, tzinfo=timezone(timedelta(hours=2)))


def _raw(asset_id: str) -> bytes:
    return json.dumps({
        "asset": {"asset_id": asset_id},
        "kinematics": {"position": {"wgs84": {"lat": 1.0, "lon": 2.0}}},
    }).encode("utf-8")


class FakeDb:
    def __init__(self, **overrides):
        self.overrides = overrides
        self.calls = 0

    async def upsert_observation(self, *, asset_id, **_kw):
        self.calls += 1
        row = dict(
            asset_id=asset_id, edge_id="edge-t", region_id="region-t",
            assignment_source="position", assigned_by="edge_assignment.yaml/nearest_fob",
            assigned_at=ASSIGNED, observed_edge_id="edge-t", divergent=False,
            platform_variant="v1",
        )
        row.update(self.overrides)
        return SimpleNamespace(**row)


class FakeEa:
    @staticmethod
    def resolve_for(*, asset_id, lat, lon, handler_label):
        return SimpleNamespace(
            region_id="region-t", edge_id="edge-t",
            derivation_basis={"method": "fallback"},
        )


class FakeProducer:
    """Records every send; fails the sends to `fail_topic`."""
    def __init__(self, fail_topic=None):
        self.sent = []
        self.fail_topic = fail_topic

    async def send(self, topic, key, value):
        if topic == self.fail_topic:
            raise RuntimeError("broker down")
        self.sent.append((topic, key, value))

    def on(self, topic):
        return [s for s in self.sent if s[0] == topic]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Ms:
    """Epoch milliseconds that can stand still."""
    def __init__(self, ms=1_800_000_000_000):
        self.ms = ms

    def __call__(self):
        return self.ms


def _sync(producer, ms=None, topic="sync", republish=REPUBLISH):
    return _SyncPublisher(producer, topic, republish, now_ms=ms or Ms())


async def _feed(producer, gate, clock, sync, asset_id="dis:9:9:1", db=None):
    await _handle_observation(
        _raw(asset_id), edge_id="edge-t", static_region=None,
        output_topic="out", hq_producer=producer, gate=gate, clock=clock,
        sync=sync, db=db or FakeDb(), ea=FakeEa,
    )


async def test_key_is_the_asset_id_utf8_and_the_value_has_exactly_the_keys():
    p = FakeProducer()
    await _feed(p, _PublishGate(REPUBLISH), Clock(), _sync(p), asset_id="dis:9:9:é")
    topic, key, value = p.on("sync")[0]
    assert key == "dis:9:9:é"
    assert set(json.loads(value.decode("utf-8"))) == KEYS
    assert isinstance(value, bytes)


async def test_no_label_or_releasability_field_is_carried():
    p = FakeProducer()
    await _feed(p, _PublishGate(REPUBLISH), Clock(), _sync(p))
    record = json.loads(p.on("sync")[0][2])
    for k in ("label_key", "label", "label_declared_under", "originator_nation", "releasable_to"):
        assert k not in record


async def test_values_match_the_row():
    p = FakeProducer()
    await _feed(p, _PublishGate(REPUBLISH), Clock(), _sync(p, Ms(1_800_000_000_123)),
                db=FakeDb(divergent=True, observed_edge_id="edge-x"))
    assert json.loads(p.on("sync")[0][2]) == {
        "v": 1, "asset_id": "dis:9:9:1", "edge_id": "edge-t", "region_id": "region-t",
        "assignment_source": "position", "assigned_at": "2026-12-01T10:30:00.250000Z",
        "assigned_by": "edge_assignment.yaml/nearest_fob", "observed_edge_id": "edge-x",
        "divergent": True, "platform_variant": "v1", "rev": 1_800_000_000_123,
    }


async def test_rev_strictly_increases_for_one_key_within_one_millisecond():
    p, c = FakeProducer(), Clock()
    s = _sync(p, Ms(), republish=0)  # the clock never moves; every record is due
    g = _PublishGate(0)
    for _ in range(4):
        await _feed(p, g, c, s)
    revs = [json.loads(v)["rev"] for _, _, v in p.on("sync")]
    assert revs == [1_800_000_000_000 + i for i in range(4)]


async def test_rev_follows_the_clock_when_it_is_ahead_and_keys_are_independent():
    ms = Ms()
    s = _sync(FakeProducer(), ms)
    assert [s._next_rev("a"), s._next_rev("a")] == [ms.ms, ms.ms + 1]
    ms.ms += 1000
    assert s._next_rev("a") == ms.ms
    assert s._next_rev("b") == ms.ms


async def test_the_gate_suppresses_an_unchanged_record_until_the_republish_interval():
    p, c = FakeProducer(), Clock()
    s, g = _sync(p, Ms()), _PublishGate(REPUBLISH)
    await _feed(p, g, c, s)
    await _feed(p, g, c, s)
    assert len(p.on("sync")) == 1
    c.t += REPUBLISH
    await _feed(p, g, c, s)
    assert len(p.on("sync")) == 2


async def test_a_changed_row_publishes_again():
    p, c = FakeProducer(), Clock()
    s, g = _sync(p, Ms()), _PublishGate(REPUBLISH)
    await _feed(p, g, c, s)
    await _feed(p, g, c, s, db=FakeDb(divergent=True))
    assert len(p.on("sync")) == 2


async def test_the_sync_record_goes_out_even_when_the_events_gate_suppresses_the_event():
    p, c = FakeProducer(), Clock()
    g = _PublishGate(REPUBLISH)
    s = _sync(p, Ms())
    await _feed(p, g, c, s)
    s2 = _sync(p, Ms(), topic="sync2")  # a sync publisher that has not seen the asset
    await _feed(p, g, c, s2)
    assert len(p.on("out")) == 1 and len(p.on("sync2")) == 1


async def test_an_empty_topic_sends_nothing_to_it():
    p, c = FakeProducer(), Clock()
    s = _sync(p, topic="")
    await _feed(p, _PublishGate(REPUBLISH), c, s)
    await s.publish_tombstone("dis:9:9:1")
    assert [t for t, _, _ in p.sent] == ["out"]


async def test_no_sync_publisher_leaves_the_event_alone():
    p = FakeProducer()
    await _feed(p, _PublishGate(REPUBLISH), Clock(), None)
    assert [t for t, _, _ in p.sent] == ["out"]


async def test_the_tombstone_is_the_encoded_key_with_no_value():
    p = FakeProducer()
    await _sync(p).publish_tombstone("dis:9:9:é")
    assert p.sent == [("sync", "dis:9:9:é", None)]


async def test_a_tombstone_makes_the_next_unchanged_row_publish_again():
    p, c = FakeProducer(), Clock()
    s, g = _sync(p, Ms()), _PublishGate(REPUBLISH)
    await _feed(p, g, c, s)
    await s.publish_tombstone("dis:9:9:1")
    await _feed(p, g, c, s)
    assert [v is None for _, _, v in p.on("sync")] == [False, True, False]


async def test_a_sync_failure_leaves_the_existing_send_the_upsert_and_its_gate_as_before():
    p, c = FakeProducer(fail_topic="sync"), Clock()
    g, s, db = _PublishGate(REPUBLISH), _sync(p, Ms()), FakeDb()
    await _feed(p, g, c, s, db=db)  # must not raise
    assert db.calls == 1
    assert len(p.on("out")) == 1
    # The existing event is recorded as sent: a repeat is suppressed ...
    await _feed(p, g, c, s, db=db)
    assert len(p.on("out")) == 1
    # ... while the failed sync record was not recorded, so it is retried.
    p.fail_topic = None
    await _feed(p, g, c, s, db=db)
    assert len(p.on("sync")) == 1 and len(p.on("out")) == 1


async def test_an_events_failure_does_not_stop_the_sync_record():
    p, c = FakeProducer(fail_topic="out"), Clock()
    await _feed(p, _PublishGate(REPUBLISH), c, _sync(p, Ms()))
    assert p.on("out") == [] and len(p.on("sync")) == 1
