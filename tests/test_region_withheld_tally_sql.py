"""
The store's table for the region withheld tally:
schema/migrations/20261224000000_region_withheld_tally.sql. It uses no table, column
or function that another migration adds.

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
# The newest migration on the branch this one was built on. Migrations numbered
# later are free to land after this one.
NEWEST_BEFORE = "20261214000000_region_registry_label.sql"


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


def _norm(expr: str) -> str:
    return re.sub(r"\s+", "", expr.replace('"', "").replace("public.", ""))


def _migration_checks() -> dict[str, str]:
    m = re.search(r'CREATE TABLE "public"\."%s" \((.*?)\n\);' % TABLE, _code(), re.S)
    assert m
    found = {}
    for c in re.finditer(r'CONSTRAINT "(\w+)"\s+CHECK \((.*?)\)(?:,\n|\Z)', m.group(1), re.S):
        found[c.group(1)] = _norm(c.group(2))
    return found


def _hcl_checks() -> dict[str, str]:
    tbl = lbv._hcl_table(TABLE)
    return {n: _norm(e) for n, e in re.findall(r'check "(\w+)" \{\s*expr = "(.*?)"\s*\}', tbl, re.S)}


def test_the_migration_has_five_checks():
    assert len(_migration_checks()) == 5


def test_schema_hcl_has_the_same_checks_as_the_migration():
    assert _hcl_checks() == _migration_checks()


def _name_pattern() -> str:
    m = re.search(r"k COLLATE \"C\" !~ '([^']*)'", _code())
    assert m
    return m.group(1)


def test_the_name_pattern_is_one_letter_then_up_to_63_letters_digits_or_underscores():
    assert _name_pattern() == "^[a-z][a-z0-9_]{0,63}$"


def test_the_name_pattern_takes_and_refuses_the_expected_names():
    """Stand-in for the database's own check, which the database tests make:
    the pattern read from the migration is applied with Python's re.fullmatch."""
    pat = _name_pattern()
    for ok in ["a", "a1", "no_label", "a" + "b" * 63]:
        assert re.fullmatch(pat, ok), ok
    for bad in ["", "a" + "b" * 64, "1label", "_label", "No_Label", "no-label"]:
        assert not re.fullmatch(pat, bad), bad


def _sorts_after_base(name, names, newest_before):
    if newest_before not in names:
        return False
    return all(name > n for n in names if n <= newest_before)


