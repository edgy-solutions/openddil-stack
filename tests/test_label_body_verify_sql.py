"""
Label body verification in the store: label_verify, label_nation_matches, the
counted refusals, the declaration columns, and the replaced label_key_stamp.

schema/migrations/20261202000000_label_body_verify.sql builds on the lk1 and lk2
functions (20261115000000, 20261117000000) and on the trigger of 20261121000000.
Its design is DRAFT-DESIGN-first-dimension-slice sections 2.2, 3.5 and 4.6.

What runs where:
  * The structural tests need nothing: the migration's text, schema.hcl, the
    atlas.sum entry, and the vector file's own arithmetic.
  * The postgres tests run only when OPENDDIL_TEST_PG_DSN is set and psql is on
    PATH; otherwise they skip, and the skip reason names which is missing (CI
    sets both and fails the job on any skip). Each runs the whole migration
    chain inside BEGIN ... ROLLBACK (the files' own BEGIN; and COMMIT; lines
    removed), so the database must hold none of the stack's tables to begin
    with, and nothing is left behind.

Fixtures use invented values only: nations ATL, BDR, CRD; holders H1, H2;
policy ids example:policy-1, example:policy-2 and urn:oid:1.3.6.1.4.1.32473.N.

The helpers below are copied from tests/test_label_key_compat_sql.py, not
imported from it.

Standard library plus pytest only.
"""
from __future__ import annotations

import hashlib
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
MIGRATION = MIGRATIONS / "20261202000000_label_body_verify.sql"
PREVIOUS = MIGRATIONS / "20261121000000_label_key_compat_columns.sql"
HCL = REPO_ROOT / "schema" / "schema.hcl"
VECTORS = Path(__file__).parent / "vectors"
CHAIN_VECTORS = VECTORS / "first_dimension_chain.json"
LK1_VECTORS = VECTORS / "lk1.json"
LK2_VECTORS = VECTORS / "lk2.json"

NULL_MARK = "<NULL>"
POLICY_1 = "example:policy-1"
POLICY_2 = "urn:oid:1.3.6.1.4.1.32473.2"
ZERO_KEY = "lk2:" + "0" * 64


def _text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _code() -> str:
    return "\n".join(x for x in _text().split("\n") if not x.lstrip().startswith("--"))


def _hcl_table(name: str) -> str:
    m = re.search(r'^table "%s" \{\n(.*?)^\}\n' % name, HCL.read_text(encoding="utf-8"), re.S | re.M)
    assert m, name
    return m.group(1)


