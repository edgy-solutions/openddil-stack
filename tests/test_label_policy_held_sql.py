"""
label_policy_held and the label_key_stamp that reads it:
schema/migrations/20261203000000_label_policy_held.sql, whose design is
DRAFT-DESIGN-first-dimension-slice sections 5.2, 5.4 and 5.8.

The postgres tests skip without OPENDDIL_TEST_PG_DSN and psql, exactly as
tests/test_label_body_verify_sql.py skips (CI fails the job on any skip). Each
runs the whole chain inside BEGIN ... ROLLBACK through that file's helpers.

Fixtures use invented values only.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_held", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

MIGRATION = lbv.MIGRATIONS / "20261203000000_label_policy_held.sql"
OLD_ID = "urn:oid:1.3.6.1.4.1.32473.1"
NATION_OLD = lbv._decl("nation_only", OLD_ID)
P2 = lbv.POLICY_2
H1 = lbv.H1_ONLY


def _code() -> str:
    return "\n".join(x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))


def _fails(body: str) -> str:
    proc = lbv._run_psql("\n".join(
        ["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, lbv._chain(), body, "ROLLBACK;", ""]))
    assert proc.returncode != 0, body
    return proc.stderr


# --- offline ---------------------------------------------------------------

def test_nothing_is_dropped_and_no_policy_is_activated():
    code = _code().upper()
    for word in ("DROP ", "DELETE ", "TRUNCATE", "ALTER TABLE", "CREATE TRIGGER"):
        assert word not in code, word
    assert not re.search(r"\bTRUE\b", code.split('CREATE OR REPLACE FUNCTION')[0])


def test_the_no_body_path_reads_no_declaration_and_raises_no_absence():
    code = _code()
    assert "label_body_absent" not in code
    assert '"public"."label_policy"' not in code.split("CREATE OR REPLACE FUNCTION")[1]


def test_schema_hcl_names_every_column_of_the_table():
    table = lbv._hcl_table("label_policy_held")
    create = re.search(r'CREATE TABLE IF NOT EXISTS "public"\."label_policy_held" \((.*?)\n\);', _code(), re.S).group(1)
    columns = re.findall(r'^  "(\w+)" ', create, re.M)
    assert len(columns) == 10
    assert columns == re.findall(r'column "(\w+)" \{', table)
    assert 'index "label_policy_held_one_active"' in table and 'check "label_policy_held_id_check"' in table


# --- postgres: the migration -------------------------------------------------

CATALOG = ("SELECT %s, table_name || '.' || column_name || ':' || data_type || ':' || is_nullable "
           "FROM information_schema.columns WHERE table_schema = 'public' ORDER BY 2;")
FUNCS = ("SELECT %s, p.proname || ':' || md5(p.prosrc) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
         "WHERE n.nspname = 'public' ORDER BY 2;")
TRIGGERS = ("SELECT %s, tgrelid::regclass || ':' || tgname FROM pg_trigger WHERE NOT tgisinternal ORDER BY 2;")


@requires_pg
def test_run_twice_gives_one_result_and_no_table_or_column_is_gone():
    declared = lbv._policy(P2, lbv.TWO_DIM_P2, held=False)
    snap = lambda t: [CATALOG % lbv._lit("c" + t), FUNCS % lbv._lit("f" + t), TRIGGERS % lbv._lit("t" + t)]
    held = "SELECT %s, policy_id, active, exports_4774, declaration = %s FROM label_policy_held;"
    again = lbv._strip_txn(MIGRATION)
    rows = lbv._run("\n".join(
        [declared] + snap("0") + [again] + snap("1") + [held % (lbv._lit("h1"), lbv._jb(lbv.TWO_DIM_P2)), again]
        + snap("2") + [held % (lbv._lit("h2"), lbv._jb(lbv.TWO_DIM_P2))]), upto=lbv.MIGRATION)
    assert rows["c1"] == rows["c2"] and rows["f1"] == rows["f2"] and rows["t1"] == rows["t2"] == rows["t0"]
    before, after = {r[0] for r in rows["c0"]}, {r[0] for r in rows["c1"]}
    assert before and not before - after
    assert {c.split(".")[0] for c in after - before} == {"label_policy_held"}
    # The declaration already in label_policy is copied once, not active.
    assert rows["h1"] == rows["h2"] == [[P2, "f", "f", "t"]]


@requires_pg
def test_no_declaration_means_no_row_is_copied():
    rows = lbv._run("\n".join([lbv._policy_plain(lbv.POLICY_1), lbv._strip_txn(MIGRATION),
                               lbv._tag("n", "(SELECT count(*) FROM label_policy_held)")]), upto=lbv.MIGRATION)
    assert rows["n"] == [["0"]]


@requires_pg
def test_a_second_active_row_is_refused():
    one = lbv._held(NATION_OLD, active=True)
    assert "label_policy_held_one_active" in _fails(one + "\n" + lbv._held(lbv.TWO_DIM_P2, active=True))
    assert lbv._run("\n".join([one, lbv._held(lbv.TWO_DIM_P2), lbv._held(lbv.TWO_DIM_P2),
                               lbv._tag("n", "(SELECT count(*) FROM label_policy_held)")]))["n"] == [["3"]]


@requires_pg
def test_a_declaration_that_names_another_id_or_none_is_refused():
    for declaration in (NATION_OLD, {"dimensions": []}):
        sql = ("INSERT INTO label_policy_held (policy_id, declared_at, declaration, exports_4774, declared_by, reason) "
               "VALUES (%s, now(), %s, false, 'example', 'test');" % (lbv._lit(P2), lbv._jb(declaration)))
        assert "label_policy_held_id_check" in _fails(sql)


# --- postgres: the trigger -----------------------------------------------------

def _second_active() -> str:
    return "\n".join([lbv._policy(OLD_ID, NATION_OLD), lbv._held(lbv.TWO_DIM_P2, active=True)])


@requires_pg
def test_a_no_body_row_is_lk1_under_the_label_policy_id_with_a_second_policy_active():
    ids = [i for i, _, _ in lbv.NO_BODY_ROWS]
    ins = [lbv._ins(i, n, r) for i, n, r in lbv.NO_BODY_ROWS]
    sel = [lbv._row("row", "inventory_items", "id", i) for i in ids]
    alone = lbv._run("\n".join([lbv._policy(OLD_ID, NATION_OLD)] + ins + sel))["row"]
    rows = lbv._run("\n".join([_second_active()] + ins + sel + [lbv._refusals("refused")]))
    assert rows["row"] == alone
    assert "refused" not in rows
    keyed = [lbv._stored(r) for r in rows["row"] if r[0] != "no_nat"]
    assert len(keyed) == 4 and all(k.startswith("lk1:") and b["policy"] == OLD_ID for k, b in keyed)


@requires_pg
def test_moving_nation_under_an_lk1_body_rekeys_under_the_label_policy_id():
    rows = lbv._run("\n".join([
        _second_active(), lbv._ins("m", "ATL", None),
        "UPDATE inventory_items SET originator_nation = 'BDR' WHERE id = 'm';",
        lbv._row("row", "inventory_items", "id", "m"),
        lbv._tag("expect", '"public"."lk1_key"(%s, \'BDR\', NULL::text[])' % lbv._lit(OLD_ID)),
        lbv._refusals("refused")]))
    assert rows["row"][0][1] == rows["expect"][0][0] and "refused" not in rows


@requires_pg
def test_dimension_undeclared_reads_the_newest_row_of_the_bodys_own_policy():
    put = lambda i: lbv._ins(i, "ATL", None, H1["label_key"], H1["body"])
    rows = lbv._run("\n".join([
        # The active policy and label_policy are the nation-only one; the body's own is not active.
        lbv._policy(OLD_ID), lbv._held(NATION_OLD, active=True),
        put("unheld"), lbv._row("row", "inventory_items", "id", "unheld"),
        lbv._held(lbv.TWO_DIM_P2),
        put("declared"), lbv._row("row", "inventory_items", "id", "declared"),
        lbv._held(lbv.NATION_ONLY_P2),
        put("newest"), lbv._row("row", "inventory_items", "id", "newest"),
        lbv._refusals("refused")]))
    assert [r[1] for r in rows["row"]] == [H1["label_key"], H1["label_key"], "refused:dimension_undeclared"]
    assert rows["refused"] == [["inventory_items", "dimension_undeclared", "data_rights_holder", "1"]]


@requires_pg
def test_label_policy_declaration_is_read_by_nothing():
    # A declaration there that lacks the dimension, and nothing held: not refused.
    rows = lbv._run("\n".join([
        lbv._policy(P2, lbv.NATION_ONLY_P2, held=False),
        lbv._ins("d", "ATL", None, H1["label_key"], H1["body"]),
        lbv._row("row", "inventory_items", "id", "d")]))
    assert rows["row"][0][1] == H1["label_key"]


@requires_pg
def test_a_stamp_refusal_stays_refused_through_every_write_and_is_not_registered():
    # The projector counts it (it maps the key); the trigger must not count it too.
    sentinel = "refused:dimension_missing"
    ins = lbv._ins("s", "ATL", ["BDR"], sentinel)
    upsert = ins.rstrip(";") + (" ON CONFLICT (id) DO UPDATE SET label = EXCLUDED.label, "
                                "label_key = EXCLUDED.label_key, originator_nation = EXCLUDED.originator_nation;")
    row = lbv._row("row", "inventory_items", "id", "s")
    rows = lbv._run("\n".join([
        _second_active(), ins, row, upsert, row,
        "UPDATE inventory_items SET originator_nation = 'BDR' WHERE id = 's';", row,
        "UPDATE inventory_items SET originator_nation = originator_nation WHERE id = 's';", row,
        lbv._tag("n", "(SELECT count(*) FROM label_refusal) ||| "
                      "(SELECT count(*) FROM label_registry WHERE label_key LIKE 'refused:%')")]))
    assert rows["row"] == [["s", sentinel, lbv.NULL_MARK]] * 4
    assert rows["n"] == [["0", "0"]]


@requires_pg
def test_a_stamp_refusal_over_a_keyed_row_replaces_its_key():
    sentinel = "refused:dimension_missing"
    rows = lbv._run("\n".join([
        _second_active(), lbv._ins("k", "ATL", None), lbv._row("row", "inventory_items", "id", "k"),
        lbv._ins("k", "ATL", None, sentinel).rstrip(";")
        + " ON CONFLICT (id) DO UPDATE SET label = EXCLUDED.label, label_key = EXCLUDED.label_key;",
        lbv._row("row", "inventory_items", "id", "k")]))
    assert rows["row"][0][1].startswith("lk1:")
    assert rows["row"][1] == ["k", sentinel, lbv.NULL_MARK]


# --- postgres: the migration over a store that holds data ------------------------

def _before_held(rows: list[tuple[str, str | None, list | None]]) -> list[str]:
    """The chain up to 20261202000000 (which refuses a no-body row under a
    two-dimension declaration), that declaration in label_policy, then rows."""
    return [lbv._policy(P2, lbv.TWO_DIM_P2, held=False)] + [lbv._ins(i, n, r) for i, n, r in rows]


@requires_pg
def test_migration_over_a_two_dimension_declaration_with_rows_present():
    rows_in = [("r_bdr", "ATL", ["BDR"]), ("r_abs", "ATL", None)]
    keyed = lbv._ins("kept", "ATL", None, H1["label_key"], H1["body"])
    sel = lambda t: [lbv._row(t, "inventory_items", "id", i) for i in ("r_bdr", "r_abs", "kept")]
    count = "SELECT 'n', (SELECT count(*) FROM inventory_items), (SELECT count(*) FROM label_policy_held);"
    rows = lbv._run("\n".join(
        _before_held(rows_in) + [keyed] + sel("pre") + [lbv._refusals("ref0"), lbv._strip_txn(MIGRATION)]
        + sel("post") + [lbv._refusals("ref1"), count,
                         "SELECT 'held', policy_id, active, declaration = %s FROM label_policy_held;"
                         % lbv._jb(lbv.TWO_DIM_P2),
                         lbv._ins("late", "ATL", ["BDR"]), lbv._row("late", "inventory_items", "id", "late")]),
        upto=lbv.MIGRATION)
    # Before: the old function refused both no-body rows under this declaration.
    assert [r[1] for r in rows["pre"][:2]] == ["refused:label_body_absent"] * 2
    # The migration changes no existing row and the refusal count is as it was.
    assert rows["post"] == rows["pre"] and rows["ref1"] == rows["ref0"]
    assert rows["n"] == [["3", "1"]]
    assert rows["held"] == [[P2, "f", "t"]]
    # A row written after it is keyed from its nation columns, not refused.
    assert rows["late"][0][1].startswith("lk1:")


@requires_pg
def test_a_row_refused_as_label_body_absent_stays_refused_until_cleared():
    sentinel = "refused:label_body_absent"
    row = lbv._row("row", "inventory_items", "id", "x")
    rows = lbv._run("\n".join(
        _before_held([("x", "ATL", ["BDR"])]) + [row, lbv._strip_txn(MIGRATION), row,
        # Writes that leave the key alone, or that move the nation, do not clear it.
        "UPDATE inventory_items SET name = 'm' WHERE id = 'x';", row,
        "UPDATE inventory_items SET originator_nation = 'BDR' WHERE id = 'x';", row,
        "UPDATE inventory_items SET originator_nation = originator_nation WHERE id = 'x';", row,
        # Clearing is what the clear script does: label_key to NULL.
        "UPDATE inventory_items SET label_key = NULL WHERE id = 'x';", row]), upto=lbv.MIGRATION)
    assert [r[1] for r in rows["row"][:5]] == [sentinel] * 5
    assert rows["row"][5][1].startswith("lk1:")
