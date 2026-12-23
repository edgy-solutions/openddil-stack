"""
The store's table for the region withheld tally:
schema/migrations/20261224000000_region_withheld_tally.sql. It needs no earlier
migration of this branch.

The postgres tests skip without OPENDDIL_TEST_PG_DSN and psql, exactly as
tests/test_label_body_verify_sql.py skips (CI fails the job on any skip). Each
runs the whole chain inside BEGIN ... ROLLBACK through that file's helpers.

Fixtures use invented values only: regions R1, R2; reasons no_label and
class_key_unknown_dimension.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_tally", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

MIGRATION = lbv.MIGRATIONS / "20261224000000_region_withheld_tally.sql"
ELECTRIFY = lbv.REPO_ROOT / "electric" / "electrify.sql"
TABLE = "region_withheld_tally"
COLUMNS = ["region_id", "rollup", "withheld_by_reason", "withheld_total", "observed_at", "updated_at"]
TWO = {"no_label": 2, "class_key_unknown_dimension": 3}


def _code() -> str:
    return "\n".join(x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))


# --- offline ---------------------------------------------------------------

def test_migration_creates_exactly_the_six_columns():
    m = re.search(r'CREATE TABLE "public"\."%s" \((.*?)\n\);' % TABLE, _code(), re.S)
    assert m
    names = []
    for line in m.group(1).split("\n"):
        line = line.strip()
        c = re.match(r'"(\w+)" ', line)
        if c:
            names.append(c.group(1))
    assert names == COLUMNS


def test_the_publication_does_not_name_the_table_outside_comments():
    code = "\n".join(x for x in ELECTRIFY.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))
    assert TABLE not in code


def test_schema_hcl_has_the_table_with_the_same_six_columns():
    tbl = lbv._hcl_table(TABLE)
    assert re.findall(r'^  column "(\w+)" \{', tbl, re.M) == COLUMNS


# --- postgres ----------------------------------------------------------------

def _row(region="R1", rollup="fleet_summary", by="__default__", total="__default__", at="now()") -> str:
    cols, vals = ["region_id", "rollup"], [lbv._lit(region), lbv._lit(rollup)]
    if by != "__default__":
        cols.append("withheld_by_reason")
        vals.append(by)
    if total != "__default__":
        cols.append("withheld_total")
        vals.append(str(total))
    if at is not None:
        cols.append("observed_at")
        vals.append(at)
    return "INSERT INTO %s (%s) VALUES (%s);" % (TABLE, ", ".join(cols), ", ".join(vals))


def _good(**kw) -> str:
    kw.setdefault("by", lbv._jb(TWO))
    kw.setdefault("total", 5)
    return _row(**kw)


def _count(tag: str) -> str:
    return "SELECT '%s', count(*) FROM %s;" % (tag, TABLE)


def _try(tag: str, stmt: str) -> str:
    """Run stmt; record the SQLSTATE and the constraint (or column) it hit, else the error text."""
    return ("DO $t$ BEGIN %s EXCEPTION WHEN others THEN "
            "DECLARE c text; k text; BEGIN GET STACKED DIAGNOSTICS c = CONSTRAINT_NAME, k = COLUMN_NAME; "
            "INSERT INTO tries VALUES ('%s', SQLSTATE, coalesce(nullif(c, ''), nullif(k, ''), SQLERRM)); END; END $t$;" % (stmt, tag))


PRE = "CREATE TEMP TABLE tries (tag text, state text, what text);"
POST = "SELECT tag, state, what FROM tries;"


def _refused(stmt: str, state: str, what: str):
    body = "\n".join([PRE, _good(region="R9"), _count("before"), _try("t", stmt), _count("after"), POST])
    rows = lbv._run(body)
    assert rows["before"] == rows["after"]
    assert rows["t"] == [[state, what]]


@requires_pg
def test_a_good_row_is_stored_and_read_back():
    rows = lbv._run("\n".join([_good(), lbv._tag("r", "region_id ||| rollup ||| withheld_by_reason::text ||| withheld_total").replace(";", " FROM %s;" % TABLE)]))
    r = rows["r"][0]
    assert r[:2] == ["R1", "fleet_summary"] and json.loads(r[2]) == TWO and r[3] == "5"


@requires_pg
def test_an_empty_map_with_total_zero_is_stored():
    rows = lbv._run("\n".join([_row(by=lbv._jb({}), total=0),
                               "SELECT 'r', withheld_by_reason::text, withheld_total FROM %s;" % TABLE]))
    assert rows["r"] == [["{}", "0"]]


@requires_pg
def test_two_rollups_of_one_region_are_two_rows_and_the_same_key_again_is_refused():
    rows = lbv._run("\n".join([PRE, _good(rollup="fleet_summary"), _good(rollup="top_factors"), _count("two"),
                               _try("dup", _good(rollup="top_factors")), _count("after"), POST]))
    assert rows["two"] == [["2"]] and rows["after"] == [["2"]]
    assert rows["dup"][0][0] == "23505"


@requires_pg
def test_a_rollup_outside_the_three_names_is_refused_unspecified():
    _refused(_good(rollup="unspecified"), "23514", "region_withheld_tally_rollup_check")


@requires_pg
def test_a_rollup_outside_the_three_names_is_refused_upper_case():
    _refused(_good(rollup="FLEET_SUMMARY"), "23514", "region_withheld_tally_rollup_check")


@requires_pg
def test_an_empty_region_id_is_refused():
    _refused(_good(region=""), "23514", "region_withheld_tally_region_id_check")


@requires_pg
def test_a_total_that_differs_from_the_sum_is_refused():
    _refused(_good(total=6), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_a_map_that_is_a_json_array_is_refused():
    _refused(_good(by=lbv._jb([2, 3])), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_a_value_that_is_a_string_is_refused():
    _refused(_good(by=lbv._jb({"no_label": "2"}), total=2), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_a_negative_value_is_refused():
    _refused(_good(by=lbv._jb({"no_label": -1}), total=-1), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_a_fractional_value_is_refused():
    _refused(_good(by=lbv._jb({"no_label": 1.5}), total=1), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_a_row_with_no_observed_at_is_refused():
    _refused(_good(at=None), "23502", "observed_at")


@requires_pg
def test_a_row_with_no_withheld_total_is_refused():
    _refused(_row(by=lbv._jb(TWO)), "23502", "withheld_total")


@requires_pg
def test_a_reason_name_the_store_has_never_seen_is_stored_as_given():
    by = {"some_new_reason": 4}
    rows = lbv._run("\n".join([_good(by=lbv._jb(by), total=4), "SELECT 'r', withheld_by_reason::text FROM %s;" % TABLE]))
    assert json.loads(rows["r"][0][0]) == by


@requires_pg
def test_a_region_id_that_holds_a_bar_is_stored_as_given():
    rows = lbv._run("\n".join([_good(region="R1|x"), "SELECT 'r', region_id FROM %s;" % TABLE]))
    assert rows["r"] == [["R1|x"]]


@requires_pg
def test_the_sum_function_directly():
    cases = [("'{}'::jsonb", "0"), ("'{\"a\":2,\"b\":3}'::jsonb", "5"), ("'[]'::jsonb", NULL := lbv.NULL_MARK),
             ("'{\"a\":\"2\"}'::jsonb", NULL), ("'{\"a\":-1}'::jsonb", NULL), ("'{\"a\":1.5}'::jsonb", NULL),
             ("NULL::jsonb", NULL)]
    body = "\n".join("SELECT 'f%d', coalesce(region_withheld_tally_sum(%s)::text, '%s');" % (i, a, NULL)
                     for i, (a, _) in enumerate(cases))
    rows = lbv._run(body)
    for i, (_, want) in enumerate(cases):
        assert rows["f%d" % i] == [[want]], cases[i]
