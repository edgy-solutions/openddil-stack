"""
asset_declaration_history, asset_declaration.amend_reason and the widened source
checks: schema/migrations/20261204000000_asset_declaration_history.sql, whose
design is DRAFT-DESIGN-first-dimension-slice sections 2.4 and 10.5.

The postgres tests skip without OPENDDIL_TEST_PG_DSN and psql, exactly as
tests/test_label_body_verify_sql.py skips (CI fails the job on any skip). Each
runs the whole chain inside BEGIN ... ROLLBACK through that file's helpers.

ARCHIVE_UPSERT is the projector's statement (openddil-projector,
src/persistence/postgres.py, Write.archive_to) with its placeholders named.

Fixtures use invented values only.
"""
from __future__ import annotations

import importlib.util
import os
import re
import subprocess
import time
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_hist", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

MIGRATION = lbv.MIGRATIONS / "20261204000000_asset_declaration_history.sql"
HIST = "asset_declaration_history"
COLUMNS = ["asset_id", "serial", "unit", "originator_nation", "releasable_to", "baseline_id", "declared_by",
           "declared_at", "source", "edge_id", "region_id", "owning_tier", "dims", "declared_under", "amend_reason"]


def _code() -> str:
    return "\n".join(x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))


def _values(at: str, dims, source: str = "declare", reason: str | None = None, asset: str = "A1",
            serial: str | None = "S1") -> dict[str, str]:
    q = lbv._lit
    return {"asset_id": q(asset), "serial": q(serial), "unit": q("unit-1"), "originator_nation": q("ATL"),
            "releasable_to": "ARRAY['BDR']::text[]", "baseline_id": "NULL", "declared_by": q("person-1"),
            "declared_at": q(at) + "::timestamptz", "source": q(source), "edge_id": q("edge-01"),
            "region_id": "NULL", "owning_tier": q("edge"), "dims": "NULL::jsonb" if dims is None else lbv._jb(dims),
            "declared_under": "NULL" if dims is None else q(lbv.POLICY_2), "amend_reason": q(reason),
            "updated_at": "now()"}


def _archive_upsert(v: dict[str, str]) -> str:
    cols = list(v)
    copied = [c for c in cols if c != "updated_at"]
    t = "asset_declaration"
    return ('WITH arch AS (INSERT INTO "%s" (%s, "replaced_at") SELECT %s, now() FROM "%s" '
            'WHERE "%s"."asset_id" = %s AND "%s"."declared_at" < %s ON CONFLICT DO NOTHING) '
            'INSERT INTO "%s" (%s) VALUES (%s) ON CONFLICT ("asset_id") DO UPDATE SET %s;' % (
                HIST, ", ".join('"%s"' % c for c in copied), ", ".join('"%s"."%s"' % (t, c) for c in copied), t,
                t, v["asset_id"], t, v["declared_at"],
                t, ", ".join('"%s"' % c for c in cols), ", ".join(v[c] for c in cols),
                ", ".join('"%s" = EXCLUDED."%s"' % (c, c) for c in cols if c != "asset_id")))


def _hist(tag: str) -> str:
    return ("SELECT %s, asset_id, to_char(declared_at AT TIME ZONE 'UTC', 'HH24:MI'), coalesce(dims::text, '-'), source, "
            "coalesce(amend_reason, '-') FROM %s ORDER BY asset_id, declared_at;" % (lbv._lit(tag), HIST))


def _now(tag: str) -> str:
    return ("SELECT %s, to_char(declared_at AT TIME ZONE 'UTC', 'HH24:MI'), coalesce(dims::text, '-'), source, "
            "coalesce(amend_reason, '-') FROM asset_declaration WHERE asset_id = 'A1';" % lbv._lit(tag))


T1, T2, T3 = ("2026-12-01T0%d:00:00Z" % h for h in (1, 2, 3))


# --- offline ---------------------------------------------------------------