def _strip_txn(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").split("\n")
    return "\n".join(x for x in lines if x not in ("BEGIN;", "COMMIT;"))


def _chain(include_new: bool = True) -> str:
    files = sorted(MIGRATIONS.glob("*.sql"))
    if not include_new:
        files = [f for f in files if f.name < MIGRATION.name]
    return "\n".join(_strip_txn(f).rstrip("\n") for f in files)


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _lk2_key(policy: str, authors: list[str] | None, release: list[str] | None, parts: list[str]) -> str:
    """The lk2 key by arithmetic, independent of the SQL: ADR-0055 section 2a."""
    author_text = "@rollup" if authors is None else ",".join(sorted(set(authors)))
    release_text = "~" if release is None else ",".join(sorted(set(release)))
    canonical = "|".join(["lk2", policy, "nation", author_text, release_text] + parts)
    return "lk2:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


CHAIN = _load(CHAIN_VECTORS)
CASES = {c["name"]: c for c in CHAIN["cases"]}
KEYED = [c for c in CHAIN["cases"] if "label_key" in c["expect"]]
H1_ONLY = CASES["h1_only"]["expect"]
RELEASE_BDR = CASES["release_bdr_no_holder"]["expect"]
DECLS = _load(LK2_VECTORS)["declarations"]


# ---------------------------------------------------------------------------
# Postgres-free tests
# ---------------------------------------------------------------------------

def test_migration_sorts_after_the_compat_migration_and_is_in_atlas_sum():
    assert MIGRATION.name > PREVIOUS.name
    assert max(p.name for p in MIGRATIONS.glob("*.sql")) == MIGRATION.name
    sum_lines = (MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    assert any(x.startswith(MIGRATION.name + " h1:") for x in sum_lines)


def test_own_transaction_with_local_timeouts_and_version_guard():
    statements = [x for x in _text().split("\n") if x.strip() and not x.startswith("--")]
    assert statements[0] == "BEGIN;"
    assert re.fullmatch(r"SET LOCAL lock_timeout = '\d+m?s';", statements[1])
    assert re.fullmatch(r"SET LOCAL statement_timeout = '\d+m?s';", statements[2])
    assert statements[-1] == "COMMIT;"
    assert "110000" in _text()
    assert "server_version_num" in _text()


def test_the_trigger_function_is_replaced_not_a_second_trigger_added():
    code = _code()
    assert code.count('CREATE OR REPLACE FUNCTION "public"."label_key_stamp"') == 1
    assert "CREATE TRIGGER" not in code.upper()
    assert "DROP TRIGGER" not in code.upper()


def test_new_columns_checks_and_table_are_in_the_migration():
    code = _code()
    assert re.search(r'ALTER TABLE "public"\."asset_declaration"\s+ADD COLUMN IF NOT EXISTS "dims" jsonb NULL,\s+'
                     r'ADD COLUMN IF NOT EXISTS "declared_under" text NULL;', code)
    assert 'CONSTRAINT "asset_declaration_dims_check"' in code
    assert "jsonb_typeof(\"dims\") = 'object'" in code and "? 'nation'" in code
    assert re.search(r'ALTER TABLE "public"\."label_policy"\s+ADD COLUMN IF NOT EXISTS "declaration" jsonb NULL;', code)
    assert 'CONSTRAINT "label_policy_declaration_check"' in code
    assert "\"declaration\" ->> 'policy_id' = \"policy_id\"" in code
    assert 'CREATE TABLE IF NOT EXISTS "public"."label_refusal"' in code
    assert 'PRIMARY KEY ("table_name", "reason", "dimension")' in code


def test_the_two_functions_are_immutable_parallel_safe_and_label_verify_reads_no_table():
    text = _text()
    for fn in ("label_verify", "label_nation_matches"):
        assert re.search(r'FUNCTION "public"\."%s"\(.*?\)\s+RETURNS \w+\s+LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE' % fn,
                         text, re.S), fn
    start = text.index('CREATE OR REPLACE FUNCTION "public"."label_verify"')
    end = text.index('CREATE OR REPLACE FUNCTION', start + 10)
    body = text[start:end]
    assert '"public"."label_policy"' not in body and '"public"."label_registry"' not in body
    assert "INSERT" not in body and "EXCEPTION" not in body


def test_the_stamp_never_raises_and_counts_through_one_upsert():
    text = _text()
    start = text.index('CREATE OR REPLACE FUNCTION "public"."label_key_stamp"')
    end = text.index("$fn$;", text.index("$fn$", start + 10) + 5)
    body = "\n".join(x for x in text[start:end].split("\n") if not x.lstrip().startswith("--"))
    assert "RAISE" not in body and "EXCEPTION" not in body
    assert body.count('INSERT INTO "public"."label_refusal"') == 1
    assert 'ON CONFLICT ("table_name", "reason", "dimension")' in body


def test_the_update_rule_is_written_in_the_trigger_comment():
    text = _text()
    assert "no-op" in text and "SET originator_nation = originator_nation" in text
    assert "OLD.label" in text and "OLD.label_key" in text


def test_schema_hcl_carries_the_new_columns_checks_and_table():
    decl = _hcl_table("asset_declaration")
    assert re.search(r'column "dims" \{\s+type = jsonb\s+null = true\s+\}', decl)
    assert re.search(r'column "declared_under" \{\s+type = text\s+null = true\s+\}', decl)
    assert 'check "asset_declaration_dims_check"' in decl and "jsonb_typeof(dims) = 'object'" in decl
    policy = _hcl_table("label_policy")
    assert re.search(r'column "declaration" \{\s+type = jsonb\s+null = true\s+\}', policy)
    assert 'check "label_policy_declaration_check"' in policy
    assert "declaration ->> 'policy_id' = policy_id" in policy
    refusal = _hcl_table("label_refusal")
    for c in ("table_name", "reason", "dimension", "n", "first_at", "last_at"):
        assert 'column "%s"' % c in refusal, c
    assert re.search(r"primary_key \{\s+columns = \[column\.table_name, column\.reason, column\.dimension\]", refusal)


def test_the_vector_copy_is_the_recorded_bytes():
    source = (VECTORS / "SOURCE-first-dimension.md").read_text(encoding="utf-8")
    digest = hashlib.sha256(CHAIN_VECTORS.read_bytes()).hexdigest()
    assert digest in source
    assert b"\r" not in CHAIN_VECTORS.read_bytes()


def test_vector_arithmetic_reproduces_the_chain_keys():
    assert _lk2_key(POLICY_2, ["ATL"], None, ["data_rights_holder", "H1"]) == H1_ONLY["label_key"]
    assert _lk2_key(POLICY_2, ["ATL"], ["BDR"], ["data_rights_holder", ""]) == RELEASE_BDR["label_key"]
    assert [c["name"] for c in KEYED] == ["h1_only", "release_bdr_no_holder"]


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


def _lit(value: str | None) -> str:
    if value is None:
        return "NULL"
    return "'" + value.replace("'", "''") + "'"


def _arr(values: list | None) -> str:
    if values is None:
        return "NULL::text[]"
    if not values:
        return "ARRAY[]::text[]"
    return "ARRAY[" + ", ".join(_lit(x) for x in values) + "]::text[]"


def _jb(value) -> str:
    return _lit(json.dumps(value)) + "::jsonb"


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


def _run(body: str, include_new: bool = True) -> dict[str, list[list[str]]]:
    """Run FRESH_GUARD, the chain, then `body`, all in one transaction that is
    rolled back. Returns {tag: [row fields after the tag, ...]}."""
    script = "\n".join([
        "\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, _chain(include_new), "", body, "ROLLBACK;", "",
    ])
    proc = _run_psql(script)
    assert proc.returncode == 0, proc.stderr
    rows: dict[str, list[list[str]]] = {}
    for line in proc.stdout.splitlines():
        if line:
            parts = line.split("\t")
            rows.setdefault(parts[0], []).append(parts[1:])
    return rows


def _tag(tag: str, select: str) -> str:
    cols = [c.strip() for c in select.split("|||")]
    inner = ", ".join("coalesce((%s)::text, '%s')" % (c, NULL_MARK) for c in cols)
    return "SELECT %s, %s;" % (_lit(tag), inner)


def _row(tag: str, table: str, pk: str, id_: str) -> str:
    return ("SELECT %s, %s, coalesce(label_key, '%s'), coalesce(label::text, '%s') FROM %s WHERE %s = %s;"
            % (_lit(tag), _lit(id_), NULL_MARK, NULL_MARK, table, pk, _lit(id_)))


def _refusals(tag: str) -> str:
    return "SELECT %s, table_name, reason, dimension, n FROM label_refusal ORDER BY 2, 3, 4;" % _lit(tag)


def _policy(policy_id: str = POLICY_1, declaration: dict | None = None) -> str:
    """Replace the singleton policy row (optionally with a declaration)."""
    return ("DELETE FROM label_policy; "
            "INSERT INTO label_policy (policy_id, declared_by, declared_at, declaration) "
            "VALUES (%s, 'example', now(), %s);"
            % (_lit(policy_id), _jb(declaration) if declaration is not None else "NULL"))


def _policy_plain(policy_id: str = POLICY_1) -> str:
    """The row as 20261121000000 knows it (no declaration column)."""
    return ("INSERT INTO label_policy (policy_id, declared_by, declared_at) VALUES (%s, 'example', now());"
            % _lit(policy_id))


def _decl(name: str, policy_id: str | None = None) -> dict:
    d = json.loads(json.dumps(DECLS[name]))
    if policy_id is not None:
        d["policy_id"] = policy_id
    return d


NATION_ONLY_P2 = _decl("nation_only", POLICY_2)
TWO_DIM_P2 = _decl("nation_rights")
assert TWO_DIM_P2["policy_id"] == POLICY_2


def _ins(table_id: str, nation: str | None, release: list | None, key: str | None = None,
         body: dict | None = None, table: str = "inventory_items") -> str:
    """One row, with or without a body. asset_declaration needs a non-NULL
    releasable_to (its column is NOT NULL)."""
    label = "NULL" if body is None else _jb(body)
    if table == "inventory_items":
        return ("INSERT INTO inventory_items (id, name, originator_nation, releasable_to, label_key, label) "
                "VALUES (%s, 'n', %s, %s, %s, %s);"
                % (_lit(table_id), _lit(nation), _arr(release), _lit(key), label))
    assert table == "asset_declaration" and release is not None
    return ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, declared_by, "
            "declared_at, source, edge_id, owning_tier, label_key, label) "
            "VALUES (%s, 'u', %s, %s, 'example', now(), 'declare', 'e1', 'edge', %s, %s);"
            % (_lit(table_id), _lit(nation), _arr(release), _lit(key), label))


def _pk(table: str) -> str:
    return "id" if table == "inventory_items" else "asset_id"


def _stored(row: list[str]) -> tuple[str | None, dict | None]:
    key, label = row[1], row[2]
    return (None if key == NULL_MARK else key, None if label == NULL_MARK else json.loads(label))


def _h_body(holders, release=None, authors=("ATL",), policy=POLICY_2, **extra) -> dict:
    body = {"policy": policy, "v": 2,
            "dims": {"data_rights_holder": holders, "nation": {"author": list(authors), "release": release}}}
    body.update(extra)
    return body


# 1. The chain vectors -------------------------------------------------------

@requires_pg
def test_every_keyed_chain_case_is_stored_as_given_in_both_tables():
    lines = []
    for c in KEYED:
        lines.append(_ins("i_" + c["name"], c["originator_nation"], c["releasable_to"],
                          c["expect"]["label_key"], c["expect"]["body"]))
        # asset_declaration's releasable_to is NOT NULL, so a case with a NULL
        # release can only go into inventory_items.
        if c["releasable_to"] is not None:
            lines.append(_ins("a_" + c["name"], c["originator_nation"], c["releasable_to"],
                              c["expect"]["label_key"], c["expect"]["body"], table="asset_declaration"))
            lines.append(_row("a", "asset_declaration", "asset_id", "a_" + c["name"]))
        lines.append(_row("i", "inventory_items", "id", "i_" + c["name"]))
    # Again with this tier holding the body's own policy and its declaration.
    lines.append(_policy(POLICY_2, TWO_DIM_P2))
    for c in KEYED:
        lines.append(_ins("p_" + c["name"], c["originator_nation"], c["releasable_to"],
                          c["expect"]["label_key"], c["expect"]["body"]))
        lines.append(_row("p", "inventory_items", "id", "p_" + c["name"]))
    lines.append(_tag("registry", "(SELECT count(*) FROM label_registry)"))
    lines.append(_tag("registry_match", "(SELECT count(*) FROM label_registry r WHERE r.label_key IN (%s))"
                      % ", ".join(_lit(c["expect"]["label_key"]) for c in KEYED)))
    lines.append(_tag("refusals", "(SELECT count(*) FROM label_refusal)"))
    rows = _run("\n".join(lines))
    assert len(KEYED) == 2
    for tag, prefix in (("i", "i_"), ("p", "p_")):
        got = {r[0]: _stored(r) for r in rows[tag]}
        for c in KEYED:
            assert got[prefix + c["name"]] == (c["expect"]["label_key"], c["expect"]["body"]), (tag, c["name"])
    got = {r[0]: _stored(r) for r in rows["a"]}
    assert got["a_release_bdr_no_holder"] == (RELEASE_BDR["label_key"], RELEASE_BDR["body"])
    assert rows["registry"] == [["2"]] and rows["registry_match"] == [["2"]]
    assert rows["refusals"] == [["0"]]


# 2. lk1 vectors, as bodies --------------------------------------------------

@requires_pg
def test_lk1_vectors_given_as_a_body_key_the_same_as_the_column_path():
    keyed = [v for v in _load(LK1_VECTORS) if v["label_key"]]
    assert keyed
    lines = []
    for v in keyed:
        lines.append(_policy(v["policy_id"]))
        lines.append(_ins("c_" + v["name"], v["originator_nation"], v["releasable_to"]))
        lines.append(_ins("b_" + v["name"], v["originator_nation"], v["releasable_to"], v["label_key"], v["label"]))
        lines.append(_row("col", "inventory_items", "id", "c_" + v["name"]))
        lines.append(_row("body", "inventory_items", "id", "b_" + v["name"]))
    lines.append(_tag("refusals", "(SELECT count(*) FROM label_refusal)"))
    rows = _run("\n".join(lines))
    col = {r[0]: _stored(r) for r in rows["col"]}
    body = {r[0]: _stored(r) for r in rows["body"]}
    for v in keyed:
        assert col["c_" + v["name"]] == (v["label_key"], v["label"]), v["name"]
        assert body["b_" + v["name"]] == col["c_" + v["name"]], v["name"]
    assert rows["refusals"] == [["0"]]


# 3. lk2 vectors, as bodies --------------------------------------------------

def _columns_for(label: dict) -> tuple[str, list | None]:
    nation = label["dims"]["nation"]
    author = nation.get("author")
    originator = "ATL" if author is None else (author if isinstance(author, str) else author[0])
    return originator, nation["release"]


@requires_pg
def test_every_keyed_lk2_vector_is_accepted_as_a_body_with_matching_columns():
    keyed = [v for v in _load(LK2_VECTORS)["vectors"] if v.get("label_key")]
    assert len(keyed) == 18
    lines = []
    for v in keyed:
        nation, release = _columns_for(v["label"])
        lines.append(_ins("v_" + v["name"], nation, release, v["label_key"], v["label"]))
        lines.append(_row("v", "inventory_items", "id", "v_" + v["name"]))
    lines.append(_tag("refusals", "(SELECT count(*) FROM label_refusal)"))
    rows = _run("\n".join(lines))
    got = {r[0]: _stored(r) for r in rows["v"]}
    # None is skipped: a rollup body takes originator_nation ATL, which is not
    # compared; a multi-author body takes its first author, which is one of them.
    for v in keyed:
        assert got["v_" + v["name"]] == (v["label_key"], v["label"]), v["name"]
    assert rows["refusals"] == [["0"]]


# 4. One test per refusal ----------------------------------------------------

def _refusal_case(reason: str, dimension: str, write, setup: str = "", table: str = "inventory_items") -> None:
    pk = _pk(table)
    lines = [setup, write("r1"), _row("one", table, pk, "r1"), _refusals("c1"),
             write("r2"), _row("two", table, pk, "r2"), _refusals("c2")]
    rows = _run("\n".join(lines))
    sentinel = "refused:" + reason
    assert rows["one"] == [["r1", sentinel, NULL_MARK]]
    assert rows["two"] == [["r2", sentinel, NULL_MARK]]
    assert rows["c1"] == [[table, reason, dimension, "1"]]
    assert rows["c2"] == [[table, reason, dimension, "2"]]


@requires_pg
def test_refusal_label_key_mismatch_key_of_one_body_with_another():
    h2 = _h_body(["H2"])
    _refusal_case("label_key_mismatch", "",
                  lambda i: _ins(i, "ATL", None, H1_ONLY["label_key"], h2))


@requires_pg
def test_refusal_label_key_mismatch_version_and_form_disagree():
    # A v=2 body whose key is an lk2 key but whose content is a one-author
    # nation-only label, which is really lk1.
    really_lk1 = {"policy": POLICY_2, "v": 2, "dims": {"nation": {"author": ["ATL"], "release": None}}}
    _refusal_case("label_key_mismatch", "",
                  lambda i: _ins(i, "ATL", None, ZERO_KEY, really_lk1))
    # And a v=1 body claimed under an lk2 key: the digit disagrees.
    lk1_body = {"policy": POLICY_1, "v": 1, "dims": {"nation": {"author": "ATL", "release": None}}}
    _refusal_case("label_key_mismatch", "",
                  lambda i: _ins(i, "ATL", None, ZERO_KEY, lk1_body))


@requires_pg
def test_refusal_label_columns_mismatch_body_says_atl_column_says_bdr():
    _refusal_case("label_columns_mismatch", "",
                  lambda i: _ins(i, "BDR", None, H1_ONLY["label_key"], H1_ONLY["body"]))


@requires_pg
def test_refusal_label_columns_mismatch_release_differs():
    _refusal_case("label_columns_mismatch", "",
                  lambda i: _ins(i, "ATL", ["CRD"], H1_ONLY["label_key"], H1_ONLY["body"]))


@requires_pg
def test_refusal_author_empty_names_nation():
    body = _h_body(["H1"], authors=())
    _refusal_case("author_empty", "nation", lambda i: _ins(i, "ATL", None, ZERO_KEY, body))


@requires_pg
def test_refusal_life_malformed():
    body = dict(H1_ONLY["body"])
    body["life"] = {}
    _refusal_case("life_malformed", "", lambda i: _ins(i, "ATL", None, H1_ONLY["label_key"], body))


@requires_pg
def test_refusal_body_malformed_extra_top_level_key():
    body = dict(H1_ONLY["body"])
    body["extra"] = 1
    _refusal_case("body_malformed", "", lambda i: _ins(i, "ATL", None, H1_ONLY["label_key"], body))


@requires_pg
def test_refusal_dimension_undeclared_names_the_dimension():
    setup = _policy(POLICY_2, NATION_ONLY_P2)
    _refusal_case("dimension_undeclared", "data_rights_holder",
                  lambda i: _ins(i, "ATL", None, H1_ONLY["label_key"], H1_ONLY["body"]), setup=setup)


@requires_pg
def test_refusal_label_body_absent_under_a_two_dimension_policy():
    setup = _policy(POLICY_2, TWO_DIM_P2)
    _refusal_case("label_body_absent", "", lambda i: _ins(i, "ATL", ["BDR"]), setup=setup)


@requires_pg
def test_refusal_is_the_same_in_asset_declaration():
    # The count is per table: the same refusal in a second table is its own row.
    _refusal_case("label_columns_mismatch", "",
                  lambda i: _ins(i, "BDR", ["BDR"], RELEASE_BDR["label_key"], RELEASE_BDR["body"],
                                 table="asset_declaration"),
                  table="asset_declaration")


# 5, 6. Policies this tier holds or does not hold -----------------------------

@requires_pg
def test_a_body_under_policy_p_is_keyed_under_p_where_the_row_is_q():
    keyed = [v for v in _load(LK2_VECTORS)["vectors"] if v["name"] == "composite_release"][0]
    assert keyed["label"]["policy"] != POLICY_2
    nation, release = _columns_for(keyed["label"])
    rows = _run("\n".join([
        _policy(POLICY_2, TWO_DIM_P2),
        _ins("q1", nation, release, keyed["label_key"], keyed["label"]),
        _row("row", "inventory_items", "id", "q1"),
        _tag("refusals", "(SELECT count(*) FROM label_refusal)"),
    ]))
    assert _stored(rows["row"][0]) == (keyed["label_key"], keyed["label"])
    assert rows["refusals"] == [["0"]]


@requires_pg
def test_a_body_naming_a_policy_no_row_holds_is_keyed():
    rows = _run("\n".join([
        _ins("n1", "ATL", None, H1_ONLY["label_key"], H1_ONLY["body"]),
        _row("row", "inventory_items", "id", "n1"),
        _tag("policy_rows", "(SELECT count(*) FROM label_policy)"),
        _tag("refusals", "(SELECT count(*) FROM label_refusal)"),
    ]))
    assert rows["policy_rows"] == [["0"]]
    assert _stored(rows["row"][0]) == (H1_ONLY["label_key"], H1_ONLY["body"])
    assert rows["refusals"] == [["0"]]


# 7. No body ----------------------------------------------------------------

NO_BODY_ROWS = [("a_bdr", "ATL", ["BDR"]), ("a_abs", "ATL", None), ("a_emp", "ATL", []),
                ("a_dup", "ATL", ["CRD", "BDR", "CRD"]), ("no_nat", None, ["BDR"])]


@requires_pg
def test_no_body_under_a_nation_only_policy_is_byte_equal_to_the_compat_migration():
    def lines(policy_sql: str) -> list[str]:
        out = [policy_sql]
        out += [_ins(i, n, r) for i, n, r in NO_BODY_ROWS]
        out += [_row("row", "inventory_items", "id", i) for i, _, _ in NO_BODY_ROWS]
        return out

    # The reference: the chain as it stood before this migration.
    before = {r[0]: r[1:] for r in _run("\n".join(lines(_policy_plain())), include_new=False)["row"]}
    assert len(before) == len(NO_BODY_ROWS)
    assert before["a_bdr"][0] != NULL_MARK and before["no_nat"][0] == NULL_MARK
    for decl in (None, _decl("legacy_nation_only")):
        after = {r[0]: r[1:] for r in _run("\n".join(lines(_policy(POLICY_1, decl))))["row"]}
        assert after == before, decl


# 8. UPDATE rules -----------------------------------------------------------

@requires_pg
def test_update_that_changes_neither_nation_nor_label_keeps_a_body_stamped_key():
    key, body = H1_ONLY["label_key"], H1_ONLY["body"]
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("k1", "ATL", None, key, body),
        _row("before", "inventory_items", "id", "k1"),
        "UPDATE inventory_items SET name = 'renamed' WHERE id = 'k1';",
        _row("renamed", "inventory_items", "id", "k1"),
        "UPDATE inventory_items SET originator_nation = originator_nation, releasable_to = releasable_to WHERE id = 'k1';",
        _row("noop", "inventory_items", "id", "k1"),
        _tag("refusals", "(SELECT count(*) FROM label_refusal)"),
    ]))
    assert _stored(rows["before"][0]) == (key, body)
    assert rows["renamed"] == rows["before"] and rows["noop"] == rows["before"]
    assert rows["refusals"] == [["0"]]


