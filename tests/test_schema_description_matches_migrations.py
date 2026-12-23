"""
The schema description file (schema/schema.hcl) and the migrations
(schema/migrations/*.sql) describe the same database. This test compares them.

COMPARED, for schema "public":
  * table names (base tables only),
  * column names, column types (as the catalog's udt_name) and null / not null,
  * primary keys, as column lists in key order,
  * view names.

NOT COMPARED: column defaults, indexes, check constraints, foreign keys,
functions, triggers, and view bodies. (The description file declares no
function, so there is nothing on that side to compare.)

What runs where:
  * The parser and `differences` tests need nothing and run with no DSN.
  * The catalog tests run only when OPENDDIL_TEST_PG_DSN is set and psql is on
    PATH; otherwise they skip (CI sets both and fails the job on any skip).
    Each applies EVERY file under schema/migrations in name order inside one
    BEGIN ... ROLLBACK (the files' own BEGIN; and COMMIT; lines removed), so
    the database must hold none of the stack's tables to begin with.

The database helpers follow tests/test_label_body_verify_sql.py and are copied,
not imported.

Standard library plus pytest only.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent
MIGRATIONS = REPO_ROOT / "schema" / "migrations"
HCL = REPO_ROOT / "schema" / "schema.hcl"

ROLLUPS = ("region_fleet_summary", "region_top_factors", "region_wear_trends")
ROLLUP_KEY = ["region_id", "releasability_class"]
ROLLUP_NEW_COLUMNS = {
    "releasability_class": ("text", "NO"),
    "originator_nation": ("text", "YES"),
    "releasable_to": ("_text", "YES"),
}


# ---------------------------------------------------------------------------
# Parser of the description file
# ---------------------------------------------------------------------------

# Type words of the description file mapped to the catalog's udt_name.
TYPE_MAP = {
    "text": "text",
    "varchar": "varchar",
    "uuid": "uuid",
    "jsonb": "jsonb",
    "json": "json",
    "boolean": "bool",
    "bool": "bool",
    "smallint": "int2",
    "int": "int4",
    "integer": "int4",
    "bigint": "int8",
    "real": "float4",
    "double_precision": "float8",
    "float8": "float8",
    "numeric": "numeric",
    "date": "date",
    "bytea": "bytea",
    "timestamp": "timestamp",
    "timestamptz": "timestamptz",
}


class UnknownType(Exception):
    pass


def _blank(text: str) -> str:
    """The text with comments and heredoc bodies replaced by spaces (newlines
    and positions kept). Strings are kept whole but skipped over, so a quote,
    brace or hash inside one is not read as syntax; block matching skips them
    too."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            i = j + 1
        elif c == "#" or text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        elif text.startswith("<<", i) and re.match(r"<<-?([A-Za-z_]+)[ \t]*\n", text[i:]):
            m = re.match(r"<<-?([A-Za-z_]+)[ \t]*\n", text[i:])
            tag = m.group(1)
            j = i + m.end()
            end = re.compile(r"^[ \t]*%s[ \t]*$" % re.escape(tag), re.M).search(text, j)
            stop = end.start() if end else n
            for k in range(j, stop):
                if out[k] != "\n":
                    out[k] = " "
            i = stop
        else:
            i += 1
    return "".join(out)


def _block_end(blank: str, open_at: int) -> int:
    """Index just after the brace that closes the one at open_at."""
    depth = 0
    i = open_at
    while i < len(blank):
        c = blank[i]
        if c == '"':
            i += 1
            while i < len(blank) and blank[i] != '"':
                i += 2 if blank[i] == "\\" else 1
        elif c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise ValueError("unbalanced braces from offset %d" % open_at)


def catalog_type(word: str) -> str:
    """Map a type as written in the file to the catalog's udt_name. A word the
    map does not know raises UnknownType naming it."""
    raw = word.strip()
    m = re.fullmatch(r'sql\("(.*)"\)', raw)
    inner = m.group(1).strip() if m else raw
    array = inner.endswith("[]")
    if array:
        inner = inner[:-2].strip()
    base = re.sub(r"\(.*\)$", "", inner).strip().lower().replace(" ", "_")
    if base not in TYPE_MAP:
        raise UnknownType("type word %r is not in TYPE_MAP" % base)
    return ("_" if array else "") + TYPE_MAP[base]


