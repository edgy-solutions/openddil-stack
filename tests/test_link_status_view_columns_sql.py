"""
Database test for schema/migrations/20261222000000_link_status_view_columns.sql:
rows written before it keep their values and get the new columns' defaults, the
three check constraints refuse values outside their lists, every listed value
is accepted, a second apply changes nothing, and a writer that names only the
old columns still works.

The postgres tests run only when OPENDDIL_TEST_PG_DSN is set and psql is on
PATH; otherwise they skip, and the skip reason names which is missing (CI sets
both and fails the job on any skip). Each runs the migration chain inside
BEGIN ... ROLLBACK (the files' own BEGIN; and COMMIT; lines removed), so the
database must hold none of the stack's tables to begin with, and nothing is
left behind.

The helpers are copied from tests/test_label_body_verify_sql.py, not imported.
Standard library plus pytest only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent
MIGRATIONS = REPO_ROOT / "schema" / "migrations"
MIGRATION = MIGRATIONS / "20261222000000_link_status_view_columns.sql"

OLD_COLUMNS = [
    "id", "link_state", "traffic", "declared_idle", "heartbeat_age_s",
    "last_heartbeat_at", "bridge_lag", "updated_at",
]

# What a row written before the migration holds in each new column, as the
# migration's ADD COLUMN lines say (NULL columns: None).
NEW_COLUMN_VALUES = {
    "parent_id": None,
    "bearer": "default",
    "vantage": "parent",
    "state": None,
    "reason": None,
    "last_heard_at": None,
    "backlog": -1,
    "loss_ratio": None,
    "throughput_bps": None,
    "decided_at": None,
    "imposed": [],
    "thresholds": None,
}


def _text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _checks() -> dict[str, tuple[str, list[str]]]:
    """{constraint name: (column, allowed values)}, parsed from the migration."""
    out = {}
    for m in re.finditer(
        r'ADD CONSTRAINT "(\w+)" CHECK \((\w+) IN \(([^)]*)\)\)', _text()
    ):
        out[m.group(1)] = (m.group(2), re.findall(r"'([^']*)'", m.group(3)))
    return out


def _values(column: str) -> list[str]:
    for col, vals in _checks().values():
        if col == column:
            return vals
    raise AssertionError("no check on " + column)


def _constraint(column: str) -> str:
    return next(n for n, (c, _) in _checks().items() if c == column)


def _pg_skip_reason() -> str | None:
    if not os.environ.get("OPENDDIL_TEST_PG_DSN"):
        return "OPENDDIL_TEST_PG_DSN is not set"
    if shutil.which("psql") is None:
        return "psql is not on PATH"
    return None


requires_pg = pytest.mark.skipif(_pg_skip_reason() is not None, reason=_pg_skip_reason() or "")


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _run_psql(script: str) -> subprocess.CompletedProcess:
    dsn = os.environ["OPENDDIL_TEST_PG_DSN"]
    fd, path = tempfile.mkstemp(suffix=".sql", text=False)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(script.encode("utf-8"))
        return subprocess.run(
            ["psql", "-X", "-q", "-A", "-t", "-F", "\t", "-d", dsn, "-f", path],
            capture_output=True, text=True, encoding="utf-8", timeout=180,
        )
    finally:
        os.unlink(path)


FRESH_GUARD = """
DO $guard$
BEGIN
  IF to_regclass('public.link_status') IS NOT NULL THEN
    RAISE EXCEPTION 'the test database is not empty: this test needs a fresh database';
  END IF;