@requires_pg
def test_update_that_moves_nation_under_an_lk2_body_reverifies_it_and_never_rekeys():
    # Re-keying an lk2 body from the columns would drop the holder dimension and
    # admit the row by nation alone, so the stored body is checked against the
    # moved columns instead, under any declaration.
    assert H1_ONLY["label_key"].startswith("lk2:")
    key, body = H1_ONLY["label_key"], H1_ONLY["body"]
    move = "UPDATE inventory_items SET originator_nation = 'BDR' WHERE id = %s;"
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("m1", "ATL", None, key, body),
        move % _lit("m1"),
        _row("nation_only", "inventory_items", "id", "m1"),
        _policy(POLICY_2, TWO_DIM_P2),
        _ins("m2", "ATL", None, key, body),
        move % _lit("m2"),
        _row("two_dim", "inventory_items", "id", "m2"),
        _refusals("count"),
    ]))
    assert rows["nation_only"] == [["m1", "refused:label_columns_mismatch", NULL_MARK]]
    assert rows["two_dim"] == [["m2", "refused:label_columns_mismatch", NULL_MARK]]
    assert rows["count"] == [["inventory_items", "label_columns_mismatch", "", "2"]]


@requires_pg
def test_update_that_moves_nation_under_an_lk1_body_rekeys_from_the_columns_or_counts_absent():
    move = "UPDATE inventory_items SET originator_nation = %s WHERE id = 'n1';"
    rows = _run("\n".join([
        # Nation-only policy: a no-body row is lk1; moving nation re-keys it from the columns.
        _policy(POLICY_1),
        _ins("n1", "ATL", None),
        _row("before", "inventory_items", "id", "n1"),
        move % _lit("BDR"),
        _row("nation_only", "inventory_items", "id", "n1"),
        _tag("expect", "\"public\".\"lk1_key\"(%s, 'BDR', NULL::text[]) ||| \"public\".\"lk1_label\"(%s, 'BDR', NULL::text[])"
             % (_lit(POLICY_1), _lit(POLICY_1))),
        _tag("refusals_before", "(SELECT count(*) FROM label_refusal)"),
        # Two-dimension policy: the column path gives no key, and the absence is counted.
        _policy(POLICY_2, TWO_DIM_P2),
        move % _lit("ATL"),
        _row("two_dim", "inventory_items", "id", "n1"),
        _refusals("count"),
    ]))
    assert rows["before"][0][1].startswith("lk1:")
    row = rows["nation_only"][0]
    assert [row[1], row[2]] == [rows["expect"][0][0], rows["expect"][0][1]]
    assert json.loads(row[2])["v"] == 1
    assert rows["refusals_before"] == [["0"]]
    assert rows["two_dim"] == [["n1", "refused:label_body_absent", NULL_MARK]]
    assert rows["count"] == [["inventory_items", "label_body_absent", "", "1"]]