def parse_description(text: str) -> dict:
    """{"tables": {name: {"columns": {col: (udt, "YES"|"NO")}, "key": [cols]}},
    "views": [names]} from the text of the description file."""
    blank = _blank(text)
    tables: dict = {}
    views: list = []
    for m in re.finditer(r'(?m)^(table|view|materialized)\s+"([^"]+)"\s*\{', blank):
        kind, name = m.group(1), m.group(2)
        end = _block_end(blank, m.end() - 1)
        if kind != "table":
            views.append(name)
            continue
        body_blank = blank[m.end():end - 1]
        columns: dict = {}
        for c in re.finditer(r'(?m)^\s*column\s+"([^"]+)"\s*\{', body_blank):
            ce = _block_end(body_blank, c.end() - 1)
            cbb = body_blank[c.end():ce - 1]
            ty = re.search(r"(?m)^\s*type\s*=\s*(.+?)\s*$", cbb)
            nu = re.search(r"(?m)^\s*null\s*=\s*(true|false)\b", cbb)
            assert ty, "column %s.%s has no type" % (name, c.group(1))
            columns[c.group(1)] = (catalog_type(ty.group(1)), "YES" if nu and nu.group(1) == "true" else "NO")
        key: list = []
        p = re.search(r"(?m)^\s*primary_key\s*\{", body_blank)
        if p:
            pe = _block_end(body_blank, p.end() - 1)
            key = re.findall(r"column\.([A-Za-z0-9_]+)", body_blank[p.end():pe - 1])
        tables[name] = {"columns": columns, "key": key}
    return {"tables": tables, "views": views}


# ---------------------------------------------------------------------------
# The comparison
# ---------------------------------------------------------------------------

def differences(file_side: dict, catalog_side: dict) -> list[str]:
    """Plain sentences for every difference between the two sides, which have
    the shape parse_description returns. Reads nothing itself."""
    out: list[str] = []
    ft, ct = file_side["tables"], catalog_side["tables"]
    for t in sorted(set(ft) - set(ct)):
        out.append("table %s is only in the description file" % t)
    for t in sorted(set(ct) - set(ft)):
        out.append("table %s is only in the migrations" % t)
    for t in sorted(set(ft) & set(ct)):
        fc, cc = ft[t]["columns"], ct[t]["columns"]
        for c in sorted(set(fc) - set(cc)):
            out.append("column %s.%s is only in the description file" % (t, c))
        for c in sorted(set(cc) - set(fc)):
            out.append("column %s.%s is only in the migrations" % (t, c))
        for c in sorted(set(fc) & set(cc)):
            if fc[c][0] != cc[c][0]:
                out.append("type of %s.%s differs: file %s, migrations %s" % (t, c, fc[c][0], cc[c][0]))
            if fc[c][1] != cc[c][1]:
                out.append("null of %s.%s differs: file %s, migrations %s" % (t, c, fc[c][1], cc[c][1]))
        if list(ft[t]["key"]) != list(ct[t]["key"]):
            out.append("primary key of %s differs: file (%s), migrations (%s)"
                       % (t, ", ".join(ft[t]["key"]), ", ".join(ct[t]["key"])))
    for v in sorted(set(file_side["views"]) - set(catalog_side["views"])):
        out.append("view %s is only in the description file" % v)
    for v in sorted(set(catalog_side["views"]) - set(file_side["views"])):
        out.append("view %s is only in the migrations" % v)
    return out