END
$guard$;
"""


def _strip_txn(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").split("\n")
    return "\n".join(x for x in lines if x not in ("BEGIN;", "COMMIT;"))


def _before() -> str:
    files = sorted(f for f in MIGRATIONS.glob("*.sql") if f.name < MIGRATION.name)
    return "\n".join(_strip_txn(f).rstrip("\n") for f in files)


def _migration() -> str:
    return _strip_txn(MIGRATION)


def _attempt(tag: str, statement: str) -> str:
    """Run one statement in a sub-block; record 'ok' or the violated constraint."""
    return (
        "DO $att$ DECLARE c text; BEGIN BEGIN EXECUTE %s; "
        "INSERT INTO t_result VALUES (%s, 'ok'); "
        "EXCEPTION WHEN check_violation THEN "
        "GET STACKED DIAGNOSTICS c = CONSTRAINT_NAME; "
        "INSERT INTO t_result VALUES (%s, c); END; END $att$;"
    ) % (_lit(statement), _lit(tag), _lit(tag))


def _run(parts: list[str]) -> dict[str, list[str]]:
    script = "\n".join(
        ["\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, "CREATE TEMP TABLE t_result (tag text, v text);"]
        + parts
        + ["SELECT tag, v FROM t_result ORDER BY ctid;", "ROLLBACK;", ""]
    )
    proc = _run_psql(script)
    assert proc.returncode == 0, proc.stderr
    out: dict[str, list[str]] = {}
    for line in proc.stdout.splitlines():
        if line:
            tag, _, v = line.partition("\t")
            out.setdefault(tag, []).append(v)
    return out


def _snap(tag: str, id_: str) -> str:
    return "INSERT INTO t_result SELECT %s, to_jsonb(l)::text FROM link_status l WHERE id = %s;" % (_lit(tag), _lit(id_))


OLD_INSERT = (
    "INSERT INTO link_status (id, link_state, traffic, declared_idle, heartbeat_age_s, "
    "last_heartbeat_at, bridge_lag, updated_at) VALUES "
    "('link-a', 'up', 'active', false, 1.5, '2026-12-01 10:00:00+00', 3, '2026-12-01 10:00:01+00'), "
    "('link-b', 'idle', 'idle', true, NULL, NULL, -1, '2026-12-01 11:00:00+00');"
)


@requires_pg
def test_old_rows_keep_values_and_get_new_column_defaults():
    r = _run([
        _before(), OLD_INSERT, _snap("a0", "link-a"), _snap("b0", "link-b"),
        _migration(), _snap("a1", "link-a"), _snap("b1", "link-b"),
    ])
    for key in ("a", "b"):
        before = json.loads(r[key + "0"][0])
        after = json.loads(r[key + "1"][0])
        assert set(before) == set(OLD_COLUMNS)
        assert {k: after[k] for k in OLD_COLUMNS} == before
        assert {k: after[k] for k in after if k not in OLD_COLUMNS} == NEW_COLUMN_VALUES
    assert json.loads(r["a1"][0])["id"] == "link-a" and json.loads(r["b1"][0])["id"] == "link-b"


def test_lists_parsed_from_the_migration_are_not_empty():
    assert sorted(c for c, _ in _checks().values()) == ["reason", "state", "vantage"]
    for column in ("state", "reason", "vantage"):
        assert _values(column), column


@requires_pg
def test_values_outside_the_lists_are_refused_by_name():
    parts = [_before(), _migration(),
             "INSERT INTO link_status (id, link_state, traffic) VALUES ('base', 'up', 'active');"]
    expected = {}
    for column in ("state", "reason", "vantage"):
        for kind, stmt in (
            ("insert", "INSERT INTO link_status (id, link_state, traffic, %s) VALUES ('x-%s', 'up', 'active', 'bogus')" % (column, column)),
            ("update", "UPDATE link_status SET %s = 'bogus' WHERE id = 'base'" % column),
        ):
            tag = "%s-%s" % (column, kind)
            parts.append(_attempt(tag, stmt))
            expected[tag] = _constraint(column)
    r = _run(parts)
    assert {t: v[0] for t, v in r.items()} == expected


@requires_pg
def test_every_listed_value_is_accepted():
    parts = [_before(), _migration()]
    tags = []
    n = 0
    for column in ("state", "reason", "vantage"):
        for value in _values(column):
            n += 1
            tag = "%s=%s" % (column, value)
            tags.append(tag)
            parts.append(_attempt(tag, "INSERT INTO link_status (id, link_state, traffic, %s) VALUES ('v%d', 'up', 'active', %s)" % (column, n, _lit(value))))
    r = _run(parts)
    assert {t: v[0] for t, v in r.items()} == {t: "ok" for t in tags}


@requires_pg
def test_second_apply_fails_nothing_and_changes_nothing():
    # The migration is written to be re-runnable: IF NOT EXISTS on every column,
    # and each check added only when absent.
    shape = (
        "INSERT INTO t_result SELECT 'shape', (SELECT string_agg(column_name || ':' || data_type || ':' || is_nullable || ':' || coalesce(column_default, ''), ',' ORDER BY ordinal_position) "
        "FROM information_schema.columns WHERE table_name = 'link_status') || ';' || "
        "(SELECT string_agg(conname || '=' || pg_get_constraintdef(oid) || ':' || convalidated, ',' ORDER BY conname) FROM pg_constraint WHERE conrelid = 'public.link_status'::regclass);"
    )
    r = _run([
        _before(), OLD_INSERT, _migration(),
        "INSERT INTO link_status (id, link_state, traffic, state, reason, vantage, backlog) VALUES ('c', 'down', 'idle', 'down', 'silent', 'child', 7);",
        _snap("r0", "link-a"), _snap("c0", "c"), shape.replace("'shape'", "'s0'"),
        _migration(),
        _snap("r1", "link-a"), _snap("c1", "c"), shape.replace("'shape'", "'s1'"),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM link_status;",
    ])
    assert r["r0"] == r["r1"] and r["c0"] == r["c1"]
    assert r["s0"] == r["s1"] and r["s0"][0]
    assert r["n"] == ["3"]


@requires_pg
def test_old_shape_writer_still_works_after_the_migration():
    r = _run([
        _before(), _migration(),
        _attempt("old", "INSERT INTO link_status (id, link_state, traffic, declared_idle, heartbeat_age_s, last_heartbeat_at, bridge_lag) VALUES ('old', 'up', 'active', false, 2.0, now(), 0)"),
        "INSERT INTO t_result SELECT 'row', to_jsonb(l)::text FROM link_status l WHERE id = 'old';",
        _attempt("old-upsert", "INSERT INTO link_status (id, link_state, traffic) VALUES ('old', 'down', 'idle') ON CONFLICT (id) DO UPDATE SET link_state = EXCLUDED.link_state, traffic = EXCLUDED.traffic"),
        "INSERT INTO t_result SELECT 'row2', link_state FROM link_status WHERE id = 'old';",
    ])
    assert r["old"] == ["ok"] and r["old-upsert"] == ["ok"]
    row = json.loads(r["row"][0])
    assert {k: row[k] for k in NEW_COLUMN_VALUES} == NEW_COLUMN_VALUES
    assert r["row2"] == ["down"]
