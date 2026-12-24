"""
Tests for schema/migrations/20261224010000_telemetry_emitting_launcher_raised.sql
and the matching telemetry_latest_state block in schema/schema.hcl.

Without a database: the file's shape (its own transaction and timeouts, four
nullable columns with no default, nothing else touched), that the checksum
file lists it after every earlier file, and that schema.hcl declares the same
four columns.

With a database: a row written before the migration keeps its values and reads
NULL in all four columns, true, false and NULL each round-trip, a second apply
changes nothing, and a writer that does not name the new columns still works.

The postgres tests run only when OPENDDIL_TEST_PG_DSN is set and psql is on
PATH; otherwise they skip, and the skip reason names which is missing (CI sets
both and fails the job on any skip). Each runs the migration chain inside
BEGIN ... ROLLBACK (the files' own BEGIN; and COMMIT; lines removed), so the
database must hold none of the stack's tables to begin with, and nothing is
left behind.

The database helpers are local to this file, not imported. Standard library
plus pytest only.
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
SCHEMA_HCL = REPO_ROOT / "schema" / "schema.hcl"
MIGRATION = MIGRATIONS / "20261224010000_telemetry_emitting_launcher_raised.sql"

NEW_COLUMNS = [
    ("emitting", "boolean"),
    ("emitting_at", "timestamptz"),
    ("launcher_raised", "boolean"),
    ("launcher_raised_at", "timestamptz"),
]
NEW_NAMES = [n for n, _ in NEW_COLUMNS]


def _text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _code_lines() -> list[str]:
    """The migration's lines with comments and blanks removed."""
    out = []
    for line in _text().splitlines():
        line = line.split("--", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _statements() -> list[str]:
    return [s.strip() for s in "\n".join(_code_lines()).split(";") if s.strip()]


# ---------------------------------------------------------------------------
# Postgres-free tests
# ---------------------------------------------------------------------------

def test_migration_owns_its_transaction_and_timeouts():
    stmts = _statements()
    assert stmts[0] == "BEGIN"
    assert stmts[1] == "SET LOCAL lock_timeout = '5s'"
    assert stmts[2] == "SET LOCAL statement_timeout = '60s'"
    assert stmts[-1] == "COMMIT"
    assert len(stmts) == 5
    assert stmts[3].startswith('ALTER TABLE "public"."telemetry_latest_state"')


def test_migration_adds_exactly_four_nullable_columns_with_no_default():
    alter = _statements()[3]
    clauses = [c.strip() for c in alter.split("\n")[1:]]
    clauses = [c.rstrip(",") for c in clauses]
    assert clauses == [
        'ADD COLUMN IF NOT EXISTS "%s" %s NULL' % (n, t) for n, t in NEW_COLUMNS
    ]
    assert len(re.findall(r"ADD COLUMN", alter)) == 4
    assert not re.search(r"\bDEFAULT\b|\bNOT NULL\b|\bCHECK\b", alter, re.I)


def test_migration_touches_only_telemetry_latest_state_and_writes_no_rows():
    code = "\n".join(_code_lines())
    assert not re.search(r"\b(UPDATE|DROP|DELETE|INSERT|CREATE|TRUNCATE)\b", code, re.I)
    assert set(re.findall(r'"public"\."(\w+)"', code)) == {"telemetry_latest_state"}
    assert len(re.findall(r"\bALTER TABLE\b", code, re.I)) == 1


def test_migration_is_in_atlas_sum_after_every_earlier_file():
    """Later migrations may follow this one, so nothing here says it is the
    newest. What holds for good: the checksum file lists it, and every
    file listed before it sorts before it."""
    lines = (MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    names = [x.split(" ", 1)[0] for x in lines[1:] if x.strip()]
    assert MIGRATION.name in names
    before = names[: names.index(MIGRATION.name)]
    assert before
    assert all(n < MIGRATION.name for n in before)


def _hcl_table_block() -> str:
    text = SCHEMA_HCL.read_text(encoding="utf-8")
    start = text.index('table "telemetry_latest_state" {')
    nxt = re.search(r'^table "', text[start + 1:], re.M)
    return text[start: start + 1 + nxt.start()] if nxt else text[start:]


def test_schema_hcl_declares_the_four_columns():
    block = _hcl_table_block()
    for name, typ in NEW_COLUMNS:
        m = re.search(r'column "%s" \{(.*?)\n  \}' % name, block, re.S)
        assert m, name
        body = m.group(1)
        assert re.search(r"^\s*type\s*=\s*%s\s*$" % typ, body, re.M), name
        assert re.search(r"^\s*null\s*=\s*true\s*$", body, re.M), name
        assert "default" not in body, name


def test_schema_hcl_places_the_four_columns_after_posture_since_in_order():
    block = _hcl_table_block()
    names = re.findall(r'column "(\w+)"', block)
    i = names.index("posture_since")
    assert names[i + 1: i + 5] == NEW_NAMES


# ---------------------------------------------------------------------------
# Postgres tests
# ---------------------------------------------------------------------------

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
  IF to_regclass('public.telemetry_latest_state') IS NOT NULL THEN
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


def _snap(tag: str, asset_id: str) -> str:
    return (
        "INSERT INTO t_result SELECT %s, to_jsonb(t)::text "
        "FROM telemetry_latest_state t WHERE asset_id = %s;" % (_lit(tag), _lit(asset_id))
    )


OLD_INSERT = (
    "INSERT INTO telemetry_latest_state (asset_id, callsign, force_id, posture_status, posture_since) VALUES "
    "('asset-a', 'alpha', 'blue', 'moving', '2026-12-01 10:00:00+00'), "
    "('asset-b', NULL, NULL, 'emplaced', NULL);"
)


@requires_pg
def test_old_rows_keep_values_and_read_null_in_the_new_columns():
    r = _run([
        _before(), OLD_INSERT, _snap("a0", "asset-a"), _snap("b0", "asset-b"),
        _migration(), _snap("a1", "asset-a"), _snap("b1", "asset-b"),
    ])
    for key in ("a", "b"):
        before = json.loads(r[key + "0"][0])
        after = json.loads(r[key + "1"][0])
        assert not set(NEW_NAMES) & set(before)
        assert {k: after[k] for k in before} == before
        assert {k: after[k] for k in after if k not in before} == {n: None for n in NEW_NAMES}


@requires_pg
def test_true_false_and_null_round_trip():
    cases = {
        "tt": ("true", "true"), "ff": ("false", "false"), "nn": ("NULL", "NULL"),
        "tf": ("true", "false"), "fn": ("false", "NULL"), "nt": ("NULL", "true"),
    }
    parts = [_before(), _migration()]
    for asset, (e, l) in cases.items():
        parts.append(
            "INSERT INTO telemetry_latest_state (asset_id, emitting, emitting_at, launcher_raised, launcher_raised_at) "
            "VALUES (%s, %s, CASE WHEN %s IS NULL THEN NULL ELSE '2026-12-02 00:00:00+00'::timestamptz END, "
            "%s, CASE WHEN %s IS NULL THEN NULL ELSE '2026-12-03 00:00:00+00'::timestamptz END);"
            % (_lit(asset), e, e, l, l)
        )
        parts.append(_snap(asset, asset))
    r = _run(parts)
    for asset, (e, l) in cases.items():
        row = json.loads(r[asset][0])
        want = {"true": True, "false": False, "NULL": None}
        assert row["emitting"] is want[e], asset
        assert row["launcher_raised"] is want[l], asset
        assert (row["emitting_at"] is None) == (want[e] is None), asset
        assert (row["launcher_raised_at"] is None) == (want[l] is None), asset
    # An update from false to NULL stays NULL, and NULL to false stays false.
    r = _run([
        _before(), _migration(),
        "INSERT INTO telemetry_latest_state (asset_id, emitting, launcher_raised) VALUES ('u', false, NULL);",
        "INSERT INTO t_result SELECT 'e0', coalesce(emitting::text, 'null') || '/' || coalesce(launcher_raised::text, 'null') FROM telemetry_latest_state WHERE asset_id = 'u';",
        "UPDATE telemetry_latest_state SET emitting = NULL, launcher_raised = false WHERE asset_id = 'u';",
        "INSERT INTO t_result SELECT 'e1', coalesce(emitting::text, 'null') || '/' || coalesce(launcher_raised::text, 'null') FROM telemetry_latest_state WHERE asset_id = 'u';",
    ])
    assert r["e0"] == ["false/null"] and r["e1"] == ["null/false"]


@requires_pg
def test_second_apply_fails_nothing_and_changes_nothing():
    shape = (
        "INSERT INTO t_result SELECT 'shape', (SELECT string_agg(column_name || ':' || data_type || ':' || is_nullable || ':' || coalesce(column_default, ''), ',' ORDER BY ordinal_position) "
        "FROM information_schema.columns WHERE table_name = 'telemetry_latest_state');"
    )
    r = _run([
        _before(), OLD_INSERT, _migration(),
        "INSERT INTO telemetry_latest_state (asset_id, emitting, emitting_at, launcher_raised) VALUES ('c', true, '2026-12-02 00:00:00+00', false);",
        _snap("a0", "asset-a"), _snap("c0", "c"), shape.replace("'shape'", "'s0'"),
        _migration(),
        _snap("a1", "asset-a"), _snap("c1", "c"), shape.replace("'shape'", "'s1'"),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM telemetry_latest_state;",
    ])
    assert r["a0"] == r["a1"] and r["c0"] == r["c1"]
    assert r["s0"] == r["s1"] and r["s0"][0]
    assert r["n"] == ["3"]


@requires_pg
def test_old_shape_writer_still_works_after_the_migration():
    r = _run([
        _before(), _migration(),
        "INSERT INTO telemetry_latest_state (asset_id, callsign, posture_status) VALUES ('old', 'x', 'moving');",
        "INSERT INTO t_result SELECT 'row', to_jsonb(t)::text FROM telemetry_latest_state t WHERE asset_id = 'old';",
        "INSERT INTO telemetry_latest_state (asset_id, callsign) VALUES ('old', 'y') ON CONFLICT (asset_id) DO UPDATE SET callsign = EXCLUDED.callsign;",
        "INSERT INTO t_result SELECT 'row2', callsign FROM telemetry_latest_state WHERE asset_id = 'old';",
    ])
    row = json.loads(r["row"][0])
    assert {k: row[k] for k in NEW_NAMES} == {n: None for n in NEW_NAMES}
    assert row["callsign"] == "x" and row["posture_status"] == "moving"
    assert r["row2"] == ["y"]
