"""
Tests for schema/migrations/20261224040000_indicators.sql and the two matching
table blocks in schema/schema.hcl (ADR-0053 section 1: the indicator record,
and the indicator records that were refused).

Without a database: both tables are declared and created with exactly their
column lists in order, the file owns its transaction and timeouts, the label,
nation, count and side columns have no default, the primary keys, the seven
constraints, the file creates two tables and three indexes and writes no rows,
no column is named left or right, no earlier file names either table, and the
checksum file lists the file after every earlier file.

With a database: the columns read back as pinned, good rows insert and read
back equal, and every constraint refuses what it is named for.

The postgres tests run only when OPENDDIL_TEST_PG_DSN is set and psql is on
PATH; otherwise they skip, and the skip reason names which is missing. Each
runs the migration chain inside BEGIN ... ROLLBACK (the files' own BEGIN; and
COMMIT; lines removed), so the database must hold none of the stack's tables
to begin with, and nothing is left behind.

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
MIGRATION = MIGRATIONS / "20261224040000_indicators.sql"

INDICATORS = (
    "indicator_id", "opened_at", "detector", "asset_id", "source", "owning_tier",
    "left_side", "right_side", "closed_at", "count", "originator_nation",
    "releasable_to", "label_key", "label", "body_sha256", "updated_at",
)
WITHHELD = (
    "body_sha256", "stage", "reason", "indicator_id", "detector", "asset_id",
    "source", "opened_at", "body", "owning_tier", "first_seen_at", "last_seen_at",
    "times_seen",
)
TABLES = {"indicators": INDICATORS, "indicators_withheld": WITHHELD}
NO_DEFAULT = ("releasable_to", "originator_nation", "label_key", "label", "count", "left_side", "right_side")
CONSTRAINTS = (
    "indicators_label_key_form",
    "indicators_label_pair",
    "indicators_names_not_empty",
    "indicators_subject",
    "indicators_sides_are_objects",
    "indicators_count_at_least_one",
    "indicators_closed_not_before_opened",
)
INDEXES = (
    "idx_indicators_asset_id",
    "idx_indicators_label_key",
    "idx_indicators_withheld_indicator_id",
)

SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)


def _text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _code() -> str:
    return SQL_COMMENT.sub("", _text())


def _statements() -> list[str]:
    code = "\n".join(x.strip() for x in _code().splitlines() if x.strip())
    return [s.strip() for s in code.split(";") if s.strip()]


def _sql_table(name: str) -> str:
    """The body of one CREATE TABLE in the migration, comments removed."""
    code = _code()
    start = code.index('CREATE TABLE "public"."%s" (' % name)
    return code[start: code.index("\n);", start)]


def _sql_columns(name: str) -> list[str]:
    return re.findall(r'^  "(\w+)" ', _sql_table(name), re.M)


def _hcl_block(name: str) -> str:
    text = SCHEMA_HCL.read_text(encoding="utf-8")
    start = text.index('table "%s" {' % name)
    end = text.index("\n}\n", start)
    return text[start: end + 3]


def _hcl_columns(name: str) -> list[str]:
    return re.findall(r'^  column "(\w+)" \{', _hcl_block(name), re.M)


# ---------------------------------------------------------------------------
# Postgres-free tests
# ---------------------------------------------------------------------------

def test_both_tables_are_declared_and_created_with_exactly_their_columns_in_order():
    for name, cols in TABLES.items():
        assert _sql_columns(name) == list(cols), name
        assert _hcl_columns(name) == list(cols), name


def test_migration_owns_its_transaction_and_timeouts():
    stmts = _statements()
    assert stmts[0] == "BEGIN"
    assert stmts[1] == "SET LOCAL lock_timeout = '5s'"
    assert stmts[2] == "SET LOCAL statement_timeout = '60s'"
    assert stmts[-1] == "COMMIT"
    lines = _text().split("\n")
    assert lines.count("BEGIN;") == 1 and lines.count("COMMIT;") == 1


def test_label_nation_count_and_side_columns_have_no_default():
    ddl = _sql_table("indicators")
    block = _hcl_block("indicators")
    for c in NO_DEFAULT:
        line = re.search(r'^  "%s" [^\n]*' % c, ddl, re.M).group(0)
        assert "DEFAULT" not in line, c
        blk = re.search(r'column "%s" \{.*?\n  \}' % c, block, re.S).group(0)
        assert "default" not in blk, c
    for c in ("releasable_to", "originator_nation", "count", "left_side", "right_side"):
        assert "NOT NULL" in re.search(r'^  "%s" [^\n]*' % c, ddl, re.M).group(0), c


def test_primary_keys_in_both_places():
    assert 'PRIMARY KEY ("indicator_id", "opened_at")' in _sql_table("indicators")
    assert "columns = [column.indicator_id, column.opened_at]" in _hcl_block("indicators")
    assert 'PRIMARY KEY ("body_sha256", "stage", "reason")' in _sql_table("indicators_withheld")
    assert "columns = [column.body_sha256, column.stage, column.reason]" in _hcl_block("indicators_withheld")


def test_each_constraint_is_named_in_the_migration_and_in_schema_hcl():
    ddl = _sql_table("indicators")
    block = _hcl_block("indicators")
    assert len(CONSTRAINTS) == 7
    for c in CONSTRAINTS:
        assert 'CONSTRAINT "%s" CHECK' % c in ddl, c
        assert 'check "%s" {' % c in block, c
    assert len(re.findall(r"\bCONSTRAINT\b", ddl)) == 7
    assert len(re.findall(r"^  check ", block, re.M)) == 7


def _sql_column_facts(name: str) -> dict[str, tuple[str, bool, str | None]]:
    """Column -> (type, nullable, default) as the migration gives them."""
    out = {}
    for col, rest in re.findall(r'^  "(\w+)" ([^\n]*)', _sql_table(name), re.M):
        rest = rest.rstrip(",")
        default = re.search(r" DEFAULT (\S+)$", rest)
        out[col] = (rest.split(" ")[0], " NOT NULL" not in rest, default.group(1) if default else None)
    return out


def _hcl_column_facts(name: str) -> dict[str, tuple[str, bool, str | None]]:
    """The same three facts as schema.hcl gives them, in the migration's spelling."""
    out = {}
    for col, body in re.findall(r'^  column "(\w+)" \{\n(.*?)\n  \}', _hcl_block(name), re.M | re.S):
        facts = dict(re.findall(r"^\s*(type|null|default)\s*=\s*(.+?)\s*$", body, re.M))
        assert set(facts) >= {"type", "null"}, col
        unwrap = lambda v: re.sub(r'^sql\("(.*)"\)$', r"\1", v)
        default = facts.get("default")
        if default is not None:
            default = unwrap(default)
            if default.startswith('"'):
                default = "'" + default[1:-1] + "'"
        out[col] = (unwrap(facts["type"]), {"true": True, "false": False}[facts["null"]], default)
    return out


