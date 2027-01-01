"""
scripts/retest_reads.py, offline: the runner is injected, so fixture answers
drive every check. No cluster, no container, no postgres, no port. The same
script run against real Postgres stores is tests-retest/test_retest_reads_db.py
(skipped unless RETEST_MIGRATIONS_DIR is set, so it is not under tests/, where
CI fails on any skip).

Fixtures use invented values only.
"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "retest_reads.py"
spec = importlib.util.spec_from_file_location("retest_reads_offline", SCRIPT)
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

ASSET = "dis:2:1:1011"
APPROVER = "acct-approver"
EP = "ep-0001"
EV = "ev-0001"
T_BEFORE = "2027-01-01T10:00:00.000000Z"
T_CLOSE = "2027-01-01T10:05:00Z"
PODS = {"openddil-postgres-hq-0": "hq", "openddil-tier-pg-edge-01-0": "edge-01",
        "openddil-tier-pg-edge-02-0": "edge-02", "openddil-tier-pg-region-east-0": "region-east"}
GATE_OK = "ADR\nHELD (a named exception): 0 row(s)\nHELD-ROWS: 0 OLDEST-HELD-AGE-S: none\n"


def gate_text(by: dict) -> str:
    lines = ["HELD (a named exception, not a failure)"]
    lines += [f"  held by reason: {r} {n}" for r, n in sorted(by.items())]
    lines.append(f"HELD-ROWS: {sum(by.values())} OLDEST-HELD-AGE-S: 5")
    return "\n".join(lines) + "\n"


CLASS_ROW = {"releasability_class": "lk2:aa", "releasable_to": None, "nominal": 3, "degraded": 0,
             "critical": 0, "non_operational": 0, "asset_count": 3,
             "observed_at": "2027-01-01T10:06:00.000000Z",
             "label": {"dims": {"data_rights_holder": [], "nation": {"release": ["ATL"], "rollup": True}}}}


class World:
    """Answers per (tier, tag); a string starting 'ERR:' is psql stderr."""

    def __init__(self, gate_absent=False):
        self.a: dict = {}
        self.gate: dict = {}
        self.calls: list = []
        self.gate_absent = gate_absent
        for t in ("edge-02", "region-east", "hq"):
            self.a[(t, "open-cm")] = {"row": True, "open": []}
            self.a[(t, "open-fe")] = {"unclosed": 0}
            self.a[(t, "decl")] = {"originator_nation": "ATL", "releasable_to": ["ATL"],
                                   "holder": None, "label_key": "lk2:bb"}
            self.a[(t, "episode")] = {"episode_id": EP, "label_key": "lk2:cc",
                                      "label": {"dims": {"data_rights_holder": []}},
                                      "cleared_by": APPROVER, "cleared_s": T_CLOSE,
                                      "cleared_at": "2027-01-01T10:05:00.000000Z"}
        for t in PODS.values():
            self.a[(t, "refused")] = {"refused": 2, "declared": 1, "asset_key": "lk2:bb"}
            self.gate[t] = (0, GATE_OK)
        self.a[("hq", "now")] = T_BEFORE
        self.a[("hq", "base")] = {"event_id": "ev-old", "case_id": "ev-old", "outcome": "delivered",
                                  "http_status": 200, "first_recorded_at": "2026-12-31T09:00:00.000000Z"}
        self.a[("hq", "ledger")] = [{"event_id": EV, "case_id": EV, "outcome": "delivered",
                                     "http_status": 200, "episode_id": EP}]
        self.a[("hq", "admit")] = [{"kind": "k", "key": "x", "allowed": True,
                                    "approvers": [APPROVER], "on_behalf_of": None}]
        self.a[("region-east", "rollup")] = [CLASS_ROW]

    def run(self, argv, **kw):
        self.calls.append(argv)
        cp = lambda out="", rc=0, err="": subprocess.CompletedProcess(argv, rc, out, err)
        if argv[:2] == ["bash", "-c"]:
            return cp("cluster: ctx-test (asserted)\n")
        if argv[0] == "bash":
            tier = argv[argv.index("--tier") + 1] if "--tier" in argv else "hq"
            rc, text = self.gate[tier]
            return cp(text, rc)
        assert argv[0] == "kubectl" and "exec" in argv
        tier = PODS[argv[argv.index("exec") + 1]]
        sql = argv[-1]
        assert sql.startswith("/*") and "BEGIN READ ONLY;" in sql and sql.rstrip().endswith("COMMIT;")
        tag = re.match(r"/\*(\S+?)\*/", sql).group(1)
        v = self.a.get((tier, tag))
        if isinstance(v, str) and v.startswith("ERR:"):
            return cp("", 1, v[4:])
        return cp("" if v is None else json.dumps(v) + "\n")


@pytest.fixture
def helm(tmp_path):
    d = tmp_path / "helm"
    (d / "scripts" / "lib").mkdir(parents=True)
    (d / "scripts" / "lib" / "require-cluster.sh").write_text("# stand-in\n")
    (d / "scripts" / "check-releasability-completeness.sh").write_text("# stand-in\n")
    return d


def cmd(helm, tmp_path, mode, *extra):
    base = [mode, "--helm-dir", str(helm), "--context", "ctx-test", "-n", "ns", "--asset", ASSET]
    if mode == "before":
        return base + ["--out", str(tmp_path / "B.json")] + list(extra)
    return base + ["--before", str(tmp_path / "B.json"), "--approver", APPROVER,
                   "--out", str(tmp_path / "A.json")] + list(extra)


def go(world, args):
    out = io.StringIO()
    rc = rr.main(args, run=world.run, out=out)
    return rc, out.getvalue()


def do_before(world, helm, tmp_path, *extra):
    return go(world, cmd(helm, tmp_path, "before", *extra))


def do_after(world, helm, tmp_path, *extra):
    return go(world, cmd(helm, tmp_path, "after", *extra))


def doc(tmp_path, name="A.json"):
    return json.loads((tmp_path / name).read_text())


def verdict(tmp_path, cid, tier, name="A.json"):
    for c in doc(tmp_path, name)["checks"]:
        if c["id"] == cid and c["tier"] == tier:
            return c
    raise AssertionError(f"no {cid} {tier}")


@pytest.fixture
def both(helm, tmp_path):
    """A clean before read, then a world that is ready for a passing after."""
    w = World()
    rc, out = do_before(w, helm, tmp_path)
    assert rc == 0 and "RETEST-BEFORE: PASS" in out, out
    return w


# --- before: each check, PASS and FAIL ------------------------------------------

def test_before_passes_on_a_clean_asset(helm, tmp_path):
    rc, out = do_before(World(), helm, tmp_path)
    assert rc == 0 and "RETEST-BEFORE: PASS" in out
    d = doc(tmp_path, "B.json")
    assert d["asset"] == ASSET and d["read_at"] == T_BEFORE
    assert d["tiers"] == ["edge-01", "edge-02", "region-east", "hq"]
    assert d["sha256"] == rr.sha_of(d)
    assert verdict(tmp_path, "B-base", "hq", "B.json")["value"]["event_id"] == "ev-old"
    assert "NOT READ HERE" in out


def test_b_open_fails_on_an_open_discrepancy(helm, tmp_path):
    w = World()
    w.a[("edge-02", "open-cm")] = {"row": True, "open": ["abcd1234:17"]}
    rc, out = do_before(w, helm, tmp_path)
    assert rc == 1 and "RETEST-BEFORE: STOP (B-open edge-02)" in out


def test_b_open_fails_on_an_episode_row_that_is_not_closed(helm, tmp_path):
    w = World()
    w.a[("hq", "open-fe")] = {"unclosed": 1}
    rc, out = do_before(w, helm, tmp_path)
    assert rc == 1 and "B-open hq" in out.split("RETEST-BEFORE:")[1]


def test_b_base_is_none_when_the_asset_has_no_rows(helm, tmp_path):
    w = World()
    w.a[("hq", "base")] = None
    rc, _ = do_before(w, helm, tmp_path)
    c = verdict(tmp_path, "B-base", "hq", "B.json")
    assert rc == 0 and c["verdict"] == "INFO" and c["value"] == "none"


def test_b_held_records_the_map_from_gate_exit_0_and_1(helm, tmp_path):
    w = World()
    w.gate["edge-01"] = (1, gate_text({"refused:no_key": 2, "held_policy": 1}))
    rc, _ = do_before(w, helm, tmp_path)
    c = verdict(tmp_path, "B-held", "edge-01", "B.json")
    assert rc == 0 and c["verdict"] == "INFO"
    assert c["value"]["by_reason"] == {"refused:no_key": 2, "held_policy": 1}
    assert c["value"]["gate_exit"] == 1
    # the hub is gated alone, the tiers by name
    gates = [a for a in w.calls if a[0] == "bash" and a[1] != "-c"]
    assert any("--root-only" in a for a in gates)
    assert any(a[a.index("--tier") + 1] == "edge-02" for a in gates if "--tier" in a)


def test_b_held_exit_3_and_any_other_exit_is_unread(helm, tmp_path):
    w = World()
    w.gate["edge-01"] = (3, "GATE NOT RUN")
    w.gate["edge-02"] = (78, "")
    rc, out = do_before(w, helm, tmp_path)
    assert rc == 0
    for t, code in (("edge-01", 3), ("edge-02", 78)):
        c = verdict(tmp_path, "B-held", t, "B.json")
        assert c["verdict"] == "UNREAD" and c["why"] == "gate not run" and c["value"]["gate_exit"] == code
    assert "UNREAD gate not run" in out


def test_b_held_gate_absent_records_the_withheld_count(helm, tmp_path):
    (helm / "scripts" / "check-releasability-completeness.sh").unlink()
    w = World()
    for t in PODS.values():
        w.a[(t, "withheld")] = {"no_label": 2}
    rc, out = do_before(w, helm, tmp_path)
    c = verdict(tmp_path, "B-held", "hq", "B.json")
    assert rc == 0 and c["verdict"] == "UNREAD" and c["why"] == "gate absent"
    wd = verdict(tmp_path, "B-withheld", "hq", "B.json")
    assert wd["verdict"] == "INFO" and wd["value"]["by_reason"] == {"no_label": 2}
    assert "UNREAD gate absent" in out


def test_b_refused_fails_when_the_asset_key_is_refused_and_counts_the_others(helm, tmp_path):
    w = World()
    rc, _ = do_before(w, helm, tmp_path)
    c = verdict(tmp_path, "B-refused", "hq", "B.json")
    assert rc == 0 and c["verdict"] == "INFO" and c["value"]["others_refused"] == 2
    w.a[("edge-01", "refused")] = {"refused": 3, "declared": 1, "asset_key": "refused:no_key"}
    rc, out = do_before(w, helm, tmp_path)
    assert rc == 1 and "B-refused edge-01" in out.split("RETEST-BEFORE:")[1]
    assert verdict(tmp_path, "B-refused", "edge-01", "B.json")["value"]["others_refused"] == 2


def test_b_holder_info_when_empty_and_fail_when_not(helm, tmp_path):
    w = World()
    rc, _ = do_before(w, helm, tmp_path)
    assert rc == 0 and verdict(tmp_path, "B-holder", "edge-02", "B.json")["verdict"] == "INFO"
    w.a[("region-east", "decl")]["holder"] = ["H1"]
    rc, out = do_before(w, helm, tmp_path)
    assert rc == 1 and "B-holder region-east" in out.split("RETEST-BEFORE:")[1]
    # --expect-holder overrides the expected value
    rc, _ = do_before(w, helm, tmp_path, "--expect-holder", "H1")
    assert verdict(tmp_path, "B-holder", "region-east", "B.json")["verdict"] == "INFO"
    assert verdict(tmp_path, "B-holder", "edge-02", "B.json")["verdict"] == "FAIL"


def test_b_rollup_records_the_class_row(helm, tmp_path):
    do_before(World(), helm, tmp_path)
    c = verdict(tmp_path, "B-rollup", "region-east", "B.json")
    assert c["verdict"] == "INFO" and c["value"][0]["asset_count"] == 3


def test_a_missing_column_is_unread_schema_not_a_crash(helm, tmp_path):
    w = World()
    w.a[("edge-02", "open-cm")] = 'ERR:ERROR:  column "manual_discrepancies" does not exist'
    w.a[("hq", "refused")] = 'ERR:ERROR:  column "label_key" of relation "asset_declaration" does not exist'
    w.a[("hq", "base")] = 'ERR:ERROR:  relation "egress_delivered_events" does not exist'
    rc, out = do_before(w, helm, tmp_path)
    assert rc == 0
    assert verdict(tmp_path, "B-open", "edge-02", "B.json")["why"].startswith("schema: manual_discrepancies")
    assert verdict(tmp_path, "B-refused", "hq", "B.json")["why"] == "schema: asset_declaration.label_key"
    assert verdict(tmp_path, "B-base", "hq", "B.json")["why"] == "schema: egress_delivered_events"
    assert "UNREAD schema: egress_delivered_events" in out


def test_open_still_fails_when_the_other_signal_is_unread(helm, tmp_path):
    w = World()
    w.a[("hq", "open-cm")] = {"row": True, "open": ["abcd1234:17"]}
    w.a[("hq", "open-fe")] = 'ERR:ERROR:  relation "failure_episodes" does not exist'
    rc, _ = do_before(w, helm, tmp_path)
    assert rc == 1 and verdict(tmp_path, "B-open", "hq", "B.json")["verdict"] == "FAIL"


def test_the_guard_refusal_exits_78_and_reads_nothing(helm, tmp_path):
    w = World()
    orig = w.run

    def refusing(argv, **kw):
        if argv[:2] == ["bash", "-c"]:
            return subprocess.CompletedProcess(argv, 78, "", "REFUSING TO RUN: wrong cluster.\n")
        return orig(argv, **kw)

    out = io.StringIO()
    rc = rr.main(cmd(helm, tmp_path, "before"), run=refusing, out=out)
    assert rc == 78 and not any(a[0] == "kubectl" for a in w.calls)


def test_a_context_that_is_not_the_asserted_one_exits_78(helm, tmp_path):
    args = cmd(helm, tmp_path, "before")
    args[args.index("--context") + 1] = "other"
    rc, _ = go(World(), args)
    assert rc == 78


def test_bad_input_exits_2(helm, tmp_path):
    args = cmd(helm, tmp_path, "before")
    args[args.index("--asset") + 1] = "x'; DROP TABLE y; --"
    assert go(World(), args)[0] == 2
    assert go(World(), ["before"])[0] == 2


def test_the_sql_is_always_one_read_only_transaction(helm, tmp_path):
    w = World()
    do_before(w, helm, tmp_path)
    kube = [a for a in w.calls if a[0] == "kubectl"]
    assert kube and all(re.search(r"BEGIN READ ONLY; .* COMMIT;$", a[-1]) for a in kube)
    assert all(a[:5] == ["kubectl", "--context", "ctx-test", "-n", "ns"] for a in kube)
    assert not any(re.search(r"\b(INSERT|UPDATE|DELETE|DROP|ALTER)\b", a[-1]) for a in kube)


# --- after ----------------------------------------------------------------------

def test_after_passes_on_the_clean_run(both, helm, tmp_path):
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 0 and "RETEST-AFTER: PASS" in out, out
    assert verdict(tmp_path, "A-ledger", "hq")["value"]["event_id"] == EV
    assert EV in out
    assert doc(tmp_path)["before_sha256"] == doc(tmp_path, "B.json")["sha256"]


def test_two_new_ledger_rows_fail(both, helm, tmp_path):
    both.a[("hq", "ledger")] = both.a[("hq", "ledger")] * 2
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-ledger hq" in out.split("RETEST-AFTER:")[1]


def test_no_new_ledger_row_fails(both, helm, tmp_path):
    both.a[("hq", "ledger")] = []
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-ledger hq" in out.split("RETEST-AFTER:")[1]


@pytest.mark.parametrize("change", [{"outcome": "held"}, {"http_status": 503}, {"case_id": "other"}, {"case_id": None}])
def test_ledger_row_must_be_delivered_200_and_case_equals_event(both, helm, tmp_path, change):
    both.a[("hq", "ledger")][0].update(change)
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-ledger hq" in out.split("RETEST-AFTER:")[1]


def test_a_wrong_approver_fails_admit_and_closed(both, helm, tmp_path):
    both.a[("hq", "admit")][0]["approvers"] = ["someone-else"]
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-admit hq" in out.split("RETEST-AFTER:")[1]
    both.a[("hq", "admit")][0]["approvers"] = []
    both.a[("hq", "admit")][0]["on_behalf_of"] = APPROVER
    both.a[("edge-02", "episode")]["cleared_by"] = "someone-else"
    rc, out = do_after(both, helm, tmp_path)
    tail = out.split("RETEST-AFTER:")[1]
    assert rc == 1 and "A-closed edge-02" in tail and "A-admit" not in tail


def test_a_refused_intake_record_does_not_count(both, helm, tmp_path):
    both.a[("hq", "admit")][0]["allowed"] = False
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-admit hq" in out.split("RETEST-AFTER:")[1]


def test_tiers_disagreeing_on_the_close_time_fail(both, helm, tmp_path):
    both.a[("region-east", "episode")]["cleared_s"] = "2027-01-01T10:05:01Z"
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-closed all" in out.split("RETEST-AFTER:")[1]


def test_an_episode_not_closed_at_a_tier_fails(both, helm, tmp_path):
    both.a[("edge-02", "episode")] = None
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-closed edge-02" in out.split("RETEST-AFTER:")[1]


def test_stamp_needs_a_body_that_matches_the_declared_holder(both, helm, tmp_path):
    both.a[("edge-02", "episode")]["label"] = None
    both.a[("edge-02", "episode")]["label_key"] = None
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-stamp edge-02" in out.split("RETEST-AFTER:")[1]
    both.a[("edge-02", "episode")]["label"] = {"dims": {"data_rights_holder": ["H1"]}}
    both.a[("edge-02", "episode")]["label_key"] = "lk2:cc"
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-stamp edge-02" in out.split("RETEST-AFTER:")[1]


def test_rollup_observed_before_the_close_fails(both, helm, tmp_path):
    both.a[("region-east", "rollup")] = [dict(CLASS_ROW, observed_at="2027-01-01T10:01:00.000000Z")]
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-rollup region-east" in out.split("RETEST-AFTER:")[1]
    both.a[("region-east", "rollup")] = []
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-rollup region-east" in out.split("RETEST-AFTER:")[1]


def test_a_fault_open_after_fails(both, helm, tmp_path):
    both.a[("edge-02", "open-cm")] = {"row": True, "open": ["abcd1234:17"]}
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "A-open edge-02" in out.split("RETEST-AFTER:")[1]


def test_a_held_count_moved_at_one_tier_fails_naming_tier_and_reason(both, helm, tmp_path):
    both.gate["edge-01"] = (1, gate_text({"held_policy": 1}))
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 1 and "RETEST-AFTER: FAIL (A-held edge-01)" in out
    assert "held_policy: 0 -> 1" in verdict(tmp_path, "A-held", "edge-01")["note"]


def test_a_held_count_that_drops_also_fails(helm, tmp_path):
    w = World()
    w.gate["hq"] = (0, gate_text({"r": 2}))
    assert do_before(w, helm, tmp_path)[0] == 0
    w.gate["hq"] = (0, gate_text({"r": 1}))
    rc, out = do_after(w, helm, tmp_path)
    assert rc == 1 and "A-held hq" in out.split("RETEST-AFTER:")[1]


def test_a_gate_that_does_not_run_after_is_unread_not_a_pass_of_the_count(both, helm, tmp_path):
    both.gate["edge-01"] = (3, "")
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 0 and verdict(tmp_path, "A-held", "edge-01")["verdict"] == "UNREAD"
    assert "UNREAD (no verdict): A-held edge-01" in out


def test_held_with_the_gate_absent_compares_the_withheld_counts(helm, tmp_path):
    (helm / "scripts" / "check-releasability-completeness.sh").unlink()
    w = World()
    for t in PODS.values():
        w.a[(t, "withheld")] = {"no_label": 2}
    assert do_before(w, helm, tmp_path)[0] == 0
    w.a[("edge-01", "withheld")] = {"no_label": 3}
    rc, out = do_after(w, helm, tmp_path)
    assert rc == 1 and "A-held edge-01" in out.split("RETEST-AFTER:")[1]


# --- the before file --------------------------------------------------------------

def test_a_tampered_before_file_exits_2(both, helm, tmp_path):
    p = tmp_path / "B.json"
    d = json.loads(p.read_text())
    for c in d["checks"]:
        if c["id"] == "B-held" and c["tier"] == "edge-01":
            c["value"]["by_reason"] = {"hidden": 9}
    p.write_text(json.dumps(d))
    n = len(both.calls)
    rc, out = do_after(both, helm, tmp_path)
    assert rc == 2 and "RETEST-AFTER" not in out
    assert len(both.calls) == n  # refused before the guard or any read


def test_a_before_file_for_another_asset_exits_2(both, helm, tmp_path):
    args = cmd(helm, tmp_path, "after")
    args[args.index("--asset") + 1] = "dis:2:1:1010"
    assert go(both, args)[0] == 2


def test_a_before_file_with_other_tiers_exits_2(both, helm, tmp_path):
    rc, _ = go(both, cmd(helm, tmp_path, "after", "--tiers", "edge-02,region-east,hq",
                         "--path-tiers", "edge-02,hq"))
    assert rc == 2


def test_the_sha_is_over_sorted_keys():
    a = {"x": 1, "y": {"b": 1, "a": 2}}
    b = {"y": {"a": 2, "b": 1}, "x": 1}
    assert rr.sha_of(a) == rr.sha_of(b)
    assert rr.sha_of(dict(a, sha256="ignored")) == rr.sha_of(a)


def test_no_account_name_is_a_default():
    p = rr.parser()
    for action in p._subparsers._group_actions[0].choices["after"]._actions:
        if action.dest == "approver":
            assert action.default is None and action.required
