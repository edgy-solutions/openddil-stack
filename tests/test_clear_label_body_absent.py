"""
scripts/clear_label_body_absent.py: its SQL text, batching, refusals and exit
codes, offline with the kubectl runner faked; then its own SQL strings run
against postgres when OPENDDIL_TEST_PG_DSN is set (skipped otherwise, exactly as
tests/test_label_body_verify_sql.py skips; CI fails the job on any skip).

Fixtures use invented values only: nations ATL, BDR; holder H1.
"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
REPO_ROOT = TESTS.parent
SCRIPT = REPO_ROOT / "scripts" / "clear_label_body_absent.py"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cl = _load("clear_label_body_absent_offline", SCRIPT)
lbv = _load("label_body_verify_helpers", TESTS / "test_label_body_verify_sql.py")
requires_pg = lbv.requires_pg

DML = re.compile(r"\b(UPDATE|INSERT|DELETE|ALTER|DROP)\b")


def _cp(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# --- SQL text ---------------------------------------------------------------

def test_count_sql_is_exact_equality_and_read_only():
    sql = cl.count_sql("inventory_items")
    assert sql == ('SELECT count(*) FROM "inventory_items" '
                   "WHERE label_key = 'refused:label_body_absent'")
    assert not DML.search(sql)
    assert "LIKE" not in sql.upper()


def test_update_sql_names_only_the_sentinel():
    for table, pk in cl.TABLES:
        for after in (None, ["v"] * len(pk)):
            sql = cl.clear_batch_sql(table, pk, after, 5000)
            assert sql.count("UPDATE") == 1
            assert "SET label_key = NULL" in sql
            assert "LIKE" not in sql.upper() and "refused:%" not in sql
            assert set(re.findall(r"'(refused:[^']*)'", sql)) == {"refused:label_body_absent"}
            assert sql.count("label_key = 'refused:label_body_absent'") == 2
            assert "IS NULL" not in sql


def test_update_sql_is_a_keyset_in_primary_key_order():
    sql = cl.clear_batch_sql("parts_availability", ("site", "part_ref"), ["s-1", "p-9"], 10)
    assert """AND ("site", "part_ref") > ('s-1', 'p-9')""" in sql
    assert 'ORDER BY "site", "part_ref" LIMIT 10' in sql
    assert 'x."site" = b."site" AND x."part_ref" = b."part_ref"' in sql
    assert "LIMIT 5000" in cl.clear_batch_sql("inventory_items", ("id",), None)
    with pytest.raises(ValueError):
        cl.clear_batch_sql("parts_availability", ("site", "part_ref"), ["one"], 5)


def test_the_script_reuses_the_backfills_tables_and_helpers():
    assert len(cl.TABLES) == 17
    assert cl.TABLES is cl.bf.TABLES and cl.Refusal is cl.bf.Refusal and cl.Kube is cl.bf.Kube


class FakeDb:
    """Answers clear batches for sorted single keys as postgres would."""

    def __init__(self, keys, size):
        self.keys, self.size, self.sql = sorted(keys), size, []

    def __call__(self, sql):
        self.sql.append(sql)
        m = re.search(r"AND \(\"id\"\) > \('([^']*)'\)", sql)
        rest = [k for k in self.keys if m is None or k > m.group(1)]
        window = rest[: self.size]
        last = json.dumps([window[-1]]) if window else ""
        return f"{len(window)}\t{len(window)}\t{last}\n"


def test_batching_walks_the_keys_in_windows():
    db = FakeDb([f"k{i:03d}" for i in range(11)], 5)
    log = []
    assert cl.plan_clear(db, "inventory_items", ("id",), 5, log=log.append) == (3, 11)
    assert "> ('k004')" in db.sql[1] and "> ('k009')" in db.sql[2]
    assert len(log) == 3


def test_batching_an_empty_table_runs_one_statement_and_no_batch():
    db = FakeDb([], 5)
    assert cl.plan_clear(db, "inventory_items", ("id",), 5) == (0, 0)
    assert len(db.sql) == 1


# --- cluster paths, runner faked -------------------------------------------

def _kube(responses, calls):
    def run(argv, **kw):
        calls.append(argv)
        return responses(argv)
    return cl.Kube("ctx-a", "ns-a", "pod-0", "openddil", run=run)


def _store(counts=None, policy=(1, 0), after=None, have_cols=None, written=None, keys=None):
    """counts: rows refused per table before the write; after: per table once
    the clear has run (default none); written: rows each clear batch reports;
    keys: per table the refused primary keys the dry run's listing reads
    (default: counts[t] single keys k000, k001, ...)."""
    state = {"cleared": False}
    have = [t for t, _ in cl.TABLES] if have_cols is None else have_cols

    def responses(argv):
        sql = argv[-1]
        if "information_schema.columns" in sql:
            return _cp("\n".join(have) + "\n")
        if sql == cl.POLICY_SQL:
            held = policy[2] if len(policy) > 2 else False
            return _cp(f"{policy[0]}\t{policy[1]}\t{'t' if held else 'f'}\n")
        if sql.startswith('SELECT count(*) FROM "'):
            t = re.search(r'FROM "(\w+)"', sql).group(1)
            src = (after or {}) if state["cleared"] else (counts or {})
            return _cp(f"{src.get(t, 0)}\n")
        if sql.startswith("SELECT json_build_array("):
            t = re.search(r'FROM "(\w+)" WHERE', sql).group(1)
            rows = (keys or {}).get(t)
            if rows is None:
                rows = [[f"k{i:03d}"] for i in range((counts or {}).get(t, 0))]
            m = re.search(r"AND \(.*?\) > \((.*)\) ORDER BY", sql)
            if m:
                rows = [r for r in rows if r > re.findall(r"'([^']*)'", m.group(1))]
            n = int(re.search(r"LIMIT (\d+)$", sql).group(1))
            return _cp("".join(json.dumps(r) + "\n" for r in sorted(rows)[:n]))
        if sql.startswith("WITH b AS"):
            state["cleared"] = True
            t = re.search(r'FROM "(\w+)" WHERE', sql).group(1)
            n = (written if written is not None else (counts or {})).get(t, 0)
            if "> (" in sql:
                return _cp("0\t0\t\n")
            return _cp(f'{n}\t{n}\t["k"]\n' if n else "0\t0\t\n")
        raise AssertionError(sql)
    return responses


def _updates(calls):
    return [a for a in calls if any(DML.search(x) for x in a[-1:])]


def test_dry_run_writes_nothing_and_prints_counts_and_total():
    calls = []
    kube = _kube(_store(counts={"inventory_items": 12, "asset_fielding": 3}), calls)
    out, err = io.StringIO(), io.StringIO()
    assert cl.step_dry_run(kube, out, err) == 0
    lines = out.getvalue().splitlines()
    assert "inventory_items\t12" in lines
    assert "asset_fielding\t3" in lines and lines[-1] == "total\t15"
    assert len([l for l in lines if not l.startswith("row\t")]) == 18
    assert not _updates(calls)
    assert err.getvalue() == ""


def _dry(store, size=cl.BATCH_SIZE):
    calls, out, err = [], io.StringIO(), io.StringIO()
    rc = cl.step_dry_run(_kube(store, calls), out, err, size)
    return rc, out.getvalue().splitlines(), err.getvalue(), calls


def test_dry_run_lists_each_refused_row_before_its_table_count():
    rc, lines, err, calls = _dry(_store(counts={"inventory_items": 3}))
    assert rc == 0 and err == ""
    i = lines.index("inventory_items\t3")
    assert lines[i - 3:i] == [f'row\tinventory_items\t["k{n:03d}"]' for n in range(3)]
    assert lines[-1] == "total\t3"
    assert sum(l.startswith("row\t") for l in lines) == 3
    assert not _updates(calls)


def test_dry_run_prints_every_key_column_of_a_composite_key():
    t, pk = next((t, pk) for t, pk in cl.TABLES if len(pk) > 1)
    keys = {t: [["b", "2"], ["a", "9"], ["a", "1"]]}
    rc, lines, err, _ = _dry(_store(counts={t: 3}, keys=keys))
    assert [l for l in lines if l.startswith("row\t")] == [
        f'row\t{t}\t["a", "1"]', f'row\t{t}\t["a", "9"]', f'row\t{t}\t["b", "2"]']
    assert err == ""


def test_dry_run_prints_no_row_line_for_a_table_with_none_and_asks_once():
    rc, lines, err, calls = _dry(_store(counts={}))
    assert not [l for l in lines if l.startswith("row\t")]
    listing = [c for c in calls if c[-1].startswith("SELECT json_build_array(")]
    assert len(listing) == len(cl.TABLES)


def test_dry_run_prints_all_rows_across_windows():
    rc, lines, err, calls = _dry(_store(counts={"inventory_items": 11}), size=5)
    assert [l for l in lines if l.startswith("row\t")] == [
        f'row\tinventory_items\t["k{n:03d}"]' for n in range(11)]
    assert err == ""
    sqls = [c[-1] for c in calls if '"inventory_items"' in c[-1] and "json_build_array" in c[-1]]
    assert len(sqls) == 3 and "> ('k004')" in sqls[1] and "> ('k009')" in sqls[2]


def test_dry_run_counts_and_total_keep_their_form_with_total_last():
    rc, lines, err, _ = _dry(_store(counts={"inventory_items": 2, "asset_fielding": 1}), size=1)
    plain = [l for l in lines if not l.startswith("row\t")]
    assert len(plain) == 18 and plain[-1] == "total\t3" == lines[-1]
    assert "inventory_items\t2" in plain and "asset_fielding\t1" in plain


def test_dry_run_listing_sql_is_read_only_and_names_only_key_columns():
    for t, pk in cl.TABLES:
        for after in (None, ["x"] * len(pk)):
            sql = cl.list_batch_sql(t, pk, after, 7)
            assert not DML.search(sql) and "FOR UPDATE" not in sql.upper()
            assert sql.startswith("SELECT json_build_array(") and "LIMIT 7" in sql
            named = set(re.findall(r'"(\w+)"', sql)) - {t}
            assert named == set(pk)
    _, _, _, calls = _dry(_store(counts={"inventory_items": 2}))
    assert not _updates(calls)


def test_dry_run_mismatch_goes_to_stderr_and_exit_stays_0():
    rc, lines, err, _ = _dry(_store(counts={"inventory_items": 3},
                                    keys={"inventory_items": [["k000"], ["k001"]]}))
    assert rc == 0
    assert err.count("\n") == 1 and "inventory_items" in err and "2" in err and "3" in err
    assert "inventory_items\t3" in lines and lines[-1] == "total\t3"


def test_main_dry_run_uses_the_batch_size_and_lists_rows(tmp_path, capsys):
    run, calls = _runner(counts={"inventory_items": 3})
    assert cl.main(["--dry-run", "--batch-size", "2", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run) == 0
    out = capsys.readouterr().out.splitlines()
    assert sum(l.startswith("row\t") for l in out) == 3 and out[-1] == "total\t3"
    assert any("LIMIT 2" in c[-1] for c in calls[1:])


def test_dry_run_under_a_two_dimension_declaration_still_prints_counts():
    calls = []
    kube = _kube(_store(counts={"asset_cm_state": 4}, policy=(1, 2)), calls)
    out, err = io.StringIO(), io.StringIO()
    assert cl.step_dry_run(kube, out, err) == 0
    assert "asset_cm_state\t4" in out.getvalue().splitlines()
    assert out.getvalue().splitlines()[-1] == "total\t4"
    assert err.getvalue().count("\n") == 1 and "a write would be refused" in err.getvalue()
    assert "dimensions" in err.getvalue()
    assert not _updates(calls)


def test_dry_run_with_no_policy_row_says_a_write_would_be_refused():
    kube = _kube(_store(policy=(0, 0)), [])
    err = io.StringIO()
    assert cl.step_dry_run(kube, io.StringIO(), err) == 0
    assert "a write would be refused" in err.getvalue() and "no row" in err.getvalue()


def test_an_expect_that_differs_from_the_count_refuses_and_updates_nothing():
    for expect in (4, 6, 0):
        calls = []
        kube = _kube(_store(counts={"asset_cm_state": 5}), calls)
        with pytest.raises(cl.Refusal) as e:
            cl.step_write(kube, expect, 5000, io.StringIO(), io.StringIO())
        assert "--expect" in e.value.reason
        assert not _updates(calls)


def test_no_policy_row_refuses_a_write_before_any_update():
    calls = []
    kube = _kube(_store(counts={"asset_cm_state": 5}, policy=(0, 0)), calls)
    with pytest.raises(cl.Refusal) as e:
        cl.step_write(kube, 5, 5000, io.StringIO(), io.StringIO())
    assert "no row" in e.value.reason
    assert not _updates(calls)


def test_a_two_dimension_declaration_refuses_a_write_before_any_update():
    for dims in (2, 3):
        calls = []
        kube = _kube(_store(counts={"asset_cm_state": 5}, policy=(1, dims)), calls)
        with pytest.raises(cl.Refusal) as e:
            cl.step_write(kube, 5, 5000, io.StringIO(), io.StringIO())
        assert "dimensions" in e.value.reason
        assert not _updates(calls)


def test_held_table_present_and_two_dimensions_the_write_proceeds():
    calls = []
    kube = _kube(_store(counts={"asset_cm_state": 5}, policy=(1, 2, True)), calls)
    assert cl.step_write(kube, 5, 5000, io.StringIO(), io.StringIO()) == 0
    assert len(_updates(calls)) == 17


def test_held_table_absent_and_two_dimensions_the_write_is_refused():
    calls = []
    kube = _kube(_store(counts={"asset_cm_state": 5}, policy=(1, 2, False)), calls)
    with pytest.raises(cl.Refusal):
        cl.step_write(kube, 5, 5000, io.StringIO(), io.StringIO())
    assert not _updates(calls)


def test_held_table_present_and_no_policy_row_the_write_is_refused():
    calls = []
    kube = _kube(_store(counts={"asset_cm_state": 5}, policy=(0, 0, True)), calls)
    with pytest.raises(cl.Refusal) as e:
        cl.step_write(kube, 5, 5000, io.StringIO(), io.StringIO())
    assert "no row" in e.value.reason
    assert not _updates(calls)


def test_dry_run_line_follows_the_same_test():
    for policy, said in (((1, 2, True), False), ((1, 2, False), True), ((0, 0, True), True)):
        err = io.StringIO()
        cl.step_dry_run(_kube(_store(policy=policy), []), io.StringIO(), err)
        assert ("a write would be refused" in err.getvalue()) is said, policy


def test_nation_only_and_null_declarations_do_not_refuse():
    for policy in ((1, 0), (1, 1)):
        calls = []
        counts = {"asset_cm_state": 5}
        kube = _kube(_store(counts=counts, policy=policy), calls)
        out = io.StringIO()
        assert cl.step_write(kube, 5, 5000, out, io.StringIO()) == 0
        assert len(_updates(calls)) == 17
        assert out.getvalue().splitlines()[-1] == "total\trows=5\tafter=0"


def test_write_reports_per_table_rows_written_and_the_count_after():
    kube = _kube(_store(counts={"inventory_items": 2, "asset_fielding": 3}), [])
    out = io.StringIO()
    assert cl.step_write(kube, 5, 5000, out, io.StringIO()) == 0
    lines = out.getvalue().splitlines()
    assert "inventory_items\tbatches=1\trows=2" in lines
    assert "asset_fielding\tbatches=1\trows=3" in lines
    assert "asset_fielding\tafter=0" in lines


def test_write_exits_3_when_rows_remain_or_written_differs():
    kube = _kube(_store(counts={"asset_cm_state": 5}, after={"asset_cm_state": 2}), [])
    err = io.StringIO()
    assert cl.step_write(kube, 5, 5000, io.StringIO(), err) == 3
    assert "2 remain" in err.getvalue()
    kube = _kube(_store(counts={"asset_cm_state": 5}, written={"asset_cm_state": 4}), [])
    assert cl.step_write(kube, 5, 5000, io.StringIO(), io.StringIO()) == 3


def test_write_mode_names_state_when_a_batch_fails():
    def responses(argv):
        if argv[-1].startswith("WITH b AS") and '"asset_cm_state"' in argv[-1]:
            return _cp("", 1, "deadlock detected")
        return _store()(argv)
    kube = _kube(responses, [])
    with pytest.raises(cl.Refusal) as e:
        cl.step_write(kube, 0, 5000, io.StringIO(), io.StringIO())
    assert e.value.state["done_tables"] == ["inventory_items"]
    assert e.value.state["failed_table"] == "asset_cm_state"
    assert "asset_fielding" in e.value.state["not_attempted"]
    assert "inventory_items" not in e.value.state["not_attempted"]


def test_the_migration_not_applied_refuses():
    kube = _kube(_store(have_cols=["inventory_items"]), [])
    with pytest.raises(cl.Refusal) as e:
        cl.step_dry_run(kube, io.StringIO(), io.StringIO())
    assert "not applied" in e.value.reason


def test_a_table_the_clear_does_not_touch_never_refuses_it():
    # columns_sql may name tables beyond the 17 (the backfill also stamps
    # failure_episodes directly). The clear reads and writes only the 17, so a
    # store that reports the 17 and nothing else is ready for it.
    assert "failure_episodes" not in [t for t, _ in cl.TABLES]
    calls = []
    kube = _kube(_store(counts={"inventory_items": 1}), calls)
    assert cl.step_dry_run(kube, io.StringIO(), io.StringIO()) == 0
    assert cl.step_write(_kube(_store(counts={"inventory_items": 1}), []), 1,
                         out=io.StringIO(), err=io.StringIO()) == 0


def test_one_of_the_17_missing_refuses_and_names_it():
    have = [t for t, _ in cl.TABLES if t != "asset_fielding"] + ["failure_episodes"]
    kube = _kube(_store(have_cols=have), [])
    with pytest.raises(cl.Refusal) as e:
        cl.step_write(kube, 0, out=io.StringIO(), err=io.StringIO())
    assert e.value.reason.startswith("label_key is missing on: asset_fielding (")


# --- arguments, guard and exit codes ----------------------------------------

def _helm(tmp_path):
    g = tmp_path / "scripts" / "lib"
    g.mkdir(parents=True, exist_ok=True)
    (g / "require-cluster.sh").write_text("echo 'cluster: ctx-a (asserted)'\n", encoding="utf-8")
    return tmp_path


def _runner(guard_rc=0, counts=None, policy=(1, 0)):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if argv[0] == "bash":
            return _cp("cluster: ctx-a (asserted)\n", guard_rc, "")
        return _store(counts=counts or {"inventory_items": 2}, policy=policy)(argv)
    return run, calls


ARGS = ["-n", "ns-a", "--pod", "pod-0"]


@pytest.mark.parametrize("flags", [
    [],
    ["--write"],
    ["--dry-run", "--expect", "3"],
    ["--dry-run", "--write", "--expect", "3"],
    ["--write", "--expect", "-1"],
    ["--write", "--expect", "x"],
])
def test_argument_errors_exit_2_and_run_nothing(tmp_path, flags):
    run, calls = _runner()
    with pytest.raises(SystemExit) as e:
        cl.main(flags + ["--helm-dir", str(_helm(tmp_path))] + ARGS, run=run)
    assert e.value.code == 2
    assert calls == []


def test_main_dry_run_exit_0_guard_first(tmp_path, capsys):
    run, calls = _runner()
    assert cl.main(["--dry-run", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run) == 0
    assert "total\t2" in capsys.readouterr().out
    assert calls[0][0] == "bash"
    assert all(a[:5] == ["kubectl", "--context", "ctx-a", "-n", "ns-a"] for a in calls[1:])
    assert not _updates(calls)


def test_main_write_with_a_wrong_expect_is_exit_3_and_no_update(tmp_path):
    run, calls = _runner()
    rc = cl.main(["--write", "--expect", "9", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run)
    assert rc == 3
    assert not _updates(calls)


@pytest.mark.parametrize("mode", [["--dry-run"], ["--write", "--expect", "2"]])
def test_main_guard_exit_78_is_a_halt(tmp_path, mode):
    run, calls = _runner(guard_rc=78)
    with pytest.raises(SystemExit) as e:
        cl.main(mode + ["--helm-dir", str(_helm(tmp_path))] + ARGS, run=run)
    assert e.value.code == 78
    assert len(calls) == 1


def test_main_other_guard_failure_is_exit_3(tmp_path):
    run, _ = _runner(guard_rc=2)
    with pytest.raises(SystemExit) as e:
        cl.main(["--dry-run", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run)
    assert e.value.code == 3


def test_main_context_flag_must_match_the_asserted_context(tmp_path):
    run, calls = _runner()
    rc = cl.main(["--dry-run", "--helm-dir", str(_helm(tmp_path)), "--context", "ctx-b"] + ARGS, run=run)
    assert rc == 3 and len(calls) == 1


def test_main_write_under_a_two_dimension_declaration_is_exit_3(tmp_path):
    run, calls = _runner(policy=(1, 2))
    rc = cl.main(["--write", "--expect", "2", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run)
    assert rc == 3 and not _updates(calls)


# --- nothing runs this on its own ------------------------------------------

def test_nothing_that_runs_on_its_own_names_the_script():
    places = [REPO_ROOT / d for d in ("schema", "helm", "electric", ".github")]
    places.append(REPO_ROOT / "docker-compose.yml")
    assert (REPO_ROOT / "schema").is_dir()
    seen = 0
    for p in places:
        files = [p] if p.is_file() else (sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [])
        for f in files:
            seen += 1
            text = f.read_bytes().decode("utf-8", "replace")
            assert "clear_label_body_absent" not in text, str(f)
    assert seen > 0


# --- docstring ------------------------------------------------------------

def test_docstring_names_the_cost_and_the_person_confirming():
    doc = " ".join(SCRIPT.read_text(encoding="utf-8").split())
    assert "shape update" in doc and "never runs in a helm hook" in doc
    assert "nation columns" in doc and "A person confirms" in doc
    assert "row<TAB>table<TAB>primary key as a JSON array" in doc
    assert b"\r" not in SCRIPT.read_bytes()


# ---------------------------------------------------------------------------
# Postgres: the script's own SQL strings against the real trigger
# ---------------------------------------------------------------------------

PK = {"asset_declaration": ("asset_id",), "asset_cm_state": ("asset_id",)}
TWO_DIM = lbv.TWO_DIM_P2
NATION_ONLY = lbv.NATION_ONLY_P2
GOOD_BODY = lbv._h_body(["H1"], release=["BDR"])
GOOD_KEY = lbv._lk2_key(lbv.POLICY_2, ["ATL"], ["BDR"], ["data_rights_holder", "H1"])
OTHER_BODY = lbv._h_body(["H2"], release=["BDR"])  # under GOOD_KEY: label_key_mismatch


def _put(table: str, id_: str, key=None, body=None) -> str:
    if table == "asset_declaration":
        return lbv._ins(id_, "ATL", ["BDR"], key, body, table="asset_declaration")
    return ("INSERT INTO asset_cm_state (asset_id, originator_nation, releasable_to, label_key, label) "
            "VALUES (%s, 'ATL', ARRAY['BDR']::text[], %s, %s);"
            % (lbv._lit(id_), lbv._lit(key), "NULL" if body is None else lbv._jb(body)))


def _fixture(held: bool = True) -> list[str]:
    """nb1 and nb2 as an earlier trigger left them. 20261203000000's trigger no
    longer raises label_body_absent and keeps a refused: key as given, so they
    are written with the sentinel."""
    sentinel = "refused:label_body_absent"
    lines = [lbv._policy(lbv.POLICY_2, TWO_DIM, held=held)]
    for t in PK:
        lines += [_put(t, "nb1", sentinel), _put(t, "nb2", sentinel),
                  _put(t, "other", GOOD_KEY, OTHER_BODY),
                  _put(t, "good", GOOD_KEY, GOOD_BODY)]
    return lines


def _snap(tag: str) -> list[str]:
    return [lbv._tag(f"{tag}_{t}",
                     "(SELECT count(*) || '#' || coalesce(string_agg(asset_id || '|' || coalesce(label_key, 'N') "
                     "|| '|' || coalesce(label::text, 'N'), ';' ORDER BY asset_id), '') FROM %s)" % t)
            for t in PK]


def _counts(tag: str) -> list[str]:
    return [lbv._tag(f"{tag}_{t}", "(%s)" % cl.count_sql(t)) for t in PK]


def _states(tag: str) -> list[str]:
    return [lbv._row(tag + "_" + t, t, "asset_id", i) for t in PK for i in ("nb1", "nb2", "other", "good")]


@requires_pg
def test_pg_fixture_is_refused_as_expected_and_the_count_reads_only():
    rows = lbv._run("\n".join(
        _fixture() + _counts("n") + _snap("before") + _counts("again") + _snap("after") + _states("s")))
    for t in PK:
        assert rows["n_" + t] == [["2"]], t
        assert rows["again_" + t] == [["2"]]
        assert rows["before_" + t] == rows["after_" + t]
        got = {r[0]: r[1] for r in rows["s_" + t]}
        assert got["nb1"] == got["nb2"] == "refused:label_body_absent"
        assert got["other"] == "refused:label_key_mismatch"
        assert got["good"] == GOOD_KEY


def _clear_all() -> list[str]:
    return [cl.clear_batch_sql(t, pk, None, 5000) + ";" for t, pk in PK.items()]


@requires_pg
def test_pg_update_under_a_nation_only_policy_keys_exactly_the_refused_rows():
    keep = ("other", "good")
    rows = lbv._run("\n".join(
        _fixture() + _states("b")
        + [lbv._policy(lbv.POLICY_2, NATION_ONLY)]
        + _clear_all() + _counts("after") + _states("a")
        + [lbv._tag("chk_%s_%s" % (t, i),
                    "(SELECT label_key = label_key_of(originator_nation, releasable_to) "
                    "AND label_key LIKE 'lk1:%%' FROM %s WHERE asset_id = %s)" % (t, lbv._lit(i)))
           for t in PK for i in ("nb1", "nb2")]))
    for t in PK:
        before = {r[0]: r[1:] for r in rows["b_" + t]}
        after = {r[0]: r[1:] for r in rows["a_" + t]}
        assert rows["after_" + t] == [["0"]]
        for i in keep:
            assert after[i] == before[i], (t, i)
        for i in ("nb1", "nb2"):
            assert after[i][0].startswith("lk1:") and after[i][1] != lbv.NULL_MARK
            assert rows["chk_%s_%s" % (t, i)] == [["true"]]


@requires_pg
def test_pg_update_under_a_two_dimension_declaration_keys_from_the_nation_pair():
    rows = lbv._run("\n".join(
        _fixture() + _counts("n") + _clear_all() + _counts("after") + [lbv._refusals("r")]
        + [lbv._tag("chk_" + t, "(SELECT count(*) FROM %s WHERE label_key LIKE 'lk1:%%')" % t) for t in PK]))
    for t in PK:
        assert rows["n_" + t] == [["2"]]
        assert rows["after_" + t] == [["0"]]
        assert rows["chk_" + t] == [["2"]]
    assert not [r for r in rows["r"] if r[1] == "label_body_absent"]


@requires_pg
def test_pg_update_before_label_policy_held_is_refused_again():
    # Why the script refuses to write there.
    rows = lbv._run("\n".join(
        _fixture(held=False) + _counts("n") + _clear_all() + _counts("after") + [lbv._refusals("r")]),
        upto=lbv.MIGRATION)
    for t in PK:
        assert rows["n_" + t] == rows["after_" + t] == [["2"]]
    assert sorted(r for r in rows["r"] if r[1] == "label_body_absent") == [
        [t, "label_body_absent", "", "2"] for t in sorted(PK)]


@requires_pg
def test_pg_dry_run_lists_the_refused_rows_and_changes_nothing():
    listing = [lbv._tag("l_" + t, "(SELECT coalesce(string_agg(k::text, ';'), '') FROM (%s) q(k))"
                        % cl.list_batch_sql(t, pk, None, 5)) for t, pk in PK.items()]
    rows = lbv._run("\n".join(_fixture() + _snap("before") + listing + _snap("after")))
    for t in PK:
        assert rows["l_" + t] == [['["nb1"];["nb2"]']], t
        assert rows["before_" + t] == rows["after_" + t]
