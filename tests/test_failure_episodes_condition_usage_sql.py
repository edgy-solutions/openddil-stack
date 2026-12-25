"""
Tests for schema/migrations/20261224020000_failure_episodes_condition_usage.sql
and the matching failure_episodes block in schema/schema.hcl (ADR-0051
section 2: what an episode freezes when it opens).

Without a database: the file's shape (its own transaction and timeouts, two
nullable jsonb columns with no default, nothing else touched), that the
checksum file lists it after every earlier file, and that schema.hcl declares
the same two columns.

With a database: a row written before the migration keeps its values and reads
NULL in both columns, an object round-trips unchanged, SQL NULL stays distinct
from an empty object and from JSON null, a second apply changes nothing, and a
first-write-wins writer that names neither column still works.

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
MIGRATION = MIGRATIONS / "20261224020000_failure_episodes_condition_usage.sql"
CREATING = MIGRATIONS / "20261113000000_failure_episodes.sql"

NEW_NAMES = ["condition_ref", "usage_at_open"]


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
    assert stmts[3].startswith('ALTER TABLE "public"."failure_episodes"\n')
    lines = _text().split("\n")
    assert lines.count("BEGIN;") == 1 and lines.count("COMMIT;") == 1


def test_migration_adds_exactly_two_nullable_jsonb_columns_with_no_default():
    alter = _statements()[3]
    clauses = [c.strip().rstrip(",") for c in alter.split("\n")[1:]]
    assert clauses == ['ADD COLUMN IF NOT EXISTS "%s" jsonb NULL' % n for n in NEW_NAMES]
    assert len(re.findall(r"ADD COLUMN", alter)) == 2
    assert not re.search(r"\bDEFAULT\b|\bNOT NULL\b|\bCHECK\b", alter, re.I)


def test_migration_touches_only_failure_episodes_and_writes_no_rows():
    code = "\n".join(_code_lines())
    assert not re.search(r"\b(UPDATE|DROP|DELETE|INSERT|CREATE|TRUNCATE)\b", code, re.I)
    assert set(re.findall(r'"public"\."(\w+)"', code)) == {"failure_episodes"}
    assert len(re.findall(r"\bALTER TABLE\b", code, re.I)) == 1


def test_the_creating_migration_names_neither_column():
    """The two columns arrive only through this file, so a store that has not
    run it does not have them."""
    creating = CREATING.read_text(encoding="utf-8")
    for name in NEW_NAMES:
        assert name not in creating, name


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
    assert CREATING.name in before


def _hcl_table_block() -> str:
    text = SCHEMA_HCL.read_text(encoding="utf-8")
    start = text.index('table "failure_episodes" {')
    nxt = re.search(r'^table "', text[start + 1:], re.M)
    return text[start: start + 1 + nxt.start()] if nxt else text[start:]


def test_schema_hcl_declares_the_two_columns():
    block = _hcl_table_block()
    for name in NEW_NAMES:
        m = re.search(r'column "%s" \{(.*?)\n  \}' % name, block, re.S)
        assert m, name
        body = m.group(1)
        assert re.search(r"^\s*type\s*=\s*jsonb\s*$", body, re.M), name
        assert re.search(r"^\s*null\s*=\s*true\s*$", body, re.M), name
        assert "default" not in body, name


def test_schema_hcl_places_the_two_columns_directly_after_updated_at_in_order():
    # Later files may add columns after these two, so the place is counted
    # from updated_at, the creating file's last column, and not from the end.
    names = re.findall(r'column "(\w+)" \{', _hcl_table_block())
    at = names.index("updated_at")
    assert names[at + 1:at + 3] == NEW_NAMES
    assert len(names) == len(set(names))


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
  IF to_regclass('public.failure_episodes') IS NOT NULL THEN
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


def _snap(tag: str, episode_id: str) -> str:
    return (
        "INSERT INTO t_result SELECT %s, to_jsonb(t)::text "
        "FROM failure_episodes t WHERE episode_id = %s;" % (_lit(tag), _lit(episode_id))
    )


OLD_COLUMNS = (
    "episode_id, detected_at, asset_id, component, fault_code, cleared_at, cleared_by, resolution, "
    "sources, baseline_id, mod_compliance, originator_nation, releasable_to, edge_id, region_id, body_sha256"
)


def _old_values(episode_id: str, body: str = "aa") -> str:
    return (
        "(%s, '2026-12-01 10:00:00+00', 'asset-a', 'pump', 'F-1', '2026-12-01 11:00:00+00', 'crew', 'fixed', "
        "'[\"manual\"]', 'baseline-1', '[]', 'AAA', '{BBB}', 'edge-a', NULL, %s)" % (_lit(episode_id), _lit(body))
    )


def _old_insert(episode_id: str, body: str = "aa") -> str:
    """The writer's statement as it is for a record with neither key: it names
    neither new column, and the first write wins."""
    return (
        "INSERT INTO failure_episodes (%s) VALUES %s ON CONFLICT (episode_id, detected_at) DO NOTHING;"
        % (OLD_COLUMNS, _old_values(episode_id, body))
    )


CONDITION = {
    "read_at_ns": 1764583200000000000,
    "windows": {"status": "copied", "values": {"fluid_trends": {"oil": [1.5, None, "x"]}, "window_duration_seconds": 3600}},
    "latest": {"status": "withheld", "reason": "label_differs"},
}
USAGE = {
    "read_at_ns": 1764583200000000000,
    "as_of_ns": 1764583199000000000,
    "meters": {"count:rounds": {"status": "read", "value": 12}, "count:moves": {"status": "not_read", "reason": "store_error"}},
}


def _new_insert(episode_id: str, condition: str, usage: str) -> str:
    return (
        "INSERT INTO failure_episodes (%s, condition_ref, usage_at_open) VALUES %s "
        "ON CONFLICT (episode_id, detected_at) DO NOTHING;"
        % (OLD_COLUMNS, _old_values(episode_id)[:-1] + ", %s, %s)" % (condition, usage))
    )


def _json_lit(obj) -> str:
    return _lit(json.dumps(obj)) + "::jsonb"


@requires_pg
def test_old_rows_keep_values_and_read_null_in_the_new_columns():
    r = _run([
        _before(), _old_insert("ep-a"), _snap("a0", "ep-a"),
        _migration(), _snap("a1", "ep-a"),
        "INSERT INTO t_result SELECT 'sqlnull', (condition_ref IS NULL AND usage_at_open IS NULL)::text "
        "FROM failure_episodes WHERE episode_id = 'ep-a';",
    ])
    before = json.loads(r["a0"][0])
    after = json.loads(r["a1"][0])
    assert before["episode_id"] == "ep-a" and len(before) == 19
    assert not set(NEW_NAMES) & set(before)
    assert {k: after[k] for k in before} == before
    assert {k: after[k] for k in after if k not in before} == {n: None for n in NEW_NAMES}
    assert r["sqlnull"] == ["true"]


@requires_pg
def test_objects_round_trip_and_null_is_not_an_empty_object():
    kinds = (
        "INSERT INTO t_result SELECT 'k:' || episode_id, "
        "coalesce(jsonb_typeof(condition_ref), 'SQLNULL') || '/' || coalesce(jsonb_typeof(usage_at_open), 'SQLNULL') "
        "FROM failure_episodes ORDER BY episode_id;"
    )
    r = _run([
        _before(), _migration(),
        _new_insert("ep-both", _json_lit(CONDITION), _json_lit(USAGE)),
        _new_insert("ep-cond", _json_lit(CONDITION), "NULL"),
        _new_insert("ep-usage", "NULL", _json_lit(USAGE)),
        _new_insert("ep-empty", "'{}'::jsonb", "'{}'::jsonb"),
        _new_insert("ep-jnull", "'null'::jsonb", "'null'::jsonb"),
        _old_insert("ep-none"),
        _snap("both", "ep-both"), _snap("cond", "ep-cond"), _snap("usage", "ep-usage"),
        kinds,
        "INSERT INTO t_result SELECT 'isnull', string_agg(episode_id, ',' ORDER BY episode_id) "
        "FROM failure_episodes WHERE condition_ref IS NULL;",
    ])
    both = json.loads(r["both"][0])
    assert both["condition_ref"] == CONDITION and both["usage_at_open"] == USAGE
    cond = json.loads(r["cond"][0])
    assert cond["condition_ref"] == CONDITION and cond["usage_at_open"] is None
    usage = json.loads(r["usage"][0])
    assert usage["condition_ref"] is None and usage["usage_at_open"] == USAGE
    assert r["k:ep-both"] == ["object/object"]
    assert r["k:ep-cond"] == ["object/SQLNULL"]
    assert r["k:ep-usage"] == ["SQLNULL/object"]
    # Three kinds of nothing, each distinct. An empty object is an object. A
    # stored JSON null is a value: its type is 'null' and IS NULL is false for
    # it, so it is not in the last list. SQL NULL is the missing value: the
    # writer named no such column, as for a record without the key.
    assert r["k:ep-empty"] == ["object/object"]
    assert r["k:ep-jnull"] == ["null/null"]
    assert r["k:ep-none"] == ["SQLNULL/SQLNULL"]
    assert r["isnull"] == ["ep-none,ep-usage"]


@requires_pg
def test_second_apply_fails_nothing_and_changes_nothing():
    shape = (
        "INSERT INTO t_result SELECT 'shape', (SELECT string_agg(column_name || ':' || data_type || ':' || is_nullable || ':' || coalesce(column_default, ''), ',' ORDER BY ordinal_position) "
        "FROM information_schema.columns WHERE table_name = 'failure_episodes');"
    )
    r = _run([
        _before(), _old_insert("ep-a"), _migration(),
        _new_insert("ep-b", _json_lit(CONDITION), _json_lit(USAGE)),
        _snap("a0", "ep-a"), _snap("b0", "ep-b"), shape.replace("'shape'", "'s0'"),
        _migration(),
        _snap("a1", "ep-a"), _snap("b1", "ep-b"), shape.replace("'shape'", "'s1'"),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM failure_episodes;",
    ])
    assert r["a0"] == r["a1"] and r["b0"] == r["b1"]
    assert r["s0"] == r["s1"] and r["s0"][0]
    assert r["s0"][0].endswith(",condition_ref:jsonb:YES:,usage_at_open:jsonb:YES:")
    assert json.loads(r["b1"][0])["condition_ref"] == CONDITION
    assert r["n"] == ["2"]


@requires_pg
def test_writer_that_names_neither_column_works_before_and_after_and_first_write_wins():
    r = _run([
        _before(),
        _old_insert("ep-old"),
        "INSERT INTO t_result SELECT 'n0', count(*)::text FROM failure_episodes;",
        _migration(),
        _old_insert("ep-new"),
        _snap("new", "ep-new"),
        # A replay of either episode, now carrying the objects, changes nothing.
        _new_insert("ep-old", _json_lit(CONDITION), _json_lit(USAGE)),
        _new_insert("ep-new", _json_lit(CONDITION), _json_lit(USAGE)),
        _snap("old1", "ep-old"), _snap("new1", "ep-new"),
        "INSERT INTO t_result SELECT 'n1', count(*)::text FROM failure_episodes;",
    ])
    assert r["n0"] == ["1"] and r["n1"] == ["2"]
    new = json.loads(r["new"][0])
    assert {k: new[k] for k in NEW_NAMES} == {n: None for n in NEW_NAMES}
    assert r["new1"] == r["new"]
    assert {k: json.loads(r["old1"][0])[k] for k in NEW_NAMES} == {n: None for n in NEW_NAMES}