def test_sorts_last_and_is_in_atlas_sum():
    sums = (lbv.MIGRATIONS / "atlas.sum").read_text(encoding="utf-8")
    assert "\n%s h1:" % MIGRATION.name in sums


def test_nothing_is_dropped_but_the_two_checks_it_replaces():
    code = _code()
    for word in ("DROP TABLE", "DROP COLUMN", "DELETE ", "TRUNCATE", "UPDATE ", "CREATE TRIGGER", "PUBLICATION"):
        assert word not in code.upper(), word
    for table in ("asset_declaration", "asset_correlation"):
        name = table + "_source_check"
        assert code.count('DROP CONSTRAINT IF EXISTS "%s"' % name) == 1
        assert re.search(r'ADD CONSTRAINT "%s"\s+CHECK \(source IN \(\'declare\', \'expect-confirm\', '
                         r"'amend-dims'\)\) NOT VALID;" % name, code)
        assert 'VALIDATE CONSTRAINT "%s"' % name in code


def test_the_history_has_the_declarations_columns_in_the_migration_and_in_hcl():
    create = re.search(r'CREATE TABLE IF NOT EXISTS "public"\."%s" \((.*?)\n\);' % HIST, _code(), re.S).group(1)
    columns = re.findall(r'^  "(\w+)" ', create, re.M)
    assert columns == COLUMNS + ["replaced_at"]
    assert columns == re.findall(r'column "(\w+)" \{', lbv._hcl_table(HIST))
    current = set(re.findall(r'column "(\w+)" \{', lbv._hcl_table("asset_declaration")))
    assert current - set(columns) == {"updated_at", "label_key", "label"}


def test_the_dims_check_is_the_declarations_own():
    check = re.compile(r'expr = "(dims IS NULL OR [^"]+)"')
    assert check.findall(lbv._hcl_table(HIST)) == check.findall(lbv._hcl_table("asset_declaration"))


def test_the_history_is_not_published():
    sql = (lbv.REPO_ROOT / "electric" / "electrify.sql").read_text(encoding="utf-8")
    assert HIST not in sql


# --- postgres ----------------------------------------------------------------

@requires_pg
def test_run_twice_gives_one_result_and_only_adds():
    cat = ("SELECT %s, table_name || '.' || column_name || ':' || data_type || ':' || is_nullable "
           "FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 2;")
    con = ("SELECT %s, conrelid::regclass || ':' || conname || ':' || convalidated || ':' || pg_get_constraintdef(oid) "
           "FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 2;")
    snap = lambda t: [cat % lbv._lit("c" + t), con % lbv._lit("k" + t)]
    again = lbv._strip_txn(MIGRATION)
    previous = sorted(f for f in lbv.MIGRATIONS.glob("*.sql") if f.name < MIGRATION.name)[-1]
    rows = lbv._run("\n".join(snap("0") + [again] + snap("1") + [again] + snap("2")), upto=previous)
    assert rows["c1"] == rows["c2"] and rows["k1"] == rows["k2"]
    before, after = {r[0] for r in rows["c0"]}, {r[0] for r in rows["c1"]}
    assert before and not before - after
    assert {c.split(":")[0] for c in after - before} == {
        "asset_declaration.amend_reason"} | {"%s.%s" % (HIST, c) for c in COLUMNS + ["replaced_at"]}
    names = lambda t: {":".join(r[0].split(":")[:2]) for r in rows[t]}
    assert not names("k0") - names("k1")
    assert not [r for r in rows["k1"] if "source_check" in r[0] and ":true:" not in r[0]]