@requires_pg
def test_update_that_supplies_a_body_reverifies_it():
    rows = _run("\n".join([
        _ins("s1", "ATL", None, H1_ONLY["label_key"], H1_ONLY["body"]),
        # A good new body, with its columns: accepted under its own key.
        "UPDATE inventory_items SET releasable_to = ARRAY['BDR']::text[], label_key = %s, label = %s WHERE id = 's1';"
        % (_lit(RELEASE_BDR["label_key"]), _jb(RELEASE_BDR["body"])),
        _row("good", "inventory_items", "id", "s1"),
        _refusals("c0"),
        # A new body whose key belongs to another body: refused and counted.
        "UPDATE inventory_items SET label_key = %s, label = %s WHERE id = 's1';"
        % (_lit(H1_ONLY["label_key"]), _jb(_h_body(["H2"], release=["BDR"]))),
        _row("bad", "inventory_items", "id", "s1"),
        _refusals("c1"),
    ]))
    assert _stored(rows["good"][0]) == (RELEASE_BDR["label_key"], RELEASE_BDR["body"])
    assert "c0" not in rows
    assert rows["bad"] == [["s1", "refused:label_key_mismatch", NULL_MARK]]
    assert rows["c1"] == [["inventory_items", "label_key_mismatch", "", "1"]]


