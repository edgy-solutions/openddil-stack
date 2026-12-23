"""
site_declaration: schema/migrations/20261205000000_site_declaration.sql, whose
designs are DESIGN-2026-11-06-site-declaration section 1.2 and
DRAFT-SPEC-label-dims-site-and-census B1.

The postgres tests skip without OPENDDIL_TEST_PG_DSN and psql, exactly as
tests/test_label_body_verify_sql.py skips (CI fails the job on any skip).
Fixtures use invented values only.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_site", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

SITE = "site_declaration"
MIGRATION = (lbv.MIGRATIONS / "20261205000000_site_declaration.sql").read_text(encoding="utf-8")
HOLDER = {"data_rights_holder": ["H1"]}


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace('"', ""))


# --- offline -----------------------------------------------------------------

def test_the_migration_and_the_hcl_declare_the_same_columns_and_checks():
    create = re.search(r'CREATE TABLE IF NOT EXISTS "public"\."site_declaration" \((.*?)\n\);', MIGRATION, re.S).group(1)
    hcl = lbv._hcl_table(SITE)
    assert re.findall(r'^  "(\w+)" ', create, re.M) == re.findall(r'column "(\w+)" \{', hcl)
    ours = re.findall(r'CONSTRAINT (\w+)\s+CHECK \((.*?)\)(?:,|$) ?(?=CONSTRAINT|$)', _flat(create).strip())
    assert len(ours) == 10
    theirs = re.findall(r'check "(\w+)" \{\s+expr = "([^"]+)"', hcl)
    assert dict(ours) == dict(theirs)


def test_the_dims_check_is_the_asset_declarations_own():
    check = re.compile(r'expr = "(dims IS NULL OR \(json[^"]+)"')
    assert len(check.findall(lbv._hcl_table(SITE))) == 1
    assert check.findall(lbv._hcl_table(SITE)) == check.findall(lbv._hcl_table("asset_declaration"))


def test_only_the_new_table_is_touched_and_it_is_published_once():
    code = "\n".join(x for x in MIGRATION.split("\n") if not x.lstrip().startswith("--"))
    assert "DROP" not in code and "ALTER" not in code
    electrify = (lbv.REPO_ROOT / "electric" / "electrify.sql").read_text(encoding="utf-8")
    assert electrify.count("ADD TABLE public.site_declaration;") == 1


# --- postgres ----------------------------------------------------------------

def _row(**over) -> str:
    row = {"declaration_id": lbv._lit("sd:edge:1"), "kind": lbv._lit("site"), "scope_kind": lbv._lit("edge"),
           "scope_id": lbv._lit("edge-01"), "records": "ARRAY['entity']::text[]",
           "originator_nation": lbv._lit("ATL"), "releasable_to": "ARRAY[]::text[]",
           "declared_by": lbv._lit("person-1"), "declared_at": "'2026-12-01T01:00:00Z'",
           "declared_role": lbv._lit("supervisor"), "reason": lbv._lit("range owner"),
           "status": lbv._lit("active"), "edge_id": lbv._lit("edge-01"), "owning_tier": lbv._lit("edge")}
    row.update(over)
    return "INSERT INTO site_declaration (%s) VALUES (%s);" % (", ".join(row), ", ".join(row.values()))


EXEMPTION = dict(kind="'exemption'", asset_id="'A1'", scope_kind="NULL", scope_id="NULL", records="NULL",
                 originator_nation="NULL", releasable_to="NULL")
UNDER = dict(declared_under=lbv._lit(lbv.POLICY_2))


@requires_pg
def test_a_site_a_rule_an_exemption_and_declared_empty_dims_are_stored():
    rows = lbv._run("\n".join([
        _row(), _row(declaration_id="'sd:edge:2'", dims=lbv._jb(HOLDER), **UNDER),
        _row(declaration_id="'sd:edge:3'", dims=lbv._jb({"data_rights_holder": []}), **UNDER),
        _row(declaration_id="'sd:edge:4'", kind="'rule'", match=lbv._jb({"marking": "^X"})),
        _row(declaration_id="'sd:edge:5'", **EXEMPTION),
        "SELECT 'r', declaration_id, coalesce(dims::text, '-') FROM site_declaration ORDER BY 2;"]))
    assert rows["r"] == [["sd:edge:1", "-"], ["sd:edge:2", '{"data_rights_holder": ["H1"]}'],
                         ["sd:edge:3", '{"data_rights_holder": []}'], ["sd:edge:4", "-"], ["sd:edge:5", "-"]]


@requires_pg
@pytest.mark.parametrize("name, over", [
    ("dims_check", dict(dims=lbv._jb({"nation": []}), **UNDER)),
    ("dims_check", dict(dims=lbv._jb(["H1"]), **UNDER)),
    ("declared_under_check", dict(dims=lbv._jb(HOLDER))),
    ("exemption_dims_check", dict(EXEMPTION, dims=lbv._jb(HOLDER), **UNDER)),
    ("exemption_dims_check", dict(EXEMPTION, **UNDER)),
    ("exemption_check", dict(EXEMPTION, originator_nation="'ATL'")),
    ("rule_check", dict(kind="'rule'")),
    ("labelled_check", dict(records="NULL")),
    ("labelled_check", dict(records="ARRAY[]::text[]")),
    ("labelled_check", dict(releasable_to="NULL")),
    ("records_check", dict(records="ARRAY['other']::text[]")),
    ("status_check", dict(status="'deleted'")),
    ("kind_check", dict(kind="'tier'")),
])
def test_each_check_refuses_its_case(name, over):
    proc = lbv._run_psql("\n".join(["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, lbv._chain(),
                                    _row(**over), "ROLLBACK;", ""]))
    assert proc.returncode != 0
    assert '"site_declaration_%s"' % name in proc.stderr


@requires_pg
def test_the_stored_dims_check_equals_the_one_on_asset_declaration_and_a_second_run_changes_nothing():
    defs = ("SELECT %s, pg_get_constraintdef(oid) FROM pg_constraint WHERE conname IN "
            "('site_declaration_dims_check', 'asset_declaration_dims_check');")
    n = "SELECT %s, count(*) FROM pg_constraint WHERE conrelid = 'site_declaration'::regclass;"
    again = MIGRATION.replace("BEGIN;", "").replace("COMMIT;", "")
    rows = lbv._run("\n".join([defs % "'d'", n % "'n1'", again, n % "'n2'"]))
    assert len(rows["d"]) == 2 and rows["d"][0] == rows["d"][1]
    assert rows["n1"] == rows["n2"]


# --- postgres: a table already there in another shape; the publication ----------

ELECTRIFY = (lbv.REPO_ROOT / "electric" / "electrify.sql").read_text(encoding="utf-8")
PUBLISHED = ("SELECT %s, tablename FROM pg_publication_tables WHERE pubname = 'electric_publication' "
             "AND schemaname = 'public' AND tablename IN ('site_declaration', 'asset_declaration', 'asset_correlation') "
             "ORDER BY 2;")


def _before_site() -> Path:
    return lbv.MIGRATIONS / sorted(f for f in lbv.MIGRATIONS.glob("*.sql") if f.name < "20261205000000")[-1].name


@requires_pg
def test_a_site_declaration_table_lacking_the_columns_fails_the_file_and_changes_nothing():
    old = "CREATE TABLE site_declaration (declaration_id text PRIMARY KEY, kind text, note text);"
    proc = lbv._run_psql("\n".join(["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, lbv._chain(upto=_before_site()),
                                    old, MIGRATION.replace("BEGIN;", "").replace("COMMIT;", ""),
                                    "ROLLBACK;", ""]))
    assert proc.returncode != 0 and 'column "status" does not exist' in proc.stderr


@requires_pg
def test_known_gap_a_site_declaration_table_with_the_columns_but_no_checks_is_kept_unchecked():
    # KNOWN GAP: the migration should fail, or check what it finds, when site_declaration already exists.
    # CREATE TABLE IF NOT EXISTS skips it silently: when the table has the columns, the file succeeds
    # and none of the ten checks exist, so a row the checks would refuse is stored.
    create = re.search(r'CREATE TABLE IF NOT EXISTS "public"\."site_declaration" \((.*?)\n\);', MIGRATION, re.S).group(1)
    columns = [x.rstrip(",") for x in create.split("\n") if re.match(r'  "\w+" ', x)]
    old = 'CREATE TABLE "public"."site_declaration" (\n%s\n);' % ",\n".join(columns)
    count = ("SELECT %s, (SELECT count(*) FROM pg_constraint WHERE conrelid = 'site_declaration'::regclass "
             "AND contype IN ('c', 'p')) ;")
    again = MIGRATION.replace("BEGIN;", "").replace("COMMIT;", "")
    rows = lbv._run("\n".join([old, again, count % "'k'", _row(status="'deleted'"),
                               "SELECT 'bad', status FROM site_declaration;"]), upto=_before_site())
    assert rows["k"] == [["0"]] and rows["bad"] == [["deleted"]]


@requires_pg
def test_the_publication_holds_site_declaration_after_electrify_and_only_once():
    # electrify.sql, not the migration, puts the table in the publication; run it over the whole chain.
    rows = lbv._run("\n".join([ELECTRIFY, PUBLISHED % "'p1'", ELECTRIFY, PUBLISHED % "'p2'"]))
    assert rows["p1"] == rows["p2"]
    assert [r[0] for r in rows["p1"]] == ["asset_correlation", "asset_declaration", "site_declaration"]


@requires_pg
def test_the_migration_alone_does_not_publish_the_table():
    # The file says nothing of the publication, so before electrify.sql the table is in none.
    sql = "SELECT 'n', count(*) FROM pg_publication_tables WHERE tablename = 'site_declaration';"
    assert lbv._run(sql)["n"] == [["0"]]