@requires_pg
def test_rows_written_before_the_migration_stay_as_they_are():
    previous = sorted(f for f in lbv.MIGRATIONS.glob("*.sql") if f.name < MIGRATION.name)[-1]
    v = _values(T1, None)
    del v["amend_reason"]
    ins = "INSERT INTO asset_declaration (%s) VALUES (%s);" % (", ".join(v), ", ".join(v.values()))
    md5 = "SELECT %s, md5((to_jsonb(a) - 'amend_reason')::text) FROM asset_declaration a;"
    rows = lbv._run("\n".join([ins, md5 % "'b'", lbv._strip_txn(MIGRATION), md5 % "'a'", _hist("h")]), upto=previous)
    assert rows["b"] == rows["a"] and len(rows["a"]) == 1 and "h" not in rows


@requires_pg
def test_each_replaced_record_is_kept_once_and_a_replay_adds_nothing():
    first = _archive_upsert(_values(T1, None))
    second = _archive_upsert(_values(T2, {"data_rights_holder": ["H1"]}, "amend-dims", "r2"))
    third = _archive_upsert(_values(T3, {"data_rights_holder": ["H1", "H2"]}, "amend-dims", "r3"))
    rows = lbv._run("\n".join([first, _hist("h1"), second, second, _hist("h2"), third, _hist("h3"), _now("now"),
                               third, _hist("h4")]))
    assert "h1" not in rows
    assert rows["h2"] == [["A1", "01:00", "-", "declare", "-"]]
    assert rows["h3"] == rows["h2"] + [["A1", "02:00", '{"data_rights_holder": ["H1"]}', "amend-dims", "r2"]]
    assert rows["now"] == [["03:00", '{"data_rights_holder": ["H1", "H2"]}', "amend-dims", "r3"]]
    assert rows["h4"] == rows["h3"]


@requires_pg
def test_a_rebuild_from_the_first_record_writes_the_same_history():
    ops = [_archive_upsert(_values(T1, None)),
           _archive_upsert(_values(T2, {"data_rights_holder": ["H1"]}, "amend-dims", "r2"))]
    rows = lbv._run("\n".join(ops + [_hist("a")] + ops + [_hist("b"), _now("now")]))
    # The replayed first record has the older declared_at: it archives nothing,
    # and the replayed second finds the first's row already there.
    assert rows["a"] == rows["b"] and len(rows["a"]) == 1
    assert rows["now"][0][0] == "02:00"


@requires_pg
def test_one_assets_amend_leaves_anothers_record_alone():
    rows = lbv._run("\n".join([
        _archive_upsert(_values(T1, None)), _archive_upsert(_values(T1, None, asset="A2", serial="S2")),
        _archive_upsert(_values(T2, {"data_rights_holder": []}, "amend-dims", "r")), _hist("h")]))
    assert [r[0] for r in rows["h"]] == ["A1"]


@requires_pg
def test_amend_dims_is_a_source_of_both_tables_and_a_rebuilt_serial_is_kept():
    corr = ("INSERT INTO asset_correlation (serial, asset_id, edge_id, originator_nation, declared_by, declared_at, source) "
            "VALUES ('S1', 'A1', 'edge-01', 'ATL', 'person-1', %s, 'amend-dims') ON CONFLICT DO NOTHING;" % lbv._lit(T2))
    rows = lbv._run("\n".join([corr, corr, "SELECT 'n', serial, source FROM asset_correlation;"]))
    assert rows["n"] == [["S1", "amend-dims"]]