def test_each_column_has_the_same_type_nullability_and_default_in_both_places():
    for name, cols in TABLES.items():
        sql, hcl = _sql_column_facts(name), _hcl_column_facts(name)
        assert list(sql) == list(cols) and list(hcl) == list(cols), name
        for c in cols:
            assert sql[c] == hcl[c], (name, c)
    assert _sql_column_facts("indicators")["count"] == ("bigint", False, None)
    assert _sql_column_facts("indicators_withheld")["times_seen"] == ("bigint", False, "1")


def test_each_check_has_the_same_expression_in_both_places():
    ddl = _sql_table("indicators")
    block = _hcl_block("indicators")
    for c in CONSTRAINTS:
        sql_expr = re.search(r'CONSTRAINT "%s" CHECK \((.*)\),?$' % c, ddl, re.M).group(1)
        hcl_expr = re.search(r'check "%s" \{\n\s*expr\s*=\s*"(.*)"\n' % c, block).group(1)
        assert sql_expr.replace('"', "") == hcl_expr, c


def test_migration_creates_exactly_two_tables_and_three_indexes_and_writes_no_rows():
    code = _code()
    assert re.findall(r'\bCREATE TABLE "public"\."(\w+)"', code) == ["indicators", "indicators_withheld"]
    assert re.findall(r'\bCREATE INDEX "(\w+)"', code) == list(INDEXES)
    assert len(re.findall(r"\bCREATE\b", code)) == 5
    assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|DROP)\b", code, re.I)
    for idx in INDEXES:
        assert 'index "%s" {' % idx in SCHEMA_HCL.read_text(encoding="utf-8")