@requires_pg
def test_no_op_update_on_a_null_keyed_row_keys_it_or_counts_absent():
    noop = "UPDATE inventory_items SET originator_nation = originator_nation WHERE id = %s;"
    rows = _run("\n".join([
        # Written before any policy row: NULL key. Then the policy arrives.
        _ins("z1", "ATL", ["BDR"]),
        _ins("z2", "ATL", ["BDR"]),
        _row("unkeyed", "inventory_items", "id", "z1"),
        _policy(POLICY_1),
        noop % _lit("z1"),
        _row("keyed", "inventory_items", "id", "z1"),
        _tag("expect", "\"public\".\"lk1_key\"(%s, 'ATL', ARRAY['BDR']::text[])" % _lit(POLICY_1)),
        _tag("refusals_before", "(SELECT count(*) FROM label_refusal)"),
        # z2 was written before any policy row too: under a two-dimension policy the
        # same no-op write gets NULL and is counted.
        _policy(POLICY_2, TWO_DIM_P2),
        noop % _lit("z2"),
        _row("absent", "inventory_items", "id", "z2"),
        _refusals("count"),
    ]))
    assert rows["unkeyed"] == [["z1", NULL_MARK, NULL_MARK]]
    assert rows["keyed"][0][1] == rows["expect"][0][0] and rows["keyed"][0][1].startswith("lk1:")
    assert rows["refusals_before"] == [["0"]]
    assert rows["absent"] == [["z2", "refused:label_body_absent", NULL_MARK]]
    assert rows["count"] == [["inventory_items", "label_body_absent", "", "1"]]


