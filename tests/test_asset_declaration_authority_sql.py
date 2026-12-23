"""
asset_declaration.authority and asset_declaration_history.authority:
schema/migrations/20261223000000_asset_declaration_authority.sql.

The column holds an optional JSON object that maps a dimension key to "holder"
or "central" (who had the authority to widen it). The postgres tests skip
without OPENDDIL_TEST_PG_DSN and psql, exactly as the history tests skip. Each
runs the whole chain inside BEGIN ... ROLLBACK through the helpers of
tests/test_label_body_verify_sql.py.

Fixtures use invented values only.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_auth", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

MIGRATION = lbv.MIGRATIONS / "20261223000000_asset_declaration_authority.sql"
TABLES = ("asset_declaration", "asset_declaration_history")
AUTH = {"data_rights_holder": "holder", "releasability": "central"}


def _previous() -> Path:
    return sorted(f for f in lbv.MIGRATIONS.glob("*.sql") if f.name < MIGRATION.name)[-1]


def _insert(table: str, asset: str, authority: str | None, with_column: bool = True) -> str:
    q = lbv._lit
    v = {"asset_id": q(asset), "unit": q("unit-1"), "originator_nation": q("ATL"), "declared_by": q("person-1"),
         "declared_at": "'2026-12-01T01:00:00Z'::timestamptz", "source": q("declare"), "edge_id": q("edge-01"),
         "owning_tier": q("edge")}
    if with_column:
        v["authority"] = "NULL::jsonb" if authority is None else q(authority) + "::jsonb"
    return "INSERT INTO %s (%s) VALUES (%s);" % (table, ", ".join(v), ", ".join(v.values()))


# --- offline ---------------------------------------------------------------

def test_sorts_last_and_is_in_atlas_sum():
    sums = (lbv.MIGRATIONS / "atlas.sum").read_text(encoding="utf-8")
    assert "\n%s h1:" % MIGRATION.name in sums
    assert sorted(f.name for f in lbv.MIGRATIONS.glob("*.sql"))[-1] == MIGRATION.name


def test_it_is_additive_and_adds_each_check_not_valid_then_validates():
    code = "\n".join(x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))
    for word in ("DROP TABLE", "DROP COLUMN", "DELETE ", "TRUNCATE", "UPDATE ", "CREATE TRIGGER", "PUBLICATION"):
        assert word not in code.upper(), word
    for table in TABLES:
        name = table + "_authority_check"
        assert 'ADD COLUMN IF NOT EXISTS "authority" jsonb NULL' in code
        assert re.search(r'ADD CONSTRAINT "%s"\s+CHECK \("authority" IS NULL OR jsonb_typeof\("authority"\) = \'object\'\) '
                         r"NOT VALID;" % name, code)
        assert 'VALIDATE CONSTRAINT "%s"' % name in code


def test_the_column_and_check_are_in_the_desired_state_schema():
    for table in TABLES:
        hcl = lbv._hcl_table(table)
        assert re.search(r'column "authority" \{\s+type = jsonb\s+null = true\s+\}', hcl)
        assert "authority IS NULL OR jsonb_typeof(authority) = 'object'" in hcl
        assert 'check "%s_authority_check"' % table in hcl


# --- postgres ----------------------------------------------------------------

@requires_pg
def test_both_tables_have_a_nullable_jsonb_column():
    q = ("SELECT 'c', table_name, data_type, is_nullable FROM information_schema.columns "
         "WHERE table_schema = 'public' AND column_name = 'authority' ORDER BY table_name;")
    rows = lbv._run(q)
    assert rows["c"] == [[t, "jsonb", "YES"] for t in TABLES]


@requires_pg
def test_an_object_is_stored_and_read_back_and_null_is_accepted():
    body = []
    for t in TABLES:
        body += [_insert(t, "A1", '{"data_rights_holder": "holder", "releasability": "central"}'),
                 _insert(t, "A2", None),
                 "SELECT %s, asset_id, coalesce(authority::text, '-') FROM %s ORDER BY asset_id;" % (lbv._lit("r_" + t), t)]
    rows = lbv._run("\n".join(body))
    for t in TABLES:
        assert rows["r_" + t] == [["A1", '{"releasability": "central", "data_rights_holder": "holder"}'], ["A2", "-"]] \
            or rows["r_" + t] == [["A1", '{"data_rights_holder": "holder", "releasability": "central"}'], ["A2", "-"]]


@requires_pg
def test_a_json_array_string_or_number_is_refused_in_each_table():
    for t in TABLES:
        for bad in ('[]', '["holder"]', '"holder"', '7', 'true'):
            proc = lbv._run_psql("\n".join(["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, lbv._chain(),
                                            _insert(t, "A1", bad), "ROLLBACK;", ""]))
            assert proc.returncode != 0 and t + "_authority_check" in proc.stderr, (t, bad)


@requires_pg
def test_run_twice_gives_one_result():
    cat = ("SELECT %s, table_name || '.' || column_name || ':' || data_type || ':' || is_nullable "
           "FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 2;")
    con = ("SELECT %s, conrelid::regclass || ':' || conname || ':' || convalidated || ':' || pg_get_constraintdef(oid) "
           "FROM pg_constraint WHERE connamespace = 'public'::regnamespace ORDER BY 2;")
    com = ("SELECT %s, c.relname || '.' || a.attname || ':' || coalesce(col_description(c.oid, a.attnum), '-') "
           "FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid WHERE a.attname = 'authority' ORDER BY 2;")
    snap = lambda t: [x % lbv._lit(k + t) for k, x in (("c", cat), ("k", con), ("m", com))]
    again = lbv._strip_txn(MIGRATION)
    rows = lbv._run("\n".join(snap("1") + [again] + snap("2")))
    assert rows["c1"] == rows["c2"] and rows["k1"] == rows["k2"] and rows["m1"] == rows["m2"]
    assert len([r for r in rows["m1"] if "holder" in r[0]]) == 2
    assert len([r for r in rows["k1"] if "authority_check" in r[0] and ":true:" in r[0]]) == 2


@requires_pg
def test_rows_that_existed_before_have_null_and_the_migration_succeeds_with_rows_in_both_tables():
    body = [_insert(t, "A1", None, with_column=False) for t in TABLES]
    body.append(lbv._strip_txn(MIGRATION))
    body += ["SELECT %s, asset_id, coalesce(authority::text, '-') FROM %s;" % (lbv._lit("r_" + t), t) for t in TABLES]
    rows = lbv._run("\n".join(body), upto=_previous())
    for t in TABLES:
        assert rows["r_" + t] == [["A1", "-"]]
