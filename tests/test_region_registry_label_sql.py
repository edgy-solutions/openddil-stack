"""
The region rollups and asset_registry carry a label in the store:
schema/migrations/20261214000000_region_registry_label.sql, whose design is
DESIGN-region-aggregates-label. It needs 20261213000000 (declaration labels).

The postgres tests skip without OPENDDIL_TEST_PG_DSN and psql, exactly as
tests/test_label_body_verify_sql.py skips (CI fails the job on any skip). Each
runs the whole chain inside BEGIN ... ROLLBACK through that file's helpers.

Fixtures use invented values only: nations ATL, BDR, CYR; holders H1, H2;
asset 1010; region R1.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_region", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

MIGRATION = lbv.MIGRATIONS / "20261214000000_region_registry_label.sql"
PREVIOUS = lbv.MIGRATIONS / "20261213000000_declaration_correlation_label.sql"
A = lbv.POLICY_2
NULL = lbv.NULL_MARK
TABLES = ("region_fleet_summary", "region_top_factors", "region_wear_trends")

# The declaration of the contracts vectors, with the policy id the store
# requires (the vectors file names "example:policy-1", which is not a urn:oid,
# so the library refuses to key it; only policy_id is replaced).
DECL = {
    "policy_id": A,
    "dimensions": [
        {"has_author": True, "name": "nation", "owner": "nation-steward", "type": "permissive",
         "vocabulary": ["ATL", "BDR", "CYR"]},
        {"has_author": False, "name": "data_rights_holder", "owner": "rights-steward", "type": "restrictive",
         "vocabulary": ["H1", "H2"]},
    ],
}

# Expected class keys, computed once with the contracts library (checkout
# ~/git/openddil/wt/contracts-holder-site at ee5bd3b): rollup.class_key of
# {"nation": {"rollup": true, "release": REL}, "data_rights_holder": HOLDERS}
# over lib/python/openddil_labels/vectors/class_label.json's declaration with
# policy_id urn:oid:1.3.6.1.4.1.32473.2, run with python -I and PYTHONPATH set
# to that lib/python only.
KEY_ATL_NO_HOLDER = "lk2:c67d41fd96c226e9b4b62f684dcbc4fccad6df7790320f9b8cfb0ad3f0e6a061"      # REL [ATL], []
KEY_ATL_H1 = "lk2:81f28c08bfaffd84cc20c569273b3426389c8d9eb19bbf4694f6ddb4cdb94743"             # REL [ATL], [H1]
KEY_ATL_BDR_NO_HOLDER = "lk2:ffad56eec5cbce0bd9387bfbb3e43a57fe997a97ea4e190baca90ff531b4ba34"  # REL [ATL, BDR], []
KEY_ATL_BDR_H1 = "lk2:f7f11aa3fe50b8b0a5b1e6b0d100f7c6e351d1083d2396b1b5a6f543f9a5bd56"         # REL [ATL, BDR], [H1]


def _body(release, holders) -> dict:
    return {"policy": A, "v": 2,
            "dims": {"data_rights_holder": holders, "nation": {"release": release, "rollup": True}}}


def _code() -> str:
    return "\n".join(x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))


# --- offline ---------------------------------------------------------------

def test_sorts_after_the_declarations_migration_and_is_in_atlas_sum():
    assert MIGRATION.name > PREVIOUS.name
    assert not [f for f in lbv.MIGRATIONS.glob("*.sql") if PREVIOUS.name < f.name < MIGRATION.name]
    sums = (lbv.MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    assert any(x.startswith(MIGRATION.name + " h1:") for x in sums)


def test_own_transaction_with_local_timeouts_and_ends_with_the_registry_restamp():
    statements = [x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if x.strip() and not x.startswith("--")]
    assert statements[0] == "BEGIN;"
    assert re.fullmatch(r"SET LOCAL lock_timeout = '\d+m?s';", statements[1])
    assert re.fullmatch(r"SET LOCAL statement_timeout = '\d+m?s';", statements[2])
    assert statements[-2] == 'UPDATE "public"."asset_registry" SET "asset_id" = "asset_id";'
    assert statements[-1] == "COMMIT;"


def test_no_delete_and_no_primary_key_change_and_the_region_rows_are_not_touched():
    code = _code().upper()
    assert "DELETE" not in code and "PRIMARY KEY" not in code and "DROP CONSTRAINT" not in code
    assert "DROP TABLE" not in code and "DROP FUNCTION" not in code and "DROP COLUMN" not in code
    for t in TABLES:
        assert 'UPDATE "PUBLIC"."%s"' % t.upper() not in code


def test_the_rollup_trigger_is_on_all_three_region_tables_and_the_registry_has_its_own():
    code = _code()
    for t in TABLES:
        assert re.search(r'CREATE TRIGGER "trg_label_stamp_rollup"\n\s+BEFORE INSERT OR UPDATE ON "public"\."%s"' % t, code), t
    assert 'ADD COLUMN IF NOT EXISTS "label_key" text NULL' in code
    assert re.search(r'CREATE TRIGGER "trg_label_stamp_registry"\n\s+BEFORE INSERT OR UPDATE ON "public"\."asset_registry"', code)
    assert code.count('ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL') == 4


def test_schema_hcl_names_the_new_columns_on_the_three_region_tables():
    for t in TABLES:
        tbl = lbv._hcl_table(t)
        for c, typ in (("label_key", "text"), ("label", "jsonb"), ("label_declared_under", "text")):
            assert re.search(r'column "%s" \{\n\s+type = %s\n\s+null = true' % (c, typ), tbl), (t, c)


def test_the_class_keys_are_lk2_arithmetic():
    assert lbv._lk2_key(A, None, ["ATL"], ["data_rights_holder", ""]) == KEY_ATL_NO_HOLDER
    assert lbv._lk2_key(A, None, ["ATL"], ["data_rights_holder", "H1"]) == KEY_ATL_H1
    assert lbv._lk2_key(A, None, ["ATL", "BDR"], ["data_rights_holder", ""]) == KEY_ATL_BDR_NO_HOLDER
    assert lbv._lk2_key(A, None, ["ATL", "BDR"], ["data_rights_holder", "H1"]) == KEY_ATL_BDR_H1


# --- postgres ----------------------------------------------------------------

def _active(policy_id: str, decl: dict) -> str:
    return "\n".join([lbv._policy(policy_id, decl),
                      "UPDATE label_policy_held SET active = false WHERE active;",
                      "UPDATE label_policy_held SET active = true WHERE policy_id = %s;" % lbv._lit(policy_id)])


def _region(table: str, region: str, cls: str, release=None, orig=None, key=None, body=None) -> str:
    return ('INSERT INTO %s (region_id, releasability_class, originator_nation, releasable_to, label_key, label) '
            'VALUES (%s, %s, %s, %s, %s, %s);'
            % (table, lbv._lit(region), lbv._lit(cls), "NULL" if orig is None else lbv._lit(orig),
               "NULL" if release is None else lbv._arr(list(release)),
               "NULL" if key is None else lbv._lit(key), "NULL" if body is None else lbv._jb(body)))


def _shown(tag: str, table: str, region: str) -> str:
    return ("SELECT %s, releasability_class, coalesce(label_key, '%s'), coalesce(label::text, '%s'), "
            "coalesce(label_declared_under, '%s') FROM %s WHERE region_id = %s ORDER BY releasability_class;"
            % (lbv._lit(tag), NULL, NULL, NULL, table, lbv._lit(region)))


def _decl_row(asset: str, nation="ATL", release=(), dims=None) -> str:
    return ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, declared_by, "
            "declared_at, source, edge_id, owning_tier, dims) VALUES (%s, 'u', %s, %s, 'example', now(), 'declare', "
            "'e1', 'edge', %s);"
            % (lbv._lit(asset), lbv._lit(nation), lbv._arr(list(release)),
               "NULL" if dims is None else lbv._jb(dims)))


def _reg_row(asset: str) -> str:
    return ("INSERT INTO asset_registry (asset_id, edge_id, region_id, assignment_source) "
            "VALUES (%s, 'e1', 'R1', 'static');" % lbv._lit(asset))


def _reg(tag: str, asset: str) -> str:
    return ("SELECT %s, coalesce(label_key, '%s'), coalesce(label::text, '%s'), coalesce(label_declared_under, '%s') "
            "FROM asset_registry WHERE asset_id = %s;" % (lbv._lit(tag), NULL, NULL, NULL, lbv._lit(asset)))


def _refused(tag: str = "ref") -> str:
    return ("SELECT %s, table_name, reason, dimension, n FROM label_refusal WHERE table_name LIKE 'region_%%' "
            "ORDER BY 2, 3, 4;" % lbv._lit(tag))


@requires_pg
def test_nation_mode_rows_are_written_as_before_and_the_upsert_still_works():
    lines = [_active(A, DECL)]
    for t in TABLES:
        lines += [
            _region(t, "R1", "ATL", ["ATL"], orig="ATL"),
            "INSERT INTO %s (region_id, releasability_class, originator_nation, releasable_to) "
            "VALUES ('R1', 'ATL', 'ATL', ARRAY['ATL']) ON CONFLICT (region_id, releasability_class) "
            "DO UPDATE SET releasable_to = ARRAY['ATL', 'BDR'];" % t,
            _shown("n_" + t, t, "R1"),
            "SELECT 'cnt_%s', count(*), max(releasable_to::text) FROM %s;" % (t, t),
        ]
    rows = lbv._run("\n".join(lines + [_refused()]))
    for t in TABLES:
        assert rows["n_" + t] == [["ATL", NULL, NULL, NULL]]
        assert rows["cnt_" + t] == [["1", "{ATL,BDR}"]]
    assert "ref" not in rows


@requires_pg
def test_golden_class_rows_are_accepted_with_their_key_and_policy_in_all_three_tables():
    cases = [(KEY_ATL_NO_HOLDER, ["ATL"], []), (KEY_ATL_H1, ["ATL"], ["H1"]),
             (KEY_ATL_BDR_NO_HOLDER, ["ATL", "BDR"], []), (KEY_ATL_BDR_H1, ["ATL", "BDR"], ["H1"])]
    lines = [_active(A, DECL)]
    for t in TABLES:
        for key, rel, holders in cases:
            lines.append(_region(t, "R_" + key[-6:], key, rel, key=key, body=_body(rel, holders)))
            lines.append(_shown("g_" + t, t, "R_" + key[-6:]))
    lines.append("SELECT 'reg', count(*) FROM label_registry WHERE label_key = %s;" % lbv._lit(KEY_ATL_H1))
    rows = lbv._run("\n".join(lines + [_refused()]))
    for t in TABLES:
        got = rows["g_" + t]
        assert len(got) == 4
        for (key, rel, holders), r in zip(cases, got):
            assert r[0] == key and r[1] == key and r[3] == A
            assert json.loads(r[2]) == _body(rel, holders)
    assert rows["reg"] == [["1"]]
    assert "ref" not in rows


@requires_pg
def test_two_classes_of_one_region_are_both_kept_each_under_its_own_key():
    lines = [_active(A, DECL)]
    for t in TABLES:
        lines += [_region(t, "ATL", KEY_ATL_NO_HOLDER, ["ATL"], key=KEY_ATL_NO_HOLDER, body=_body(["ATL"], [])),
                  _region(t, "ATL", KEY_ATL_H1, ["ATL"], key=KEY_ATL_H1, body=_body(["ATL"], ["H1"])),
                  _shown("two_" + t, t, "ATL")]
    rows = lbv._run("\n".join(lines))
    want = sorted([KEY_ATL_NO_HOLDER, KEY_ATL_H1])
    for t in TABLES:
        assert [r[0] for r in rows["two_" + t]] == want
        assert [r[1] for r in rows["two_" + t]] == want


def _refusal_case(**kw):
    """One class row, written in each of the three tables, then rewritten."""
    cls = kw.pop("cls", None)
    key = kw["key"]
    lines = [_active(A, DECL)]
    for t in TABLES:
        c = key if cls is None else cls
        lines += [_region(t, "R1", c, **kw), _shown("r_" + t, t, "R1")]
    lines += [
        # writing the same refused row again is not counted again
        "UPDATE region_fleet_summary SET asset_count = 5;",
        "UPDATE region_fleet_summary SET label_key = label_key WHERE region_id = 'R1';",
        _shown("again", "region_fleet_summary", "R1"),
        _refused()]
    return lbv._run("\n".join(lines))


def _check_refused(rows, reason, dim=""):
    for t in TABLES:
        r = rows["r_" + t]
        assert len(r) == 1 and r[0][1] == "refused:" + reason and r[0][2] == NULL and r[0][3] == NULL, (t, r)
    assert rows["again"][0][1] == "refused:" + reason
    got = {(r[0], r[1], r[2]): r[3] for r in rows["ref"]}
    assert got == {(t, reason, dim): "1" for t in TABLES}, got


@requires_pg
def test_refused_wrong_key_for_the_body():
    rows = _refusal_case(release=["ATL"], key=KEY_ATL_H1, body=_body(["ATL"], []))
    reasons = {r[1] for r in rows["ref"]}
    assert len(reasons) == 1 and reasons.isdisjoint(
        {"label_not_rollup", "rollup_with_originator", "label_columns_mismatch", "dimension_undeclared", "class_key_mismatch"})
    _check_refused(rows, reasons.pop())


@requires_pg
def test_refused_author_form_body():
    body = {"policy": A, "v": 2, "dims": {"data_rights_holder": [], "nation": {"author": ["ATL"], "release": []}}}
    key = lbv._lk2_key(A, ["ATL"], [], ["data_rights_holder", ""])
    _check_refused(_refusal_case(release=[], key=key, body=body), "label_not_rollup")


@requires_pg
def test_refused_originator_nation_set():
    _check_refused(_refusal_case(release=["ATL"], orig="ATL", key=KEY_ATL_NO_HOLDER, body=_body(["ATL"], [])),
                   "rollup_with_originator")


@requires_pg
def test_refused_releasable_to_does_not_match_the_release():
    _check_refused(_refusal_case(release=["BDR"], key=KEY_ATL_NO_HOLDER, body=_body(["ATL"], [])),
                   "label_columns_mismatch")


@requires_pg
def test_refused_a_dimension_the_held_policy_does_not_declare():
    body = _body(["ATL"], [])
    body["dims"]["zzz"] = ["X"]
    key = lbv._lk2_key(A, None, ["ATL"], ["data_rights_holder", "", "zzz", "X"])
    _check_refused(_refusal_case(release=["ATL"], key=key, body=body), "dimension_undeclared", "zzz")


@requires_pg
def test_refused_class_not_equal_to_the_key():
    _check_refused(_refusal_case(release=["ATL"], key=KEY_ATL_NO_HOLDER, body=_body(["ATL"], []), cls="ATL"),
                   "class_key_mismatch")


@requires_pg
def test_registry_copies_the_declaration_label_and_follows_it():
    rows = lbv._run("\n".join([
        _active(A, DECL),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _reg_row("1010"),
        _reg("copied", "1010"),
        _reg_row("early"),
        _reg("early0", "early"),
        _decl_row("early", "ATL", [], {"data_rights_holder": ["H1"]}),
        _reg("early1", "early"),
        "UPDATE asset_declaration SET dims = '{\"data_rights_holder\": [\"H1\", \"H2\"]}' WHERE asset_id = '1010';",
        _reg("moved", "1010"),
        "SELECT 'decl', label_key, label::text, label_declared_under FROM asset_declaration WHERE asset_id = '1010';",
        "SELECT 'ref', count(*) FROM label_refusal WHERE table_name = 'asset_registry';",
        # a service-style update leaves the label as the declaration has it
        "UPDATE asset_registry SET divergent = true, last_observed_at = now() WHERE asset_id = '1010';",
        _reg("svc", "1010"),
    ]))
    key, label, under = rows["copied"][0]
    assert key.startswith("lk2:") and under == A
    assert json.loads(label)["dims"]["data_rights_holder"] == ["H1"]
    assert rows["early0"][0] == ["refused:no_label_record", NULL, NULL]
    assert rows["early1"] == rows["copied"]
    assert rows["moved"][0][0] != key and rows["moved"][0] == rows["decl"][0]
    assert rows["svc"][0] == rows["decl"][0]
    assert rows["ref"] == [["0"]]


@requires_pg
def test_registry_with_no_policy_active_stays_unlabelled():
    rows = lbv._run("\n".join([
        lbv._policy(lbv.POLICY_1),
        _decl_row("1010", "ATL", [], None),
        _reg_row("1010"),
        _reg("none", "1010"),
        "UPDATE asset_registry SET divergent = true WHERE asset_id = '1010';",
        "UPDATE asset_declaration SET releasable_to = ARRAY['BDR'] WHERE asset_id = '1010';",
        _reg("none2", "1010"),
    ]))
    assert rows["none"][0] == [NULL, NULL, NULL] and rows["none2"][0] == [NULL, NULL, NULL]


@requires_pg
def test_the_migration_stamps_registry_rows_stored_before_it_and_a_second_run_changes_nothing():
    again = lbv._strip_txn(MIGRATION)
    rows = lbv._run("\n".join([
        _active(A, DECL),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _reg_row("1010"), _reg_row("nodecl"),
        again,
        _reg("a", "1010"), _reg("nd", "nodecl"),
        "SELECT 'regd', label_key FROM asset_declaration;",
        again,
        _reg("b", "1010"),
        "SELECT 'triggers', string_agg(tgname, ',' ORDER BY tgname) FROM pg_trigger "
        "WHERE NOT tgisinternal AND tgname IN ('trg_label_stamp_rollup', 'trg_label_stamp_registry');",
    ]), upto=PREVIOUS)
    assert rows["a"][0][0] == rows["regd"][0][0] and rows["a"][0][2] == A
    assert rows["nd"][0] == ["refused:no_label_record", NULL, NULL]
    assert rows["b"] == rows["a"]
    assert rows["triggers"] == [["trg_label_stamp_registry,trg_label_stamp_rollup,trg_label_stamp_rollup,trg_label_stamp_rollup"]]


@requires_pg
def test_a_refused_declaration_is_copied_to_the_registry_as_it_is_and_follows_its_repair():
    rows = lbv._run("\n".join([
        _active(A, DECL),
        # No dims at all: the declaration is refused (dimension_missing) and has no label.
        _decl_row("bad", "ATL", [], None),
        "SELECT 'decl', label_key, coalesce(label::text, '%s'), coalesce(label_declared_under, '%s') "
        "FROM asset_declaration WHERE asset_id = 'bad';" % (NULL, NULL),
        _reg_row("bad"),
        _reg("copied", "bad"),
        # The registry row first, then a refused declaration landing.
        _reg_row("late"),
        _decl_row("late", "ATL", [], None),
        _reg("late", "late"),
        # The declaration is repaired: the registry row follows.
        "UPDATE asset_declaration SET dims = '{\"data_rights_holder\": [\"H1\"]}' WHERE asset_id = 'bad';",
        _reg("fixed", "bad"),
        "SELECT 'fixed_decl', label_key FROM asset_declaration WHERE asset_id = 'bad';",
        "SELECT 'ref', table_name, reason, n FROM label_refusal WHERE table_name = 'asset_registry';",
    ]))
    d = rows["decl"][0]
    assert d[0] == "refused:dimension_missing" and d[1] == NULL
    assert rows["copied"][0] == [d[0], NULL, d[2]]
    assert rows["late"][0] == rows["copied"][0]
    assert rows["fixed"][0][0] == rows["fixed_decl"][0][0] and rows["fixed"][0][0].startswith("lk2:")
    assert "ref" not in rows


@requires_pg
def test_a_rollup_row_valid_then_refused_then_valid_again_is_counted_once_per_refusal():
    good = _body(["ATL"], ["H1"])
    wrong_key = ("UPDATE region_fleet_summary SET label_key = %s, label = %s WHERE region_id = 'R1';"
                 % (lbv._lit(KEY_ATL_NO_HOLDER), lbv._jb(good)))
    right_key = ("UPDATE region_fleet_summary SET label_key = %s, label = %s WHERE region_id = 'R1';"
                 % (lbv._lit(KEY_ATL_H1), lbv._jb(good)))
    count = "SELECT 'n', coalesce(sum(n), 0) FROM label_refusal WHERE table_name = 'region_fleet_summary';"
    rows = lbv._run("\n".join([
        _active(A, DECL),
        _region("region_fleet_summary", "R1", KEY_ATL_H1, ["ATL"], key=KEY_ATL_H1, body=good),
        _shown("v1", "region_fleet_summary", "R1"), count.replace("'n'", "'n1'"),
        wrong_key,
        _shown("refused", "region_fleet_summary", "R1"), count.replace("'n'", "'n2'"),
        # a write that leaves the refused row as it is is not counted again
        "UPDATE region_fleet_summary SET asset_count = 9 WHERE region_id = 'R1';",
        count.replace("'n'", "'n3'"),
        right_key,
        _shown("v2", "region_fleet_summary", "R1"), count.replace("'n'", "'n4'"),
        wrong_key, count.replace("'n'", "'n5'"),
        _shown("refused2", "region_fleet_summary", "R1"),
    ]))
    for tag in ("v1", "v2"):
        r = rows[tag][0]
        assert r[0] == KEY_ATL_H1 and r[1] == KEY_ATL_H1 and json.loads(r[2]) == good and r[3] == A, tag
    for tag in ("refused", "refused2"):
        assert rows[tag][0][1:] == ["refused:label_key_mismatch", NULL, NULL], tag
    assert [rows[k] for k in ("n1", "n2", "n3", "n4", "n5")] == [[["0"]], [["1"]], [["1"]], [["1"]], [["2"]]]


@requires_pg
def test_a_policy_switched_from_active_to_none_leaves_stored_stamps_until_each_row_is_written():
    # Pinned as it is: nothing restamps on deactivation (the activate script
    # restamps in its own transaction); a registry write then gives NULLs, a
    # region row rewritten with its label keeps it (the rollup stamp reads the
    # held declaration, not which policy is active).
    off = "UPDATE label_policy_held SET active = false WHERE active;"
    rows = lbv._run("\n".join([
        _active(A, DECL),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _reg_row("1010"),
        _region("region_fleet_summary", "R1", KEY_ATL_H1, ["ATL"], key=KEY_ATL_H1, body=_body(["ATL"], ["H1"])),
        _reg("before", "1010"), _shown("rbefore", "region_fleet_summary", "R1"),
        off,
        "SELECT 'active', count(*) FROM label_policy_held WHERE active;",
        _reg("after", "1010"), _shown("rafter", "region_fleet_summary", "R1"),
        "SELECT 'decl', label_key, label_declared_under FROM asset_declaration WHERE asset_id = '1010';",
        "UPDATE asset_registry SET divergent = true WHERE asset_id = '1010';",
        _reg("written", "1010"),
        "UPDATE region_fleet_summary SET asset_count = 3 WHERE region_id = 'R1';",
        _shown("rwritten", "region_fleet_summary", "R1"),
    ]))
    assert rows["active"] == [["0"]]
    assert rows["before"][0][0].startswith("lk2:") and rows["before"][0][2] == A
    assert rows["after"] == rows["before"] and rows["rafter"] == rows["rbefore"]
    assert rows["decl"][0][0] == rows["before"][0][0]
    assert rows["written"][0] == [NULL, NULL, NULL]
    assert rows["rwritten"] == rows["rbefore"]