def test_no_column_is_named_left_or_right():
    for name, cols in TABLES.items():
        assert "left" not in cols and "right" not in cols
        assert not set(_sql_columns(name)) & {"left", "right"}
        assert not set(_hcl_columns(name)) & {"left", "right"}
    assert '"left"' not in _code() and '"right"' not in _code()


def test_no_earlier_migration_names_either_table():
    earlier = [p for p in MIGRATIONS.glob("*.sql") if p.name < MIGRATION.name]
    assert earlier
    for path in earlier:
        assert not re.search(r"\bindicators(_withheld)?\b", path.read_text(encoding="utf-8")), path.name


def test_migration_is_in_atlas_sum_after_every_earlier_file():
    """Fails until the checksum line for the file is added. Later migrations
    may follow this one, so nothing here says it is the newest."""
    lines = (MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    names = [x.split(" ", 1)[0] for x in lines[1:] if x.strip()]
    assert MIGRATION.name in names
    before = names[: names.index(MIGRATION.name)]
    assert before
    assert all(n < MIGRATION.name for n in before)
    earlier = sorted(p.name for p in MIGRATIONS.glob("*.sql") if p.name < MIGRATION.name)
    assert set(earlier) <= set(before)


# ---------------------------------------------------------------------------
# Postgres helpers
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
  IF to_regclass('public.indicators') IS NOT NULL OR to_regclass('public.failure_episodes') IS NOT NULL THEN
    RAISE EXCEPTION 'the test database is not empty: this test needs a fresh database';
  END IF;
END
$guard$;
"""


def _strip_txn(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").split("\n")
    return "\n".join(x for x in lines if x not in ("BEGIN;", "COMMIT;"))


def _chain() -> str:
    """Every earlier migration, then this one."""
    files = sorted(f for f in MIGRATIONS.glob("*.sql") if f.name <= MIGRATION.name)
    return "\n".join(_strip_txn(f).rstrip("\n") for f in files)


def _run(parts: list[str]) -> dict[str, list[str]]:
    """Run the chain and then the parts; any error fails the test. Returns the
    rows the parts put in t_result, by tag."""
    script = "\n".join(
        ["\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, "CREATE TEMP TABLE t_result (tag text, v text);", _chain()]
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


def _refused(parts: list[str]) -> str:
    """Run the chain, then the parts, which must raise exactly one error. The
    chain has to be error free: it runs under ON_ERROR_STOP, and the parts
    run after it with the stop turned off. Returns the error text."""
    script = "\n".join(
        ["\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, _chain(), "\\set ON_ERROR_STOP 0"]
        + parts
        + ["ROLLBACK;", ""]
    )
    proc = _run_psql(script)
    assert proc.returncode == 0, proc.stderr
    assert proc.stderr.count("ERROR:") == 1, proc.stderr
    return proc.stderr


# A good row, as SQL fragments by column. A test overrides what it needs.
GOOD = {
    "indicator_id": _lit("ind-1"),
    "opened_at": "'2026-12-01 10:00:00+00'",
    "detector": _lit("det-a"),
    "asset_id": _lit("asset-a"),
    "source": "NULL",
    "owning_tier": _lit("edge"),
    "left_side": "'{\"record\": \"a\", \"columns\": [\"x\"], \"value\": 1}'::jsonb",
    "right_side": "'{\"record\": \"b\", \"columns\": [\"y\"], \"value\": 2}'::jsonb",
    "closed_at": "NULL",
    "count": "1",
    "originator_nation": _lit("AAA"),
    "releasable_to": "'{BBB}'",
    "label_key": "NULL",
    "label": "NULL",
    "body_sha256": _lit("aa"),
}
LABEL_KEY = "lk1:" + "0" * 64


def _insert(**over: str) -> str:
    row = {**GOOD, **over}
    assert set(row) == set(GOOD)
    cols = ", ".join(row)
    return "INSERT INTO indicators (%s) VALUES (%s);" % (cols, ", ".join(row.values()))


def _withheld_insert(sha: str = "s1", stage: str = "emit", reason: str = "r1") -> str:
    return (
        "INSERT INTO indicators_withheld (body_sha256, stage, reason, body) VALUES (%s, %s, %s, '{}'::jsonb);"
        % (_lit(sha), _lit(stage), _lit(reason))
    )


# ---------------------------------------------------------------------------
# Postgres tests
# ---------------------------------------------------------------------------

INDICATORS_PINNED = [
    ("indicator_id", "text", "NO", None),
    ("opened_at", "timestamp with time zone", "NO", None),
    ("detector", "text", "NO", None),
    ("asset_id", "text", "YES", None),
    ("source", "text", "YES", None),
    ("owning_tier", "text", "NO", None),
    ("left_side", "jsonb", "NO", None),
    ("right_side", "jsonb", "NO", None),
    ("closed_at", "timestamp with time zone", "YES", None),
    ("count", "bigint", "NO", None),
    ("originator_nation", "text", "NO", None),
    ("releasable_to", "ARRAY", "NO", None),
    ("label_key", "text", "YES", None),
    ("label", "jsonb", "YES", None),
    ("body_sha256", "text", "NO", None),
    ("updated_at", "timestamp with time zone", "NO", "now()"),
]
WITHHELD_PINNED = [
    ("body_sha256", "text", "NO", None),
    ("stage", "text", "NO", None),
    ("reason", "text", "NO", None),
    ("indicator_id", "text", "NO", "''::text"),
    ("detector", "text", "NO", "''::text"),
    ("asset_id", "text", "NO", "''::text"),
    ("source", "text", "NO", "''::text"),
    ("opened_at", "timestamp with time zone", "YES", None),
    ("body", "jsonb", "NO", None),
    ("owning_tier", "text", "NO", "''::text"),
    ("first_seen_at", "timestamp with time zone", "NO", "now()"),
    ("last_seen_at", "timestamp with time zone", "NO", "now()"),
    ("times_seen", "bigint", "NO", "1"),
]


def _columns_query(tag: str, table: str) -> str:
    return (
        "INSERT INTO t_result SELECT %s, concat_ws('|', column_name, data_type, is_nullable, "
        "coalesce(column_default, '<none>')) FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position;" % (_lit(tag), _lit(table))
    )


@requires_pg
def test_columns_read_back_from_information_schema_as_pinned():
    r = _run([_columns_query("i", "indicators"), _columns_query("w", "indicators_withheld")])
    for tag, pinned in (("i", INDICATORS_PINNED), ("w", WITHHELD_PINNED)):
        want = ["|".join((n, t, nl, d if d is not None else "<none>")) for n, t, nl, d in pinned]
        assert r[tag] == want, tag


@requires_pg
def test_good_open_row_and_good_closed_row_insert_and_each_side_reads_back_equal():
    open_left = {"record": "a", "columns": ["x"], "value": 1}
    open_right = {"record": "b", "columns": ["y"], "value": 2}
    closed_left = {"record": "c", "value": [1, 2, {"k": None}]}
    closed_right = {"record": "d", "value": "text"}
    r = _run([
        _insert(left_side=_json(json.dumps(open_left)), right_side=_json(json.dumps(open_right))),
        _insert(indicator_id=_lit("ind-2"), closed_at="'2026-12-01 11:00:00+00'", count="7",
                left_side=_json(json.dumps(closed_left)), right_side=_json(json.dumps(closed_right))),
        "INSERT INTO t_result SELECT 'row', to_jsonb(t)::text FROM indicators t ORDER BY indicator_id;",
    ])
    first, second = (json.loads(x) for x in r["row"])
    assert first["left_side"] == open_left and first["right_side"] == open_right
    assert first["closed_at"] is None and first["count"] == 1 and first["source"] is None
    assert first["asset_id"] == "asset-a"
    assert second["left_side"] == closed_left and second["right_side"] == closed_right
    assert second["closed_at"] is not None and second["count"] == 7
    for row in (first, second):
        assert row["left_side"] != row["right_side"]


@requires_pg
def test_a_row_with_a_label_key_and_its_label_inserts_and_reads_back():
    key = "lk1:" + "0123456789abcdef" * 4
    r = _run([
        _insert(label_key=_lit(key), label=_json('{"policy": "p"}')),
        "INSERT INTO t_result SELECT 'row', to_jsonb(t)::text FROM indicators t;",
    ])
    row = json.loads(r["row"][0])
    assert row["label_key"] == key and row["label"] == {"policy": "p"}


@requires_pg
def test_a_row_with_only_source_and_a_row_with_both_subjects_insert():
    r = _run([
        _insert(indicator_id=_lit("ind-s"), asset_id="NULL", source=_lit("feed-1")),
        _insert(indicator_id=_lit("ind-b"), asset_id=_lit("asset-a"), source=_lit("feed-1")),
        "INSERT INTO t_result SELECT 'row', indicator_id || '|' || coalesce(asset_id, '<null>') || '|' || "
        "coalesce(source, '<null>') FROM indicators ORDER BY indicator_id;",
    ])
    assert r["row"] == ["ind-b|asset-a|feed-1", "ind-s|<null>|feed-1"]


def _json(text: str) -> str:
    return "%s::jsonb" % _lit(text)


REFUSED = [
    ("both_subjects_null", dict(asset_id="NULL", source="NULL"), "indicators_subject"),
    ("asset_id_empty", dict(asset_id="''"), "indicators_subject"),
    ("source_empty", dict(source="''"), "indicators_subject"),
    ("count_zero", dict(count="0"), "indicators_count_at_least_one"),
    ("closed_one_second_before_opened", dict(closed_at="'2026-12-01 09:59:59+00'"), "indicators_closed_not_before_opened"),
    ("left_array", dict(left_side=_json("[]")), "indicators_sides_are_objects"),
    ("left_string", dict(left_side=_json('"x"')), "indicators_sides_are_objects"),
    ("left_json_null", dict(left_side="'null'::jsonb"), "indicators_sides_are_objects"),
    ("right_array", dict(right_side=_json("[]")), "indicators_sides_are_objects"),
    ("right_string", dict(right_side=_json('"x"')), "indicators_sides_are_objects"),
    ("right_json_null", dict(right_side="'null'::jsonb"), "indicators_sides_are_objects"),
    ("indicator_id_empty", dict(indicator_id="''"), "indicators_names_not_empty"),
    ("detector_empty", dict(detector="''"), "indicators_names_not_empty"),
    ("owning_tier_empty", dict(owning_tier="''"), "indicators_names_not_empty"),
    ("label_key_without_label", dict(label_key=_lit(LABEL_KEY)), "indicators_label_pair"),
    ("label_key_wrong_form", dict(label_key=_lit("lk1:xyz"), label="'{}'::jsonb"), "indicators_label_key_form"),
    ("label_key_one_digit_too_long", dict(label_key=_lit(LABEL_KEY + "0"), label="'{}'::jsonb"), "indicators_label_key_form"),
    ("label_key_one_digit_too_short", dict(label_key=_lit(LABEL_KEY[:-1]), label="'{}'::jsonb"), "indicators_label_key_form"),
    ("label_key_upper_case", dict(label_key=_lit("lk1:" + "A" * 64), label="'{}'::jsonb"), "indicators_label_key_form"),
    ("label_key_text_before_it", dict(label_key=_lit("x" + LABEL_KEY), label="'{}'::jsonb"), "indicators_label_key_form"),
    ("label_without_label_key", dict(label="'{}'::jsonb"), "indicators_label_pair"),
]


@requires_pg
@pytest.mark.parametrize("case,over,constraint", REFUSED, ids=[c[0] for c in REFUSED])
def test_each_bad_row_is_refused_by_its_named_constraint(case, over, constraint):
    err = _refused([_insert(**over)])
    assert 'constraint "%s"' % constraint in err, err


@requires_pg
def test_closed_at_equal_to_opened_at_is_accepted():
    r = _run([
        _insert(closed_at=GOOD["opened_at"]),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM indicators WHERE closed_at = opened_at;",
    ])
    assert r["n"] == ["1"]


@requires_pg
@pytest.mark.parametrize(
    "column", ["originator_nation", "releasable_to", "left_side", "right_side", "count", "body_sha256"])
def test_not_null_holds(column):
    err = _refused([_insert(**{column: "NULL"})])
    assert 'null value in column "%s"' % column in err and "not-null constraint" in err, err


@requires_pg
def test_the_same_key_twice_is_refused_and_a_later_opened_at_is_accepted():
    err = _refused([_insert(), _insert(body_sha256=_lit("bb"))])
    assert 'constraint "indicators_pkey"' in err, err
    r = _run([
        _insert(),
        _insert(opened_at="'2026-12-02 10:00:00+00'"),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM indicators WHERE indicator_id = 'ind-1';",
    ])
    assert r["n"] == ["2"]


@requires_pg
def test_two_open_rows_for_one_indicator_id_are_accepted():
    # The store does not stop this: the writer owns the rule that an
    # indicator has at most one open span.
    r = _run([
        _insert(),
        _insert(opened_at="'2026-12-02 10:00:00+00'"),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM indicators "
        "WHERE indicator_id = 'ind-1' AND closed_at IS NULL;",
    ])
    assert r["n"] == ["2"]


@requires_pg
def test_withheld_row_with_only_its_key_and_body_reads_back_the_defaults():
    r = _run([
        _withheld_insert(),
        "INSERT INTO t_result SELECT 'row', to_jsonb(t)::text FROM indicators_withheld t;",
        "INSERT INTO t_result SELECT 'stamps', (first_seen_at IS NOT NULL AND last_seen_at IS NOT NULL)::text "
        "FROM indicators_withheld;",
    ])
    row = json.loads(r["row"][0])
    assert row["body_sha256"] == "s1" and row["stage"] == "emit" and row["reason"] == "r1"
    assert row["body"] == {}
    for c in ("indicator_id", "detector", "asset_id", "source", "owning_tier"):
        assert row[c] == "", c
    assert row["opened_at"] is None
    assert row["times_seen"] == 1
    assert r["stamps"] == ["true"]


@requires_pg
def test_withheld_same_three_key_values_twice_are_refused_by_the_primary_key():
    err = _refused([_withheld_insert(), _withheld_insert()])
    assert 'constraint "indicators_withheld_pkey"' in err, err


# ---------------------------------------------------------------------------
# What the withheld table refuses
#
# It has no CHECK. Beyond its primary key, the only rows it refuses are those
# with a NULL in a NOT NULL column. The last test of this section pins what
# it stores although a reader might expect a refusal.
# ---------------------------------------------------------------------------

WITHHELD_GOOD = {
    "body_sha256": _lit("s1"),
    "stage": _lit("emit"),
    "reason": _lit("r1"),
    "indicator_id": _lit("ind-1"),
    "detector": _lit("det-a"),
    "asset_id": _lit("asset-a"),
    "source": _lit("src-a"),
    "opened_at": "'2026-12-01 10:00:00+00'",
    "body": "'{\"k\": 1}'::jsonb",
    "owning_tier": _lit("edge"),
    "first_seen_at": "'2026-12-01 10:00:00+00'",
    "last_seen_at": "'2026-12-01 10:05:00+00'",
    "times_seen": "3",
}
WITHHELD_NOT_NULL = [name for name, _type, nullable, _default in WITHHELD_PINNED if nullable == "NO"]
WITHHELD_NO_DEFAULT = [
    name for name, _type, nullable, default in WITHHELD_PINNED if nullable == "NO" and default is None
]


def _withheld_row(leave_out: str | None = None, **over: str) -> str:
    row = {**WITHHELD_GOOD, **over}
    assert set(row) == set(WITHHELD_GOOD) == {name for name, *_ in WITHHELD_PINNED}
    if leave_out is not None:
        del row[leave_out]
    return "INSERT INTO indicators_withheld (%s) VALUES (%s);" % (", ".join(row), ", ".join(row.values()))


def _not_null_refusal(err: str, column: str) -> bool:
    return ('null value in column "%s"' % column) in err and "violates not-null constraint" in err


def test_withheld_table_has_no_check_in_either_description():
    # Control: the same two readers do find the checks on the other table.
    assert _sql_table("indicators").count("CHECK (") == 7
    assert len(re.findall(r"^\s*check\s+\"", _hcl_block("indicators"), re.M)) == 7
    assert "CHECK" not in _sql_table("indicators_withheld")
    assert not re.search(r"^\s*check\b", _hcl_block("indicators_withheld"), re.M)
    assert "foreign_key" not in _hcl_block("indicators_withheld")
    assert "REFERENCES" not in _sql_table("indicators_withheld")


def test_withheld_not_null_and_no_default_lists_are_the_ones_the_cases_below_cover():
    assert len(WITHHELD_NOT_NULL) == 12 and "opened_at" not in WITHHELD_NOT_NULL
    assert WITHHELD_NO_DEFAULT == ["body_sha256", "stage", "reason", "body"]


@requires_pg
def test_withheld_table_has_one_constraint_and_it_is_the_primary_key():
    q = (
        "INSERT INTO t_result SELECT %s, conname || '|' || contype::text FROM pg_constraint "
        "WHERE conrelid = %s::regclass ORDER BY conname;"
    )
    r = _run([
        q % (_lit("w"), _lit("public.indicators_withheld")),
        q % (_lit("i"), _lit("public.indicators")),
    ])
    assert r["w"] == ["indicators_withheld_pkey|p"]
    # Control: the same query finds the other table's seven checks and its key.
    assert sorted(v.rpartition("|")[2] for v in r["i"]) == ["c"] * 7 + ["p"]


@requires_pg
def test_withheld_full_row_is_stored_and_reads_back():
    r = _run([
        _withheld_row(),
        "INSERT INTO t_result SELECT 'row', to_jsonb(t)::text FROM indicators_withheld t;",
    ])
    row = json.loads(r["row"][0])
    assert (row["body_sha256"], row["stage"], row["reason"]) == ("s1", "emit", "r1")
    assert (row["indicator_id"], row["detector"], row["asset_id"], row["source"]) == (
        "ind-1", "det-a", "asset-a", "src-a")
    assert row["body"] == {"k": 1} and row["owning_tier"] == "edge" and row["times_seen"] == 3
    assert row["opened_at"] is not None and row["first_seen_at"] != row["last_seen_at"]


@requires_pg
@pytest.mark.parametrize("column", WITHHELD_NOT_NULL)
def test_withheld_null_in_a_not_null_column_is_refused(column):
    err = _refused([_withheld_row(**{column: "NULL"})])
    assert _not_null_refusal(err, column), err


@requires_pg
@pytest.mark.parametrize("column", WITHHELD_NO_DEFAULT)
def test_withheld_row_that_leaves_out_a_column_with_no_default_is_refused(column):
    err = _refused([_withheld_row(leave_out=column)])
    assert _not_null_refusal(err, column), err


@requires_pg
def test_withheld_null_opened_at_is_stored():
    r = _run([
        _withheld_row(opened_at="NULL"),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM indicators_withheld WHERE opened_at IS NULL;",
    ])
    assert r["n"] == ["1"]


@requires_pg
def test_withheld_stores_rows_that_no_rule_refuses():
    """Today's behaviour, pinned and not endorsed: the table has no CHECK, so
    an empty key string, a times_seen of zero or below, and a last seen
    before the first seen are all stored."""
    r = _run([
        _withheld_row(body_sha256=_lit(""), stage=_lit(""), reason=_lit("")),
        _withheld_row(body_sha256=_lit("s2"), times_seen="0"),
        _withheld_row(body_sha256=_lit("s3"), times_seen="-4"),
        _withheld_row(body_sha256=_lit("s4"), first_seen_at="'2026-12-02 00:00:00+00'",
                      last_seen_at="'2026-12-01 00:00:00+00'"),
        _withheld_row(body_sha256=_lit("s5"), body="'null'::jsonb"),
        "INSERT INTO t_result SELECT 'n', count(*)::text FROM indicators_withheld;",
        "INSERT INTO t_result SELECT 'seen', string_agg(times_seen::text, ',' ORDER BY body_sha256) "
        "FROM indicators_withheld;",
    ])
    assert r["n"] == ["5"]
    assert r["seen"] == ["3,0,-4,3,3"]