def _parsed() -> dict:
    return parse_description(HCL.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Tests with no database
# ---------------------------------------------------------------------------

def test_parser_reads_the_real_file():
    side = _parsed()
    opened = re.findall(r'(?m)^table "([^"]+)" \{', HCL.read_text(encoding="utf-8"))
    assert len(opened) == len(set(opened))
    assert sorted(side["tables"]) == sorted(opened)
    assert sorted(side["views"]) == ["asset_lifecycle_summary", "effector_launcher_counts"]
    for t in ROLLUPS:
        cols = side["tables"][t]["columns"]
        for name, shape in ROLLUP_NEW_COLUMNS.items():
            assert cols.get(name) == shape, (t, name)
        assert side["tables"][t]["key"] == ROLLUP_KEY, t


def test_parser_ignores_braces_and_hashes_in_comments_strings_and_heredocs():
    text = '''
# table "ghost" { in a comment
table "t" {
  schema = schema.public
  // column "ghost" { }
  column "a" {
    type    = text # } trailing
    null    = false
    default = "} { # not a comment"
  }
  column "b" {
    type = sql("text[]")
    null = true
  }
  primary_key {
    columns = [column.a]
  }
}
view "v" {
  as = <<-SQL
    SELECT '}' AS x -- { table "ghost2" {
  SQL
}
'''
    side = parse_description(text)
    assert side == {
        "tables": {"t": {"columns": {"a": ("text", "NO"), "b": ("_text", "YES")}, "key": ["a"]}},
        "views": ["v"],
    }


def test_unknown_type_word_fails_and_names_the_word():
    text = 'table "t" {\n  column "a" {\n    type = hstore\n    null = false\n  }\n}\n'
    with pytest.raises(UnknownType, match="hstore"):
        parse_description(text)
    with pytest.raises(UnknownType, match="tsvector"):
        catalog_type('sql("tsvector[]")')


def _side() -> dict:
    return {
        "tables": {
            "a": {"columns": {"id": ("text", "NO"), "n": ("int4", "YES")}, "key": ["id"]},
            "b": {"columns": {"k1": ("text", "NO"), "k2": ("text", "NO")}, "key": ["k1", "k2"]},
        },
        "views": ["v"],
    }


def _copy(side: dict) -> dict:
    return {
        "tables": {t: {"columns": dict(d["columns"]), "key": list(d["key"])} for t, d in side["tables"].items()},
        "views": list(side["views"]),
    }


def test_differences_of_equal_sides_is_empty():
    assert differences(_side(), _copy(_side())) == []


def test_differences_table_only_in_the_file():
    f = _copy(_side())
    f["tables"]["extra"] = {"columns": {"id": ("text", "NO")}, "key": ["id"]}
    out = differences(f, _side())
    assert len(out) == 1 and "extra" in out[0] and "only in the description file" in out[0]


def test_differences_table_only_in_the_migrations():
    c = _copy(_side())
    c["tables"]["extra"] = {"columns": {"id": ("text", "NO")}, "key": ["id"]}
    out = differences(_side(), c)
    assert len(out) == 1 and "extra" in out[0] and "only in the migrations" in out[0]


def test_differences_column_only_on_one_side():
    f = _copy(_side())
    f["tables"]["a"]["columns"]["only_file"] = ("text", "YES")
    out = differences(f, _side())
    assert len(out) == 1 and "a.only_file" in out[0] and "only in the description file" in out[0]
    c = _copy(_side())
    c["tables"]["a"]["columns"]["only_mig"] = ("text", "YES")
    out = differences(_side(), c)
    assert len(out) == 1 and "a.only_mig" in out[0] and "only in the migrations" in out[0]


def test_differences_type():
    c = _copy(_side())
    c["tables"]["a"]["columns"]["n"] = ("int8", "YES")
    out = differences(_side(), c)
    assert len(out) == 1 and "a.n" in out[0] and "type" in out[0] and "int4" in out[0] and "int8" in out[0]


def test_differences_null():
    c = _copy(_side())
    c["tables"]["a"]["columns"]["n"] = ("int4", "NO")
    out = differences(_side(), c)
    assert len(out) == 1 and "a.n" in out[0] and "null" in out[0]


def test_differences_key():
    c = _copy(_side())
    c["tables"]["b"]["key"] = ["k2", "k1"]
    out = differences(_side(), c)
    assert len(out) == 1 and "primary key of b" in out[0] and "k1, k2" in out[0] and "k2, k1" in out[0]
    c["tables"]["b"]["key"] = ["k1"]
    out = differences(_side(), c)
    assert len(out) == 1 and "primary key of b" in out[0]


def test_differences_view_only_on_one_side():
    f = _copy(_side())
    f["views"].append("fv")
    out = differences(f, _side())
    assert len(out) == 1 and "view fv" in out[0] and "only in the description file" in out[0]
    c = _copy(_side())
    c["views"].append("cv")
    out = differences(_side(), c)
    assert len(out) == 1 and "view cv" in out[0] and "only in the migrations" in out[0]


# ---------------------------------------------------------------------------
# Tests with the database
# ---------------------------------------------------------------------------

def _pg_skip_reason() -> str | None:
    if not os.environ.get("OPENDDIL_TEST_PG_DSN"):
        return "OPENDDIL_TEST_PG_DSN is not set"
    if shutil.which("psql") is None:
        return "psql is not on PATH"
    return None


requires_pg = pytest.mark.skipif(_pg_skip_reason() is not None, reason=_pg_skip_reason() or "")


def _strip_txn(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").split("\n")
    return "\n".join(x for x in lines if x not in ("BEGIN;", "COMMIT;"))


def _chain() -> str:
    files = sorted(MIGRATIONS.glob("*.sql"))
    assert files, "no migrations found"
    return "\n".join(_strip_txn(f).rstrip("\n") for f in files)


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
  IF to_regclass('public.inventory_items') IS NOT NULL OR to_regclass('public.label_policy') IS NOT NULL THEN
    RAISE EXCEPTION 'the test database is not empty: this test needs a fresh database';
  END IF;
END
$guard$;
"""

CATALOG_QUERIES = """
SELECT 'table', table_name FROM information_schema.tables
 WHERE table_schema = 'public' AND table_type = 'BASE TABLE';
SELECT 'view', table_name FROM information_schema.tables
 WHERE table_schema = 'public' AND table_type = 'VIEW';
SELECT 'column', c.table_name, c.column_name, c.udt_name, c.is_nullable
  FROM information_schema.columns c
  JOIN information_schema.tables t
    ON t.table_schema = c.table_schema AND t.table_name = c.table_name
 WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE';
SELECT 'key', cl.relname, string_agg(a.attname, ',' ORDER BY k.ord)
  FROM pg_constraint con
  JOIN pg_class cl ON cl.oid = con.conrelid
  JOIN pg_namespace n ON n.oid = cl.relnamespace
  CROSS JOIN LATERAL unnest(con.conkey) WITH ORDINALITY AS k(attnum, ord)
  JOIN pg_attribute a ON a.attrelid = con.conrelid AND a.attnum = k.attnum
 WHERE con.contype = 'p' AND n.nspname = 'public'
 GROUP BY cl.relname, con.oid;
"""


def _catalog_side() -> dict:
    """Apply every migration in name order inside one transaction that is
    rolled back, and read the catalog of schema public."""
    script = "\n".join([
        "\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, _chain(), "", CATALOG_QUERIES, "ROLLBACK;", "",
    ])
    proc = _run_psql(script)
    assert proc.returncode == 0, proc.stderr
    tables: dict = {}
    views: list = []
    keys: dict = {}
    columns: list = []
    for line in proc.stdout.splitlines():
        if not line:
            continue
        tag, *rest = line.split("\t")
        if tag == "table":
            tables[rest[0]] = {"columns": {}, "key": []}
        elif tag == "view":
            views.append(rest[0])
        elif tag == "column":
            columns.append(rest)
        elif tag == "key":
            keys[rest[0]] = rest[1].split(",")
    for table, column, udt, nullable in columns:
        tables[table]["columns"][column] = (udt, nullable)
    for table, key in keys.items():
        if table in tables:
            tables[table]["key"] = key
    return {"tables": tables, "views": views}


@requires_pg
def test_description_file_equals_the_migrations():
    found = differences(_parsed(), _catalog_side())
    assert not found, "the description file and the migrations differ:\n  " + "\n  ".join(found)


# ---------------------------------------------------------------------------
# Plants: the real file's text, changed in memory, through the same parser
# ---------------------------------------------------------------------------

def _plant(table: str, old: str, new: str) -> dict:
    """parse_description of the real file's text with `old` replaced by `new`
    inside the block of `table`. Fails if the table header, or `old` inside the
    block, is not in the file exactly once, so a later edit of the file cannot
    turn a plant into a no-op."""
    text = HCL.read_text(encoding="utf-8")
    header = 'table "%s" {\n' % table
    assert text.count(header) == 1, "plant: %r is in the file %d times, wanted once" % (header, text.count(header))
    start = text.index(header)
    end = text.index("\n}\n", start) + 3
    block = text[start:end]
    assert block.count(old) == 1, "plant: %r is in table %s %d times, wanted once" % (old, table, block.count(old))
    assert old != new
    return parse_description(text[:start] + block.replace(old, new) + text[end:])


_SERIAL = 'column "serial" {\n    type = text\n    null = true\n  }'


def _assert_one_line(planted: dict, *must_name: str) -> None:
    found = differences(planted, _catalog_side())
    assert len(found) == 1, "wanted exactly one difference, got:\n  " + "\n  ".join(found)
    for word in must_name:
        assert word in found[0], (word, found[0])


@requires_pg
def test_plant_column_type_changed_in_the_file():
    planted = _plant("asset_declaration", _SERIAL, _SERIAL.replace("type = text", "type = boolean"))
    _assert_one_line(planted, "asset_declaration.serial", "type")


@requires_pg
def test_plant_column_null_rule_changed_in_the_file():
    planted = _plant("asset_declaration", _SERIAL, _SERIAL.replace("null = true", "null = false"))
    _assert_one_line(planted, "asset_declaration.serial", "null")


@requires_pg
def test_plant_column_renamed_in_the_file():
    # A rename shows as two lines, one for each side: the comparison does not
    # guess that the two names are one column.
    planted = _plant("asset_declaration", 'column "serial" {', 'column "serial_no" {')
    found = differences(planted, _catalog_side())
    assert sorted(found) == [
        "column asset_declaration.serial is only in the migrations",
        "column asset_declaration.serial_no is only in the description file",
    ], found


@requires_pg
def test_plant_primary_key_column_dropped_in_the_file():
    # Dropping one of the two key columns (not reordering): the comparison is
    # order-sensitive, but a drop is the plainer break and changes the length.
    planted = _plant("parts_availability",
                     "columns = [column.site, column.part_ref]", "columns = [column.site]")
    _assert_one_line(planted, "primary key of parts_availability", "part_ref")