# 8b. Refused rows stay refused through an upsert and the #8 backfill ----------

def _upsert(table_id: str, key: str, body: dict) -> str:
    return ("INSERT INTO inventory_items (id, name, originator_nation, releasable_to, label_key, label) "
            "VALUES (%s, 'n2', 'ATL', NULL, %s, %s) ON CONFLICT (id) DO UPDATE SET "
            "label = EXCLUDED.label, label_key = EXCLUDED.label_key, name = EXCLUDED.name;"
            % (_lit(table_id), _lit(key), _jb(body)))


@requires_pg
def test_upsert_of_a_refused_body_over_an_existing_row_stays_refused_and_counts_once():
    wrong = _h_body(["H2"])
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("u1", "ATL", None),
        _row("before", "inventory_items", "id", "u1"),
        _upsert("u1", H1_ONLY["label_key"], wrong),
        _row("after", "inventory_items", "id", "u1"),
        _refusals("count"),
    ]))
    assert rows["before"][0][1].startswith("lk1:")
    assert rows["after"] == [["u1", "refused:label_key_mismatch", NULL_MARK]]
    assert rows["count"] == [["inventory_items", "label_key_mismatch", "", "1"]]


@requires_pg
def test_upsert_of_a_refused_body_over_an_already_refused_row_stays_refused():
    wrong = _h_body(["H2"])
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("u2", "ATL", None, H1_ONLY["label_key"], wrong),
        _row("first", "inventory_items", "id", "u2"),
        _refusals("c1"),
        _upsert("u2", H1_ONLY["label_key"], wrong),
        _row("second", "inventory_items", "id", "u2"),
        _refusals("c2"),
    ]))
    assert rows["first"] == [["u2", "refused:label_key_mismatch", NULL_MARK]]
    assert rows["second"] == rows["first"]
    assert rows["c1"] == [["inventory_items", "label_key_mismatch", "", "1"]]
    # One count per statement: the BEFORE INSERT trigger counts, the BEFORE UPDATE one does not.
    assert rows["c2"] == [["inventory_items", "label_key_mismatch", "", "2"]]


@requires_pg
def test_the_backfill_no_op_update_leaves_a_refused_row_refused():
    noop = "UPDATE inventory_items SET originator_nation = originator_nation WHERE id = %s;"
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("k1", "ATL", None, H1_ONLY["label_key"], _h_body(["H2"])),
        noop % _lit("k1"),
        _row("row", "inventory_items", "id", "k1"),
        _refusals("count"),
    ]))
    assert rows["row"] == [["k1", "refused:label_key_mismatch", NULL_MARK]]
    assert rows["count"] == [["inventory_items", "label_key_mismatch", "", "1"]]


