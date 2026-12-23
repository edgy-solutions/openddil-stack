"""Declarations the agent reads and does not write are counted by reason (identity_store.dropped_declarations)."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

import asyncpg
import pytest

from asset_registry_service import identity_store

from .identity_support import SKIP_REASON, TEST_DSN, pg_dsn, run_pg  # noqa: F401  (session fixture)
from .test_asset_identity_store import TIER, decl


@pytest.fixture(autouse=True)
def _zero_counts():
    for reason in getattr(identity_store, "_dropped", {}):
        identity_store._dropped[reason] = 0
    yield


def delta(**expected):
    base = {"retries_exhausted": 0, "not_a_declaration": 0, "bad_record": 0}
    base.update(expected)
    return base


class _Conn:
    def __init__(self, exc):
        self.exc = exc

    async def fetch(self, *a):
        raise self.exc

    fetchrow = fetch

    @asynccontextmanager
    async def transaction(self):
        yield


class _Pool:
    """Every attempt raises `exc`."""

    def __init__(self, exc):
        self.exc = exc
        self.acquired = 0

    @asynccontextmanager
    async def acquire(self):
        self.acquired += 1
        yield _Conn(self.exc)


def test_counts_start_at_zero_and_are_a_copy():
    got = identity_store.dropped_declarations()
    assert got == delta()
    got["bad_record"] = 99
    assert identity_store.dropped_declarations() == delta()


def test_retries_exhausted_counts_once_and_the_error_line_carries_it(caplog):
    pool = _Pool(asyncpg.UniqueViolationError("race"))
    with caplog.at_level(logging.INFO, logger=identity_store.log.name):
        out = asyncio.run(identity_store.process_declaration(decl(1), tier=TIER, pool=pool))
    assert out.kind == "retries_exhausted"
    assert pool.acquired == identity_store.MAX_ATTEMPTS
    assert identity_store.dropped_declarations() == delta(retries_exhausted=1)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "retries_exhausted count 1" in errors[0].getMessage()
    asyncio.run(identity_store.process_declaration(decl(2), tier=TIER, pool=pool))
    assert identity_store.dropped_declarations() == delta(retries_exhausted=2)


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'{"asset_id": 7}'])
def test_not_a_declaration_counts_once(raw, caplog):
    with caplog.at_level(logging.WARNING, logger=identity_store.log.name):
        assert asyncio.run(identity_store.handle_declaration(raw, tier=TIER, pool=_Pool(AssertionError()))) is None
    assert identity_store.dropped_declarations() == delta(not_a_declaration=1)
    assert "not_a_declaration count 1" in caplog.records[-1].getMessage()


def test_bad_record_counts_once(caplog):
    pool = _Pool(ValueError("bad content"))
    with caplog.at_level(logging.WARNING, logger=identity_store.log.name):
        assert asyncio.run(identity_store.handle_declaration(b'{"asset_id": "urn:test:a"}', tier=TIER, pool=pool)) is None
    assert identity_store.dropped_declarations() == delta(bad_record=1)
    assert "bad_record count 1" in caplog.records[-1].getMessage()


def test_store_failure_raises_and_counts_nothing():
    pool = _Pool(ConnectionError("store away"))
    with pytest.raises(ConnectionError):
        asyncio.run(identity_store.handle_declaration(b'{"asset_id": "urn:test:a"}', tier=TIER, pool=pool))
    assert identity_store.dropped_declarations() == delta()


requires_pg = pytest.mark.skipif(not TEST_DSN, reason=SKIP_REASON)


@requires_pg
def test_written_declarations_add_nothing(pg_dsn):
    async def go(pool):
        kinds = []
        for rec in (decl(1), decl(1), decl(1, serial=False, uii=True, asset_id="urn:test:other")):
            kinds.append((await identity_store.process_declaration(rec, tier=TIER, pool=pool)).kind)
        raw = b'{"asset_id": "urn:test:asset-0002", "serial": "SN-TEST-0002"}'
        kinds.append((await identity_store.handle_declaration(raw, tier=TIER, pool=pool)).kind)
        return kinds

    kinds = run_pg(pg_dsn, go)
    assert "mint" in kinds and "replay" in kinds
    assert identity_store.dropped_declarations() == delta()