def test_migration_sorts_after_the_migrations_it_was_built_on_and_is_in_atlas_sum():
    names = [f.name for f in lbv.MIGRATIONS.glob("*.sql")]
    assert _sorts_after_base(MIGRATION.name, names, NEWEST_BEFORE)
    sum_lines = (lbv.MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    assert any(x.startswith(MIGRATION.name + " h1:") for x in sum_lines)


def _sum_names(text):
    return [x.split(" ", 1)[0] for x in text.splitlines()[1:] if x.strip()]


def test_atlas_sum_lists_the_newest_base_migration_before_this_one():
    names = _sum_names((lbv.MIGRATIONS / "atlas.sum").read_text(encoding="utf-8"))
    assert NEWEST_BEFORE in names
    assert names.index(NEWEST_BEFORE) < names.index(MIGRATION.name)


def test_sorts_after_base_helper_with_made_up_lists():
    base = ["20261101000000_a.sql", NEWEST_BEFORE]
    name = "20261224000000_x.sql"
    assert _sorts_after_base(name, base + [name, "20270101000000_later.sql"], NEWEST_BEFORE)
    assert not _sorts_after_base("20261201000000_x.sql", base, NEWEST_BEFORE)
    assert not _sorts_after_base(name, ["20261101000000_a.sql"], NEWEST_BEFORE)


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
    _refused(_good(by=lbv._jb({"no_label": 1.5}), total=2), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_a_sum_past_the_widest_whole_number_is_refused():
    by = lbv._jb({"a": 9223372036854775807, "b": 1})
    _refused(_good(by=by, total=9223372036854775807), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_a_value_written_as_two_point_zero_is_taken_as_two():
    rows = lbv._run("\n".join([_good(by=lbv._jb({"no_label": 2.0}), total=2), _count("n")]))
    assert rows["n"] == [["1"]]


@requires_pg
def test_a_null_inside_the_map_is_refused():
    _refused(_good(by=lbv._jb({"no_label": None}), total=0), "23514", "region_withheld_tally_total_check")


@requires_pg
def test_the_widest_count_is_stored():
    rows = lbv._run("\n".join([_good(by=lbv._jb({"no_label": 4294967295}), total=4294967295), _count("n")]))
    assert rows["n"] == [["1"]]


@requires_pg
def test_a_count_past_32_bits_is_refused():
    _refused(_good(by=lbv._jb({"no_label": 4294967296}), total=4294967296), "23514", "region_withheld_tally_total_width_check")


@requires_pg
def test_two_counts_whose_total_is_past_32_bits_are_refused():
    _refused(_good(by=lbv._jb({"a": 4294967295, "b": 1}), total=4294967296), "23514", "region_withheld_tally_total_width_check")


def _bad_name(name: str):
    _refused(_good(by=lbv._jb({name: 1}), total=1), "23514", "region_withheld_tally_reason_name_check")


@requires_pg
def test_an_empty_reason_name_is_refused():
    _bad_name("")


@requires_pg
def test_an_upper_case_reason_name_is_refused():
    _bad_name("No_Label")


@requires_pg
def test_a_reason_name_with_a_space_is_refused():
    _bad_name("no label")


@requires_pg
def test_a_reason_name_with_a_hyphen_is_refused():
    _bad_name("no-label")


@requires_pg
def test_a_reason_name_with_a_letter_outside_a_to_z_is_refused():
    _bad_name("\u00e9t\u00e9")


@requires_pg
def test_a_reason_name_that_ends_in_a_line_feed_is_refused():
    _bad_name("no_label\n")


@requires_pg
def test_a_reason_name_of_64_characters_is_stored():
    rows = lbv._run("\n".join([_good(by=lbv._jb({"a" + "b" * 63: 1}), total=1), _count("n")]))
    assert rows["n"] == [["1"]]


@requires_pg
def test_a_reason_name_of_65_characters_is_refused():
    _bad_name("a" + "b" * 64)


@requires_pg
def test_a_reason_name_of_200_letters_is_refused():
    _bad_name("a" * 200)


@requires_pg
def test_a_reason_name_that_begins_with_a_digit_is_refused():
    _bad_name("1label")


@requires_pg
def test_a_reason_name_that_begins_with_an_underscore_is_refused():
    _bad_name("_label")


@requires_pg
def test_a_map_with_one_good_and_one_bad_name_is_refused_whole_and_stores_no_row():
    # _refused compares the row count before and after the attempt.
    _refused(_good(by=lbv._jb({"no_label": 1, "No_Label": 1}), total=2), "23514", "region_withheld_tally_reason_name_check")


@requires_pg
def test_the_names_function_directly():
    # SQL NULL: the CASE has no branch for it that gives NULL, but
    # jsonb_typeof(NULL) IS DISTINCT FROM 'object' is true, so it gives true.
    cases = [("'{}'::jsonb", "true"), ("'{\"a_1\":2}'::jsonb", "true"), ("'[]'::jsonb", "true"),
             ("'{\"\":1}'::jsonb", "false"), ("'{\"A\":1}'::jsonb", "false"),
             ("NULL::jsonb", "true"),
             ("jsonb_build_object('a' || repeat('b', 63), 1)", "true"),
             ("jsonb_build_object('a' || repeat('b', 64), 1)", "false"),
             ("'{\"1a\":1}'::jsonb", "false"),
             ("'{\"no_label\":1,\"No_Label\":1}'::jsonb", "false")]
    body = "\n".join("SELECT 'f%d', region_withheld_tally_names_ok(%s)::text;" % (i, a) for i, (a, _) in enumerate(cases))
    rows = lbv._run(body)
    for i, (_, want) in enumerate(cases):
        assert rows["f%d" % i] == [[want]], cases[i]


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
             ("NULL::jsonb", NULL),
             ("'{\"a\":9223372036854775807,\"b\":1}'::jsonb", NULL), ("'{\"a\":null}'::jsonb", NULL),
             ("'{\"a\":2.0}'::jsonb", "2")]
    body = "\n".join("SELECT 'f%d', coalesce(region_withheld_tally_sum(%s)::text, '%s');" % (i, a, NULL)
                     for i, (a, _) in enumerate(cases))
    rows = lbv._run(body)
    for i, (_, want) in enumerate(cases):
        assert rows["f%d" % i] == [[want]], cases[i]