@requires_pg
def test_an_unknown_source_and_a_nation_key_in_the_history_are_refused():
    for body, name in ((_archive_upsert(_values(T1, None, "other")), "asset_declaration_source_check"),
                       ("INSERT INTO %s (asset_id, unit, originator_nation, declared_by, declared_at, source, edge_id, "
                        "owning_tier, dims) VALUES ('A', 'u', 'ATL', 'p', now(), 'declare', 'e', 'edge', "
                        "'{\"nation\": []}');" % HIST, "asset_declaration_history_dims_check")):
        proc = lbv._run_psql("\n".join(
            ["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, lbv._chain(), body, "ROLLBACK;", ""]))
        assert proc.returncode != 0 and name in proc.stderr


# --- postgres: a populated store, a held lock, a shared declared_at, served shapes ---

def _previous() -> Path:
    return sorted(f for f in lbv.MIGRATIONS.glob("*.sql") if f.name < MIGRATION.name)[-1]


def _corr(serial: str, asset: str, at: str) -> str:
    return ("INSERT INTO asset_correlation (serial, asset_id, edge_id, originator_nation, declared_by, declared_at, "
            "source) VALUES (%s, %s, 'edge-01', 'ATL', 'person-1', %s, 'declare');"
            % (lbv._lit(serial), lbv._lit(asset), lbv._lit(at)))


@requires_pg
def test_migration_on_a_store_that_holds_declarations_and_correlations():
    rows_in = []
    for n, at in enumerate((T1, T2, T3), 1):
        v = _values(at, None, asset="A%d" % n, serial="S%d" % n)
        del v["amend_reason"]
        rows_in += ["INSERT INTO asset_declaration (%s) VALUES (%s);" % (", ".join(v), ", ".join(v.values())),
                    _corr("S%d" % n, "A%d" % n, at)]
    snap = lambda t: ("SELECT %s, x FROM (SELECT md5((to_jsonb(a) - 'amend_reason')::text) AS x FROM asset_declaration a "
                      "UNION ALL SELECT md5(to_jsonb(c)::text) FROM asset_correlation c) s ORDER BY x;" % lbv._lit(t))
    counts = ("SELECT 'n', (SELECT count(*) FROM asset_declaration), (SELECT count(*) FROM asset_correlation), "
              "(SELECT count(*) FROM %s), (SELECT count(*) FROM asset_declaration WHERE amend_reason IS NOT NULL);" % HIST)
    amend = _archive_upsert(_values(T3, {"data_rights_holder": ["H1"]}, "amend-dims", "r", asset="A1"))
    rows = lbv._run("\n".join(rows_in + [snap("b"), lbv._strip_txn(MIGRATION), snap("a"), counts, amend,
                                         _hist("h")]), upto=_previous())
    assert rows["b"] == rows["a"] and len(rows["a"]) == 6
    assert rows["n"] == [["3", "3", "0", "0"]]
    # The widened check admits the new source on a store that had rows, and the old row is archived.
    assert rows["h"] == [["A1", "01:00", "-", "declare", "-"]]


def _psql_dsn(dbname: str) -> str:
    parts = urlsplit(os.environ["OPENDDIL_TEST_PG_DSN"])
    return urlunsplit(parts._replace(path="/" + dbname))


def _psql_in(dbname: str, script: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", _psql_dsn(dbname)],
                          input=script, capture_output=True, text=True, encoding="utf-8", timeout=120)
    if check:
        assert proc.returncode == 0, proc.stderr
    return proc


@requires_pg
def test_a_lock_timeout_leaves_the_migration_unapplied():
    # Needs committed state and a second session, so it uses its own database.
    name = "hist_lock_%d_%d" % (os.getpid(), int(time.time()))
    admin = os.environ["OPENDDIL_TEST_PG_DSN"]
    subprocess.run(["psql", "-X", "-q", "-v", "ON_ERROR_STOP=1", "-d", admin, "-c", 'CREATE DATABASE "%s"' % name],
                   check=True, capture_output=True, text=True)
    holder = None
    try:
        _psql_in(name, "BEGIN;\n" + lbv._chain(upto=_previous()) + "\nCOMMIT;\n")
        state = ("SELECT to_regclass('public.%s') IS NULL, "
                 "NOT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_name = 'asset_declaration' "
                 "AND column_name = 'amend_reason'), "
                 "NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname IN ('asset_declaration_source_check', "
                 "'asset_correlation_source_check') AND pg_get_constraintdef(oid) LIKE '%%amend-dims%%')" % HIST)
        assert _psql_in(name, state).stdout.strip() == "t|t|t"
        # Another session holds a read lock on a table the file alters.
        holder = subprocess.Popen(
            ["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", _psql_dsn(name), "-c",
             "BEGIN; SELECT count(*) FROM asset_declaration; SELECT pg_sleep(60);"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        waiting = ("SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                   "WHERE c.relname = 'asset_declaration' AND l.granted AND l.pid <> pg_backend_pid()")
        for _ in range(100):
            if _psql_in(name, waiting).stdout.strip() != "0":
                break
            time.sleep(0.1)
        else:
            raise AssertionError("the lock holder did not start")
        proc = _psql_in(name, MIGRATION.read_text(encoding="utf-8"), check=False)
        assert proc.returncode != 0 and "lock timeout" in proc.stderr, proc.stderr
        # Nothing half-done: the new table, the column and the widened checks are all absent.
        assert _psql_in(name, state).stdout.strip() == "t|t|t"
    finally:
        if holder is not None:
            holder.kill()
            holder.communicate()
        subprocess.run(["psql", "-X", "-q", "-d", admin, "-c", 'DROP DATABASE IF EXISTS "%s" WITH (FORCE)' % name],
                       capture_output=True, text=True)


@requires_pg
def test_known_gap_two_amends_with_one_declared_at_lose_the_first():
    # KNOWN GAP: the second amend should keep the first in the history, or be refused. The projector's
    # archive step copies only a record with an older declared_at ("<"), so a second amend with the same
    # declared_at overwrites the first in asset_declaration and nothing is archived.
    first = _archive_upsert(_values(T1, None))
    one = _archive_upsert(_values(T2, {"data_rights_holder": ["H1"]}, "amend-dims", "reason-one"))
    two = _archive_upsert(_values(T2, {"data_rights_holder": ["H2"]}, "amend-dims", "reason-two"))
    rows = lbv._run("\n".join([first, one, _hist("h1"), two, _hist("h2"), _now("now")]))
    assert rows["h1"] == rows["h2"] == [["A1", "01:00", "-", "declare", "-"]]
    assert rows["now"] == [["02:00", '{"data_rights_holder": ["H2"]}', "amend-dims", "reason-two"]]


@requires_pg
def test_amend_reason_is_in_no_view_or_function_a_reader_uses():
    # Views, materialised views and function bodies of the whole chain, with the migration applied.
    scan = ("SELECT %s, kind || ':' || name FROM ("
            "SELECT 'view' AS kind, schemaname || '.' || viewname AS name, definition AS body FROM pg_views "
            "WHERE schemaname NOT IN ('pg_catalog', 'information_schema') "
            "UNION ALL SELECT 'matview', schemaname || '.' || matviewname, definition FROM pg_matviews "
            "UNION ALL SELECT 'function', p.oid::regprocedure::text, p.prosrc FROM pg_proc p "
            "JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public' AND p.prokind IN ('f', 'p')) s "
            "WHERE body ILIKE '%%amend_reason%%' ORDER BY 2;")
    sanity = "SELECT 'n', count(*) FROM pg_views WHERE schemaname = 'public';"
    rows = lbv._run("\n".join([scan % lbv._lit("hit"), sanity]))
    assert "hit" not in rows
    assert int(rows["n"][0][0]) > 0


def test_known_gap_the_publication_carries_amend_reason_of_asset_declaration():
    # KNOWN GAP: amend_reason is operator free text and should not be served to clients. electrify.sql adds
    # asset_declaration to the publication with no column list, so the column is published; the history
    # table is the only one kept out. A column list (or a shape that names columns) should replace this.
    sql = (lbv.REPO_ROOT / "electric" / "electrify.sql").read_text(encoding="utf-8")
    assert "ALTER PUBLICATION electric_publication ADD TABLE public.asset_declaration;" in sql
    assert not re.search(r"public\.asset_declaration\s*\(", sql)
