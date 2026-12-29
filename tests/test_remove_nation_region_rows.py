"""
scripts/remove_nation_region_rows.py: offline with the kubectl runner faked, and
its SQL run against postgres (cases skip without OPENDDIL_TEST_PG_DSN and psql,
as in tests/test_region_registry_label_sql.py; CI fails the job on any skip).
The postgres cases run the module's own statements, not a copy.

Fixtures use invented values only: nations ATL, BDR; region R1, R2.
"""
from __future__ import annotations

import importlib.util
import io
import re
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
SCRIPT = TESTS.parent / "scripts" / "remove_nation_region_rows.py"


def _load(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rm = _load(SCRIPT, "remove_nation_region_rows_t")
reg = _load(TESTS / "test_region_registry_label_sql.py", "region_registry_label_helpers_rm")
lbv = reg.lbv
requires_pg = lbv.requires_pg
WRITE = re.compile(r"\b(UPDATE|INSERT|DELETE|ALTER|DROP|TRUNCATE)\b")


def _cp(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# --- offline ---------------------------------------------------------------

def _kube(responses, calls):
    def run(argv, **kw):
        calls.append(argv)
        return responses(argv)
    return rm.Kube("ctx-a", "ns-a", "pod-0", "openddil", run=run)


def _store(have=None, active=1, nation=2, kept=1, deleted=(2, 2, 2)):
    have = list(rm.TABLES) if have is None else have

    def responses(argv):
        sql = argv[-1]
        if "information_schema.columns" in sql:
            return _cp("\n".join(have) + "\n")
        if sql == rm.POLICY_SQL:
            return _cp(f"{active}\n")
        if sql.startswith("SELECT count(*)") and "NOT (" in sql:
            return _cp(f"{kept}\n")
        if sql.startswith("SELECT count(*)"):
            return _cp(f"{nation}\n")
        if sql.startswith("WITH d0 AS"):
            return _cp("deleted\t" + "\t".join(str(n) for n in deleted) + "\n")
        raise AssertionError(sql)
    return responses


def test_the_predicate_is_one_constant_used_by_every_statement():
    assert rm.NATION_ROW == "label_key IS NULL AND label IS NULL AND releasability_class NOT LIKE 'lk2:%'"
    for t in rm.TABLES:
        assert rm.NATION_ROW in rm.count_sql(t)
        assert f"NOT ({rm.NATION_ROW})" in rm.kept_sql(t)
    assert rm.delete_sql().count(rm.NATION_ROW) == 3


def test_dry_mode_prints_counts_and_kept_per_table_and_issues_no_write():
    calls = []
    out = io.StringIO()
    assert rm.step_dry(_kube(_store(nation=2, kept=1), calls), out) == rm.EXIT_OK
    assert out.getvalue().splitlines() == [
        "region_fleet_summary\t2", "region_fleet_summary\tkept=1",
        "region_top_factors\t2", "region_top_factors\tkept=1",
        "region_wear_trends\t2", "region_wear_trends\tkept=1",
        "total\t6"]
    assert not any(WRITE.search(a[-1]) for a in calls)
    assert not any("-c" in a and "SET lock_timeout = '5s'" in a for a in calls)


def test_dry_mode_does_not_need_a_policy():
    calls = []
    assert rm.step_dry(_kube(_store(active=0), calls), io.StringIO()) == rm.EXIT_OK
    assert not any(a[-1] == rm.POLICY_SQL for a in calls)


def test_delete_without_an_active_policy_refuses_and_issues_no_delete():
    calls = []
    with pytest.raises(rm.Refusal) as e:
        rm.step_delete(_kube(_store(active=0), calls), io.StringIO())
    assert "active" in e.value.reason
    assert not any("DELETE" in a[-1] for a in calls)


def test_a_missing_column_refuses_in_both_modes():
    for step in (rm.step_dry, rm.step_delete):
        calls = []
        with pytest.raises(rm.Refusal) as e:
            step(_kube(_store(have=["region_fleet_summary"]), calls), io.StringIO())
        assert "region_top_factors" in e.value.reason and "not applied" in e.value.reason
        assert not any("DELETE" in a[-1] for a in calls)


def test_delete_issues_one_transaction_with_all_three_deletes_and_the_timeouts():
    calls = []
    out = io.StringIO()
    assert rm.step_delete(_kube(_store(deleted=(2, 3, 4)), calls), out) == rm.EXIT_OK
    dels = [a for a in calls if "DELETE" in a[-1]]
    assert len(dels) == 1
    sql = dels[0][-1]
    assert sql.startswith("WITH d0 AS") and sql.count("DELETE FROM") == 3
    for t in rm.TABLES:
        assert f'DELETE FROM "{t}"' in sql
    assert sql.count("RETURNING") == 3
    assert "SET lock_timeout = '5s'" in dels[0] and "SET statement_timeout = '120s'" in dels[0]
    assert out.getvalue().splitlines() == [
        "region_fleet_summary\tdeleted=2", "region_top_factors\tdeleted=3",
        "region_wear_trends\tdeleted=4", "total\tdeleted=9"]


def test_a_garbled_delete_result_is_a_refusal():
    with pytest.raises(rm.Refusal):
        rm.parse_deleted("something else\n")
    with pytest.raises(rm.Refusal):
        rm.parse_deleted("deleted\t1\t2\n")


def test_argv_is_pinned_to_the_context_and_namespace():
    calls = []
    rm.step_delete(_kube(_store(), calls), io.StringIO())
    assert calls
    assert all(a[:5] == ["kubectl", "--context", "ctx-a", "-n", "ns-a"] for a in calls)
    assert all(a[5:8] == ["exec", "pod-0", "--"] and a[8] == "psql" for a in calls)
    assert all("ON_ERROR_STOP=1" in a for a in calls)


def _helm(tmp_path):
    g = tmp_path / "scripts" / "lib"
    g.mkdir(parents=True, exist_ok=True)
    (g / "require-cluster.sh").write_text("echo 'cluster: ctx-a (asserted)'\n", encoding="utf-8")
    return tmp_path


def _runner(**store):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if argv[0] == "bash":
            return _cp("cluster: ctx-a (asserted)\n")
        return _store(**store)(argv)
    return run, calls


ARGS = ["-n", "ns-a", "--pod", "pod-0"]


def test_main_default_is_the_dry_mode_and_writes_nothing(tmp_path, capsys):
    run, calls = _runner()
    assert rm.main(["--helm-dir", str(_helm(tmp_path))] + ARGS, run=run) == 0
    assert "total\t6" in capsys.readouterr().out
    assert calls[0][0] == "bash"  # the guard ran first
    assert not any(WRITE.search(a[-1]) for a in calls[1:])


def test_main_delete_flag_deletes(tmp_path, capsys):
    run, calls = _runner()
    assert rm.main(["--delete", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run) == 0
    assert "total\tdeleted=6" in capsys.readouterr().out
    assert sum("DELETE" in a[-1] for a in calls[1:]) == 1


def test_main_delete_without_policy_is_exit_3_and_deletes_nothing(tmp_path):
    run, calls = _runner(active=0)
    assert rm.main(["--delete", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run) == 3
    assert not any("DELETE" in a[-1] for a in calls)


def test_main_context_mismatch_is_refused_before_any_kubectl(tmp_path):
    run, calls = _runner()
    rc = rm.main(["--delete", "--helm-dir", str(_helm(tmp_path)), "--context", "ctx-b"] + ARGS, run=run)
    assert rc == 3 and len(calls) == 1
    run, _ = _runner()
    assert rm.main(["--helm-dir", str(_helm(tmp_path)), "--context", "ctx-a"] + ARGS, run=run) == 0


def test_main_guard_exit_78_is_a_halt(tmp_path):
    def run(argv, **kw):
        return _cp("", 78, "")
    with pytest.raises(SystemExit) as e:
        rm.main(["--delete", "--helm-dir", str(_helm(tmp_path))] + ARGS, run=run)
    assert e.value.code == 78


def test_the_docstring_names_both_invocations_and_the_refusals():
    doc = rm.__doc__
    assert "--delete" in doc and "Electric shape delete" in doc
    assert "lacks label_key" in doc and "active = true" in doc


# --- postgres --------------------------------------------------------------

A, DECL, TABLES = reg.A, reg.DECL, reg.TABLES
KEY, BODY = reg.KEY_ATL_NO_HOLDER, reg._body(["ATL"], [])


def _seed() -> list[str]:
    """Per table: an lk2 row with no label (written before any policy was
    active), then under an active held policy two nation-mode rows, an lk2 row
    the trigger stamps, and a row the trigger refuses."""
    lines = []
    for t in TABLES:
        lines.append(reg._region(t, "R0", reg.KEY_ATL_H1, ["ATL"]))
    lines.append(reg._active(A, DECL))
    for t in TABLES:
        lines += [
            reg._region(t, "R1", "ATL,BDR", ["ATL", "BDR"], orig="ATL"),
            reg._region(t, "R1", "", [], orig="ATL"),
            reg._region(t, "R2", KEY, ["ATL"], key=KEY, body=BODY),
            reg._region(t, "R3", "ATL", ["ATL"], key=KEY, body=BODY),
        ]
    return lines


def _counts(tag: str) -> list[str]:
    return ["SELECT '%s_%s', count(*) FROM %s;" % (tag, t, t) for t in TABLES]


def _scalar(tag: str, sql: str) -> str:
    return "SELECT '%s', (%s);" % (tag, sql)


def _probe() -> list[str]:
    out = []
    for t in TABLES:
        out += [_scalar("dry_" + t, rm.count_sql(t)), _scalar("kept_" + t, rm.kept_sql(t))]
    return out


def _classes(tag: str) -> list[str]:
    return ["SELECT '%s_%s', releasability_class, coalesce(label_key, '%s') FROM %s "
            "ORDER BY releasability_class;" % (tag, t, lbv.NULL_MARK, t) for t in TABLES]


@requires_pg
def test_dry_sql_counts_exactly_the_nation_rows_and_changes_nothing():
    rows = lbv._run("\n".join(_seed() + _counts("before") + _probe() + _counts("after")))
    for t in TABLES:
        assert rows["dry_" + t] == [["2"]], t
        assert rows["kept_" + t] == [["3"]], t
        assert rows["before_" + t] == rows["after_" + t] == [["5"]]


@requires_pg
def test_delete_sql_removes_exactly_the_nation_rows_and_a_second_run_removes_none():
    rows = lbv._run("\n".join(_seed() + _classes("pre") + [rm.delete_sql() + ";"] + _classes("post")
                              + [rm.delete_sql() + ";"] + _classes("again") + _probe()))
    assert rows["deleted"] == [["2", "2", "2"], ["0", "0", "0"]]
    for t in TABLES:
        classes = [r[0] for r in rows["post_" + t]]
        assert sorted(classes) == sorted([reg.KEY_ATL_H1, KEY, "ATL"])
        keys = {r[0]: r[1] for r in rows["post_" + t]}
        assert keys[reg.KEY_ATL_H1] == lbv.NULL_MARK and keys[KEY] == KEY
        assert keys["ATL"].startswith("refused:")
        assert rows["again_" + t] == rows["post_" + t]
        assert len(rows["pre_" + t]) == 5
        assert rows["dry_" + t] == [["0"]] and rows["kept_" + t] == [["3"]]
