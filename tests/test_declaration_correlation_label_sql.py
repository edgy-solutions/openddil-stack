"""
asset_declaration and asset_correlation carry the asset's full label:
schema/migrations/20261213000000_declaration_correlation_label.sql, whose design
is DESIGN-declarations-and-correlations-label. It needs 20261203000000
(label_policy_held).

The postgres tests skip without OPENDDIL_TEST_PG_DSN and psql, exactly as
tests/test_label_body_verify_sql.py skips (CI fails the job on any skip). Each
runs the whole chain inside BEGIN ... ROLLBACK through that file's helpers.

Fixtures use invented values only: nations ATL, BDR; holders H1, H2; asset 1010.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import select
import subprocess
import tempfile
import time
from pathlib import Path

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_decl", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

MIGRATION = lbv.MIGRATIONS / "20261213000000_declaration_correlation_label.sql"
HELD = lbv.MIGRATIONS / "20261203000000_label_policy_held.sql"
A = lbv.POLICY_2                                  # two dimensions
B = "urn:oid:1.3.6.1.4.1.32473.3"                 # nation only
DECL_A = lbv.TWO_DIM_P2
DECL_B = lbv._decl("nation_only", B)
NULL = lbv.NULL_MARK
GOLDEN_1010 = lbv._lk2_key(A, ["ATL"], [], ["data_rights_holder", "H1"])


def _code() -> str:
    return "\n".join(x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))


# --- offline ---------------------------------------------------------------

def test_sorts_after_the_held_migration_and_is_in_atlas_sum():
    assert MIGRATION.name > HELD.name
    sums = (lbv.MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    assert any(x.startswith(MIGRATION.name + " h1:") for x in sums)


def test_own_transaction_with_local_timeouts_and_ends_with_the_restamp():
    statements = [x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if x.strip() and not x.startswith("--")]
    assert statements[0] == "BEGIN;"
    assert re.fullmatch(r"SET LOCAL lock_timeout = '\d+m?s';", statements[1])
    assert re.fullmatch(r"SET LOCAL statement_timeout = '\d+m?s';", statements[2])
    assert statements[-2] == 'UPDATE "public"."asset_declaration" SET "updated_at" = "updated_at";'
    assert statements[-1] == "COMMIT;"


def test_only_the_two_stamp_triggers_are_replaced_and_nothing_else_is_dropped():
    drops = re.findall(r'DROP (\w+) IF EXISTS "(\w+)" ON "public"\."(\w+)"', _code())
    assert ("TRIGGER", "trg_label_key_stamp", "asset_declaration") in drops
    assert ("TRIGGER", "trg_label_key_stamp", "asset_correlation") in drops
    assert all(d[0] == "TRIGGER" for d in drops)
    assert len(re.findall(r"\bDROP\b", _code())) == len(drops)
    assert "DROP FUNCTION" not in _code().upper() and "DROP TABLE" not in _code().upper()
    assert 'CREATE OR REPLACE FUNCTION "public"."label_key_stamp"' not in _code()


def test_the_no_policy_branch_is_the_label_key_stamp_body_unchanged():
    held = HELD.read_text(encoding="utf-8")
    body = re.search(r'"label_key_stamp"\(\)\nRETURNS trigger\nLANGUAGE plpgsql\nAS \$fn\$\nDECLARE\n.*?BEGIN\n(.*?)\nEND\n\$fn\$;',
                     held, re.S).group(1)
    assert MIGRATION.read_text(encoding="utf-8").count(body) == 2


def test_schema_hcl_names_the_new_column_on_both_tables():
    for t in ("asset_declaration", "asset_correlation"):
        assert re.search(r'column "label_declared_under" \{\n\s+type = text\n\s+null = true', lbv._hcl_table(t)), t
        assert 'ADD COLUMN IF NOT EXISTS "label_declared_under" text NULL' in _code()


def test_the_follow_trigger_is_two_triggers_not_an_update_of_list():
    code = _code()
    assert "AFTER INSERT ON" in code and "AFTER UPDATE ON" in code
    assert "UPDATE OF" not in code.upper()


# --- postgres ----------------------------------------------------------------

def _active(policy_id: str, decl: dict) -> str:
    """The singleton label_policy row, the declaration held, and it active."""
    return "\n".join([lbv._policy(policy_id, decl),
                      "UPDATE label_policy_held SET active = false WHERE active;",
                      "UPDATE label_policy_held SET active = true WHERE policy_id = %s;" % lbv._lit(policy_id)])


def _decl_row(asset: str, nation="ATL", release=(), dims=None) -> str:
    return ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, declared_by, "
            "declared_at, source, edge_id, owning_tier, dims) VALUES (%s, 'u', %s, %s, 'example', now(), 'declare', "
            "'e1', 'edge', %s);"
            % (lbv._lit(asset), lbv._lit(nation), lbv._arr(list(release)),
               "NULL" if dims is None else lbv._jb(dims)))


def _corr_row(serial: str, asset: str, nation="ATL", release=()) -> str:
    return ("INSERT INTO asset_correlation (serial, asset_id, edge_id, originator_nation, releasable_to, "
            "declared_by, declared_at, source) VALUES (%s, %s, 'e1', %s, %s, 'example', now(), 'declare');"
            % (lbv._lit(serial), lbv._lit(asset), lbv._lit(nation), lbv._arr(list(release))))


def _show(tag: str, table: str, pk: str, id_: str, under: bool = True) -> str:
    cols = "coalesce(label_key, '%s'), coalesce(label::text, '%s')" % (NULL, NULL)
    if under:
        cols += ", coalesce(label_declared_under, '%s')" % NULL
    return "SELECT %s, %s, %s FROM %s WHERE %s = %s;" % (lbv._lit(tag), lbv._lit(id_), cols, table, pk, lbv._lit(id_))


def _body(holders, policy=A) -> dict:
    return lbv._h_body(holders, release=[], policy=policy)


@requires_pg
def test_no_policy_active_is_exactly_what_the_old_trigger_gave():
    body = "\n".join([
        lbv._policy(lbv.POLICY_1),
        _decl_row("d1", "ATL", ["BDR"]), _decl_row("d2", "ATL", []), _decl_row("d3", "BDR", ["ATL"], {"data_rights_holder": ["H1"]}),
        _corr_row("s1", "d1", "ATL", ["BDR"]), _corr_row("s2", "nodecl", "BDR", []),
        "UPDATE asset_declaration SET originator_nation = 'BDR' WHERE asset_id = 'd2';",
        "UPDATE asset_declaration SET updated_at = updated_at;",
        "UPDATE asset_correlation SET releasable_to = ARRAY['CRD'] WHERE serial = 's1';",
    ] + [_show("d", "asset_declaration", "asset_id", i, under=False) for i in ("d1", "d2", "d3")]
      + [_show("c", "asset_correlation", "serial", i, under=False) for i in ("s1", "s2")])
    before = lbv._run(body, upto=HELD)
    after = lbv._run(body)
    assert before == after
    assert all(r[1] != NULL for r in after["d"] + after["c"])
    plus = lbv._run(body + "\n" + "\n".join(
        _show("u", t, pk, i) for t, pk, i in (("asset_declaration", "asset_id", "d1"), ("asset_correlation", "serial", "s1"))))
    assert [r[3] for r in plus["u"]] == [NULL, NULL]


@requires_pg
def test_policy_active_a_declaration_gets_the_golden_key_and_the_policy_id():
    rows = lbv._run("\n".join([
        _active(A, DECL_A),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _show("d", "asset_declaration", "asset_id", "1010"),
        "SELECT 'direct', label_compile(declaration, jsonb_build_object('nation', jsonb_build_object("
        "'author', 'ATL', 'release', '[]'::jsonb), 'data_rights_holder', '[\"H1\"]'::jsonb), NULL)::jsonb ->> 'label_key' "
        "FROM label_policy_held WHERE active;",
        "SELECT 'registry', count(*) FROM label_registry WHERE label_key = %s;" % lbv._lit(GOLDEN_1010),
    ]))
    key, label, under = rows["d"][0][1:]
    assert key == GOLDEN_1010 and rows["direct"] == [[GOLDEN_1010]]
    assert json.loads(label) == _body(["H1"])
    assert under == A
    assert rows["registry"] == [["1"]]


@requires_pg
def test_correlation_after_copies_the_key_and_correlation_before_is_restamped_when_the_declaration_lands():
    rows = lbv._run("\n".join([
        _active(A, DECL_A),
        _corr_row("early", "1010"),
        _show("early0", "asset_correlation", "serial", "early"),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _decl_row("1012", "ATL", [], {"data_rights_holder": ["H1"]}),
        _corr_row("late", "1012"),
        _show("early1", "asset_correlation", "serial", "early"),
        _show("late1", "asset_correlation", "serial", "late"),
        _corr_row("orphan", "9999"),
        _show("orphan", "asset_correlation", "serial", "orphan"),
        "UPDATE asset_declaration SET dims = '{\"data_rights_holder\": [\"H1\", \"H2\"]}' WHERE asset_id = '1010';",
        _show("early2", "asset_correlation", "serial", "early"),
        _show("d2", "asset_declaration", "asset_id", "1010"),
    ]))
    assert rows["early0"] == [["early", "refused:no_label_record", NULL, NULL]]
    assert rows["orphan"] == [["orphan", "refused:no_label_record", NULL, NULL]]
    for tag in ("early1", "late1"):
        k, label, under = rows[tag][0][1:]
        assert k == GOLDEN_1010 and under == A and json.loads(label) == _body(["H1"]), tag
    # the declaration moves; the correlation follows
    assert rows["d2"][0][1] != GOLDEN_1010 and rows["early2"][0][1:] == rows["d2"][0][1:]


@requires_pg
def test_dims_that_fail_the_policy_give_refused_and_no_label():
    cases = [c for c in lbv.CHAIN["cases"] if "no_key" in c["expect"] and "nation" not in c["dims"]]
    assert cases
    lines = [_active(A, DECL_A)]
    for i, c in enumerate(cases):
        lines.append(_decl_row("x%d" % i, c["originator_nation"], c["releasable_to"] or [], c["dims"]))
        lines.append(_corr_row("sx%d" % i, "x%d" % i))
        lines.append(_show("d", "asset_declaration", "asset_id", "x%d" % i))
        lines.append(_show("c", "asset_correlation", "serial", "sx%d" % i))
    rows = lbv._run("\n".join(lines))
    for i, c in enumerate(cases):
        want = ["refused:" + c["expect"]["no_key"], NULL, A]
        assert rows["d"][i][1:] == want, c["name"]
        assert rows["c"][i][1:] == ["refused:" + c["expect"]["no_key"], NULL, A], c["name"]


@requires_pg
def test_activating_another_policy_and_restamping_leaves_no_row_under_the_old_one():
    rows = lbv._run("\n".join([
        _active(A, DECL_A),
        lbv._held(DECL_B),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _decl_row("1011", "ATL", ["BDR"], {"data_rights_holder": []}),
        _corr_row("s1010", "1010"), _corr_row("s1011", "1011"),
        "UPDATE label_policy_held SET active = false WHERE active;",
        "UPDATE label_policy_held SET active = true WHERE policy_id = %s;" % lbv._lit(B),
        "UPDATE asset_declaration SET updated_at = updated_at;",
        "SELECT 'under_a', (SELECT count(*) FROM asset_declaration WHERE label_declared_under = %s) + "
        "(SELECT count(*) FROM asset_correlation WHERE label_declared_under = %s);" % (lbv._lit(A), lbv._lit(A)),
        _show("d", "asset_declaration", "asset_id", "1010"),
        _show("c", "asset_correlation", "serial", "s1010"),
    ]))
    assert rows["under_a"] == [["0"]]
    # B declares nation only, so 1010's holder dimension is undeclared there
    assert rows["d"][0][1:] == ["refused:dimension_undeclared", NULL, B]
    assert rows["c"][0][1:] == rows["d"][0][1:]


@requires_pg
def test_rows_present_before_the_migration_are_stamped_after_it():
    again = lbv._strip_txn(MIGRATION)
    rows = lbv._run("\n".join([
        _active(A, DECL_A),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _corr_row("s1010", "1010"),
        _show("d0", "asset_declaration", "asset_id", "1010", under=False),
        again,
        _show("d1", "asset_declaration", "asset_id", "1010"),
        _show("c1", "asset_correlation", "serial", "s1010"),
    ]), upto=HELD)
    assert rows["d0"][0][1].startswith("lk1:") or rows["d0"][0][1].startswith("lk2:")
    assert rows["d1"][0][1] == GOLDEN_1010 and rows["d1"][0][3] == A
    assert rows["c1"][0][1:] == rows["d1"][0][1:]


@requires_pg
def test_running_the_migration_twice_changes_nothing():
    again = lbv._strip_txn(MIGRATION)
    rows = lbv._run("\n".join([
        _active(A, DECL_A),
        _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}),
        _corr_row("s1010", "1010"),
        _show("a", "asset_declaration", "asset_id", "1010"),
        again,
        _show("b", "asset_declaration", "asset_id", "1010"),
        "SELECT 'triggers', string_agg(tgname, ',' ORDER BY tgname) FROM pg_trigger WHERE NOT tgisinternal AND tgname LIKE 'trg_label_%';",
    ]))
    assert rows["a"][0][1:] == rows["b"][0][1:]
    names = rows["triggers"][0][0].split(",")
    # 20261212000000 adds the stamp trigger on failure_episodes, the sixteenth.
    assert "trg_label_key_stamp" in names and names.count("trg_label_key_stamp") == 16
    assert [n for n in names if n != "trg_label_key_stamp"] == [
        "trg_label_stamp_correlation", "trg_label_stamp_correlation_follow_ins",
        "trg_label_stamp_correlation_follow_upd", "trg_label_stamp_declaration"]


# --- two connections ----------------------------------------------------------

class _Conn:
    """One psql session driven line by line, so that the order of two sessions is fixed."""

    def __init__(self, dsn: str):
        # Unbuffered byte pipes: the reader below keeps its own buffer, so a wait
        # on the pipe never misses a line that was already read. Errors go to a
        # file, not a pipe: nothing here reads them while the session runs, and
        # a full pipe would block psql.
        self.err = tempfile.TemporaryFile()
        self.p = subprocess.Popen(["psql", "-X", "-q", "-A", "-t", "-F", "\t", "-d", dsn],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err,
                                  bufsize=0)
        self.n = 0
        self.buf = b""

    def run(self, sql: str, timeout: float = 60.0) -> list[str]:
        self.n += 1
        mark = "sync-%d" % self.n
        self.p.stdin.write((sql + "\nSELECT '%s';\n" % mark).encode("utf-8"))
        out, deadline = [], time.monotonic() + timeout
        while True:
            while b"\n" not in self.buf:
                left = deadline - time.monotonic()
                assert left > 0 and select.select([self.p.stdout], [], [], left)[0], \
                    "psql did not answer: %r%s" % (sql, self._errors())
                chunk = os.read(self.p.stdout.fileno(), 65536)
                assert chunk, "psql exited%s" % self._errors()
                self.buf += chunk
            raw, self.buf = self.buf.split(b"\n", 1)
            line = raw.decode("utf-8")
            if line == mark:
                return out
            if line:
                out.append(line)

    def _errors(self) -> str:
        """The end of what psql wrote to stderr so far, for a failure message."""
        self.err.seek(0, os.SEEK_END)
        self.err.seek(max(0, self.err.tell() - 2000))
        text = self.err.read().decode("utf-8", "replace").strip()
        return "; psql stderr: " + text if text else ""

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=30)
        finally:
            if self.p.poll() is None:
                self.p.kill()
            self.err.close()


def _with_database(fn):
    """Build a throwaway database holding the whole chain, committed, call fn(dsn), drop it."""
    admin = os.environ["OPENDDIL_TEST_PG_DSN"]
    name = "conc_%d_%d" % (os.getpid(), int(time.time()))
    dsn = admin.rsplit("/", 1)[0] + "/" + name
    made = lbv._run_psql("CREATE DATABASE %s;" % name)
    assert made.returncode == 0, made.stderr
    try:
        db = _apply_chain(dsn)
        assert db.returncode == 0, db.stderr
        return fn(dsn)
    finally:
        lbv._run_psql("DROP DATABASE IF EXISTS %s WITH (FORCE);" % name)


def _apply_chain(dsn: str) -> subprocess.CompletedProcess:
    fd, path = tempfile.mkstemp(suffix=".sql", text=False)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(("\\set ON_ERROR_STOP 1\nBEGIN;\n%s\nCOMMIT;\n" % lbv._chain()).encode("utf-8"))
        return subprocess.run(["psql", "-X", "-q", "-A", "-t", "-d", dsn, "-f", path],
                              capture_output=True, text=True, encoding="utf-8", timeout=180)
    finally:
        os.unlink(path)


def _corr_key(c: _Conn, serial: str) -> str:
    out = c.run("SELECT coalesce(label_key, '%s') FROM asset_correlation WHERE serial = %s;" % (NULL, lbv._lit(serial)))
    assert len(out) == 1, out
    return out[0]


def _interleave(decl_commits_first: bool) -> tuple[str, str]:
    """Run one declaration insert and one correlation insert, overlapping in time,
    in two sessions. Returns (correlation key, declaration key) once both are committed."""
    def go(dsn: str) -> tuple[str, str]:
        setup, d, c, look = _Conn(dsn), _Conn(dsn), _Conn(dsn), _Conn(dsn)
        try:
            setup.run(_active(A, DECL_A))
            if decl_commits_first:
                # The declaration commits while the correlation's transaction is open.
                c.run("BEGIN;\n" + _corr_row("s1", "1010"))
                d.run(_decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}))
                c.run("COMMIT;")
            else:
                # The correlation commits while the declaration's transaction is open.
                d.run("BEGIN;\n" + _decl_row("1010", "ATL", [], {"data_rights_holder": ["H1"]}))
                c.run(_corr_row("s1", "1010"))
                d.run("COMMIT;")
            dk = look.run("SELECT label_key FROM asset_declaration WHERE asset_id = '1010';")[0]
            return _corr_key(look, "s1"), dk
        finally:
            for x in (setup, d, c, look):
                x.close()
    return _with_database(go)


@requires_pg
def test_known_gap_correlation_insert_committed_while_its_declaration_insert_is_open_stays_refused():
    # KNOWN GAP: the declaration's AFTER trigger ran at its insert, before the
    # correlation existed, and the correlation's BEFORE trigger could not see the
    # uncommitted declaration, so it stamped the refusal. No insert heals it
    # afterwards; only an update of the correlation, or a declaration update that
    # changes its label, restamps it. It should end with the declaration's key,
    # as it does when the two inserts do not overlap.
    corr, decl = _interleave(decl_commits_first=False)
    assert decl == GOLDEN_1010
    assert corr == "refused:no_label_record"


@requires_pg
def test_known_gap_declaration_committed_while_the_correlation_insert_is_open_leaves_it_refused():
    # KNOWN GAP: the correlation's BEFORE trigger read the declaration table
    # before the declaration committed, and stamped the refusal; the declaration's
    # AFTER trigger then ran and could not see the uncommitted correlation. The
    # row stays refused until the correlation is updated or the declaration's
    # label changes. It should end with the declaration's key.
    corr, decl = _interleave(decl_commits_first=True)
    assert decl == GOLDEN_1010
    assert corr == "refused:no_label_record"


@requires_pg
def test_the_session_helper_is_not_blocked_by_a_long_stderr():
    # The helper's own check: far more warning text than a pipe holds must not
    # stop the session from answering.
    c = _Conn(os.environ["OPENDDIL_TEST_PG_DSN"])
    try:
        out = c.run("DO $$ BEGIN FOR i IN 1..4000 LOOP RAISE WARNING '%', repeat('w', 200); END LOOP; END $$;\n"
                    "SELECT 'answered';", timeout=20.0)
        assert out == ["answered"]
        assert "WARNING" in c._errors()
    finally:
        c.close()