@requires_pg
def test_upsert_of_a_refused_body_with_a_nation_change_over_a_refused_row_stays_refused():
    wrong = _h_body(["H2"])
    upsert = (
        "INSERT INTO inventory_items (id, name, originator_nation, releasable_to, label_key, label) "
        "VALUES ('f1', 'n2', 'BDR', NULL, %s, %s) ON CONFLICT (id) DO UPDATE SET "
        "originator_nation = EXCLUDED.originator_nation, label = EXCLUDED.label, label_key = EXCLUDED.label_key;"
        % (_lit(H1_ONLY["label_key"]), _jb(wrong)))
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("f1", "ATL", None, H1_ONLY["label_key"], wrong),
        _refusals("c1"),
        upsert,
        _row("row", "inventory_items", "id", "f1"),
        _refusals("c2"),
    ]))
    assert rows["c1"] == [["inventory_items", "label_key_mismatch", "", "1"]]
    assert rows["row"] == [["f1", "refused:label_key_mismatch", NULL_MARK]]
    assert rows["c2"] == [["inventory_items", "label_key_mismatch", "", "2"]]


@requires_pg
def test_a_no_label_update_that_changes_nation_on_a_refused_row_stays_refused():
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("f2", "ATL", None, H1_ONLY["label_key"], _h_body(["H2"])),
        "UPDATE inventory_items SET originator_nation = 'BDR' WHERE id = 'f2';",
        _row("row", "inventory_items", "id", "f2"),
        _refusals("count"),
    ]))
    assert rows["row"] == [["f2", "refused:label_key_mismatch", NULL_MARK]]
    assert rows["count"] == [["inventory_items", "label_key_mismatch", "", "1"]]


@requires_pg
def test_setting_label_key_to_null_on_a_refused_row_runs_the_column_path():
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("f3", "ATL", None, H1_ONLY["label_key"], _h_body(["H2"])),
        "UPDATE inventory_items SET label_key = NULL WHERE id = 'f3';",
        _row("row", "inventory_items", "id", "f3"),
        _tag("expect", "\"public\".\"lk1_key\"(%s, 'ATL', NULL::text[])" % _lit(POLICY_1)),
    ]))
    assert rows["row"][0][1] == rows["expect"][0][0] and rows["row"][0][1].startswith("lk1:")


@requires_pg
def test_an_insert_supplying_a_refused_sentinel_with_no_label_keeps_it_uncounted():
    rows = _run("\n".join([
        _policy(POLICY_1),
        "INSERT INTO inventory_items (id, name, originator_nation, releasable_to, label_key, label) "
        "VALUES ('f4', 'n', 'ATL', NULL, 'refused:body_malformed', NULL);",
        _row("row", "inventory_items", "id", "f4"),
        _tag("n", "(SELECT count(*) FROM label_refusal)"),
    ]))
    assert rows["row"] == [["f4", "refused:body_malformed", NULL_MARK]]
    assert rows["n"] == [["0"]]


# 8b. A track withheld for want of its launch row ------------------------------
# The projector's munition_track writer inserts a track whose launch row has not
# arrived with no label and label_key 'refused:launch_absent', and gives it the
# launch row's label later with one UPDATE, gated on the track's key being NULL
# or that sentinel. The helpers below send those writes in the projector's own
# shape: the copy rule (a key is taken only beside a label, or when it is
# itself refused) and the release gate.
LAUNCH_ABSENT = "refused:launch_absent"


def _copy_key(src_label: str, src_key: str) -> str:
    return "CASE WHEN %s IS NOT NULL OR %s LIKE 'refused:%%' THEN %s END" % (src_label, src_key, src_key)


def _track_withheld(mid: str) -> str:
    """The insert of a track with no launch row: no launcher, no nation."""
    return ("INSERT INTO munition_track (munition_asset_id, munition_type, ecef_x, ecef_y, ecef_z, "
            "first_seen_at, last_sample_at, last_heard_at, originator_nation, releasable_to, "
            "updated_at, label, label_key) "
            "VALUES (%s, 'm', 1, 2, 3, now(), now(), now(), NULL, NULL, now(), NULL::jsonb, %s);"
            % (_lit(mid), _copy_key("NULL::jsonb", "%s::text" % _lit(LAUNCH_ABSENT))))


def _track_sample(mid: str) -> str:
    """A later sample before the launch row: position and times only."""
    return ("UPDATE munition_track SET ecef_x = 4, ecef_y = 5, ecef_z = 6, last_sample_at = now(), "
            "last_heard_at = now(), updated_at = now() WHERE munition_asset_id = %s;" % _lit(mid))


def _track_release(mid: str, nation: str, release: list | None, src_label: str, src_key: str) -> str:
    """The launch row's join: launcher, nation columns, and its label by the copy rule."""
    gate = "(munition_track.label_key IS NULL OR munition_track.label_key = %s)" % _lit(LAUNCH_ABSENT)
    return ("UPDATE munition_track SET launcher_asset_id = 'launcher-1', event_urn = 'urn:example:fire-1', "
            "originator_nation = %s, releasable_to = %s, updated_at = now(), "
            "label = CASE WHEN %s THEN %s ELSE munition_track.label END, "
            "label_key = CASE WHEN %s THEN %s ELSE munition_track.label_key END "
            "WHERE munition_asset_id = %s AND launcher_asset_id IS NULL;"
            % (_lit(nation), _arr(release), gate, src_label, gate, _copy_key(src_label, src_key), _lit(mid)))


@requires_pg
@pytest.mark.parametrize("policy", ["none", "nation_only", "two_dim"])
def test_a_track_withheld_for_its_launch_row_keeps_the_sentinel_uncounted(policy):
    setup = {"none": "", "nation_only": _policy(POLICY_1), "two_dim": _policy(POLICY_2, TWO_DIM_P2)}[policy]
    rows = _run("\n".join([
        setup,
        _track_withheld("t1"),
        _row("inserted", "munition_track", "munition_asset_id", "t1"),
        _track_sample("t1"),
        _row("sampled", "munition_track", "munition_asset_id", "t1"),
        _tag("n", "(SELECT count(*) FROM label_refusal)"),
    ]))
    assert rows["inserted"] == [["t1", LAUNCH_ABSENT, NULL_MARK]]
    assert rows["sampled"] == [["t1", LAUNCH_ABSENT, NULL_MARK]]
    assert rows["n"] == [["0"]]


@requires_pg
def test_a_withheld_track_takes_its_launch_rows_label_when_released():
    body = "\"public\".\"label_body_of\"('ATL', ARRAY['BDR']::text[])"
    key = "\"public\".\"label_key_of\"('ATL', ARRAY['BDR']::text[])"
    rows = _run("\n".join([
        _policy(POLICY_1),
        _track_withheld("t2"),
        _track_release("t2", "ATL", ["BDR"], body, key),
        _row("row", "munition_track", "munition_asset_id", "t2"),
        _tag("expect", key + " ||| " + body),
        _tag("n", "(SELECT count(*) FROM label_refusal)"),
    ]))
    assert rows["expect"][0][0].startswith("lk1:")
    assert rows["row"] == [["t2", rows["expect"][0][0], rows["expect"][0][1]]]
    assert rows["n"] == [["0"]]


@requires_pg
def test_a_withheld_track_takes_its_launch_rows_refused_key_when_released():
    rows = _run("\n".join([
        _policy(POLICY_2, TWO_DIM_P2),
        _track_withheld("t3"),
        _track_release("t3", "ATL", None, "NULL::jsonb", "'refused:label_body_absent'::text"),
        _row("row", "munition_track", "munition_asset_id", "t3"),
        _tag("n", "(SELECT count(*) FROM label_refusal)"),
    ]))
    assert rows["row"] == [["t3", "refused:label_body_absent", NULL_MARK]]
    assert rows["n"] == [["0"]]


# 9. Unsorted holder array ----------------------------------------------------

@requires_pg
def test_unsorted_holder_array_is_accepted_and_stored_sorted():
    key = _lk2_key(POLICY_2, ["ATL"], None, ["data_rights_holder", "H1,H2"])
    unsorted = _h_body(["H2", "H1"])
    rows = _run("\n".join([
        _ins("o1", "ATL", None, key, unsorted),
        _row("row", "inventory_items", "id", "o1"),
        _refusals("count"),
    ]))
    stored_key, stored = _stored(rows["row"][0])
    assert stored_key == key
    assert stored == _h_body(["H1", "H2"])
    assert "count" not in rows


# The new columns and checks --------------------------------------------------


@requires_pg
def test_dims_and_declaration_checks_refuse_what_they_name():
    base = ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, declared_by, declared_at, source, "
            "edge_id, owning_tier, dims, declared_under) VALUES ('d1', 'u', 'ATL', 'example', now(), 'declare', "
            "'e1', 'edge', %s, %s);")
    ok = _run("\n".join([
        base % (_jb({"data_rights_holder": ["H1"]}), _lit(POLICY_2)),
        base.replace("'d1'", "'d2'") % ("NULL", "NULL"),
        _tag("dims", "(SELECT dims::text FROM asset_declaration WHERE asset_id = 'd1')"
                     " ||| (SELECT declared_under FROM asset_declaration WHERE asset_id = 'd1')"),
        _tag("null_dims", "(SELECT dims FROM asset_declaration WHERE asset_id = 'd2')"),
    ]))
    assert ok["dims"] == [['{"data_rights_holder": ["H1"]}', POLICY_2]]
    assert ok["null_dims"] == [[NULL_MARK]]
    bad = (
        base % (_jb({"nation": ["ATL"]}), "NULL"),
        base % (_jb(["H1"]), "NULL"),
        "INSERT INTO label_policy (policy_id, declared_by, declared_at, declaration) VALUES (%s, 'example', now(), %s);"
        % (_lit(POLICY_1), _jb(_decl("nation_only"))),
    )
    for sql in bad:
        script = "\n".join(["\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, _chain(True), sql, "ROLLBACK;", ""])
        proc = _run_psql(script)
        assert proc.returncode != 0, sql
        assert "check constraint" in proc.stderr, proc.stderr


def test_refusal_writes_the_sentinel_and_no_cast_reaches_malformed_input():
    text = _text()
    assert "NEW.label_key := 'refused:' || v_reason;" in text
    assert "OLD.label_key LIKE 'refused:%'" in text
    assert "NEW.label IS NULL AND NEW.label_key LIKE 'refused:%'" in text
    assert "substr(claimed_key, 3, 1) <> v::text" in text
    assert "substr(claimed_key, 3, 1)::int" not in text
    assert "refused:label_body_absent" in text and "DEVIATION FROM DRAFT SECTION 3.5" in text


def test_refused_rows_fail_closed_in_the_update_and_insert_branches():
    text = _text()
    start = text.index('CREATE OR REPLACE FUNCTION "public"."label_key_stamp"')
    code = text[start:]
    assert code.index("OLD.label_key LIKE 'refused:%'") < code.index("NEW.originator_nation IS NOT DISTINCT")
    assert "NEW.label IS NULL AND NEW.label_key LIKE 'refused:%'" in code.split("ELSIF", 1)[0]
    assert "policy-change backfill must therefore SET label_key = NULL on the" in text


def test_a_nation_move_under_an_lk2_body_takes_the_body_path_not_the_columns():
    text = _text()
    code = text[text.index('CREATE OR REPLACE FUNCTION "public"."label_key_stamp"'):]
    assert "use_body := coalesce(OLD.label_key LIKE 'lk2:%', false);" in code
    assert "use_body := false;" not in code
