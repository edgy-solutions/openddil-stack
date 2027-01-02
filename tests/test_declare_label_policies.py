"""
scripts/declare_label_policies.py: the plan (a pure function of the index set
and the rows read), its refusals, the digest, the write SQL and main(), offline
with the kubectl runner faked; then the script's own SQL strings against the
real migration chain when OPENDDIL_TEST_PG_DSN is set (skipped otherwise,
exactly as tests/test_label_body_verify_sql.py skips; CI fails the job on any
skip).

Fixtures use invented values only: nations ATL, BDR, CRD; holders H1, H2.
"""
from __future__ import annotations

import copy
import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
REPO_ROOT = TESTS.parent
SCRIPT = REPO_ROOT / "scripts" / "declare_label_policies.py"
POLICIES = TESTS / "policies"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


dl = _load("declare_label_policies_offline", SCRIPT)
lbv = _load("label_body_verify_helpers_declare", TESTS / "test_label_body_verify_sql.py")
requires_pg = lbv.requires_pg

NB = "urn:oid:1.3.6.1.4.1.32473.1"      # nation-only
ACT = "urn:oid:1.3.6.1.4.1.32473.2"     # first-dimension, active
OTHER = "urn:oid:1.3.6.1.4.1.32473.9"
F_NB, F_ACT = "policy-nation-only.json", "policy-first-dimension.json"
LATER = "2026-12-03T05:00:00Z"
VOCAB_VALUES = ("ATL", "BDR", "CRD", "H1", "H2")


def _cp(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# --- fixtures ----------------------------------------------------------------

def variant(tmp_path: Path, **edits):
    """The tests/policies index copied under tmp_path with edits (file name ->
    callable on the parsed dict); returns the loaded PolicySet."""
    for name in ("index.json", F_NB, F_ACT):
        data = json.loads((POLICIES / name).read_text(encoding="utf-8"))
        if name in edits:
            edits[name](data)
        (tmp_path / name).write_bytes(json.dumps(data, indent=2).encode("utf-8") + b"\n")
    return dl.load_policy_set(tmp_path / "index.json")


def _holder(data):
    return data["policy"]["dimensions"][1]


def _add_value(value="CRD", at=LATER):
    def edit(data):
        _holder(data)["vocabulary"].append(value)
        data["policy"]["declared_at"] = at
    return {F_ACT: edit}


def base_ps():
    return dl.load_policy_set(POLICIES / "index.json")


def store_of(ps, active=ACT) -> "dl.Store":
    """The store as a first write of `ps` leaves it."""
    plan = dl.make_plan(ps, dl.Store([], []))
    held = [dict(r, active=(r["policy_id"] == active)) for r in plan.inserts]
    held.sort(key=lambda r: (r["policy_id"], r["declared_at"]))
    nb = plan.policy_insert
    return dl.Store(held, [dict(nb)])


def row(store, pid):
    return [r for r in store.held if r["policy_id"] == pid][-1]


def verbs(plan):
    return [a[0] for a in plan.actions]


def reasons(plan):
    return sorted((pid, r) for pid, r, _ in plan.refusals)


def clean(store):
    return copy.deepcopy(store)


# --- the plan ----------------------------------------------------------------

def test_first_declare_inserts_both_rows_the_label_policy_row_and_activates():
    ps = base_ps()
    plan = dl.make_plan(ps, dl.Store([], []))
    assert verbs(plan) == ["declare", "declare", "insert_label_policy", "activate"]
    assert [r["policy_id"] for r in plan.inserts] == [NB, ACT]
    assert plan.policy_insert["policy_id"] == NB and plan.activate[0] == ACT
    assert not plan.refusals and not plan.idle
    decl = plan.inserts[1]["declaration"]
    assert decl["policy_id"] == ACT
    assert sorted(decl["dimensions"][0]) == ["has_author", "name", "owner", "type", "vocabulary",
                                                "widen_roles"]


def test_a_store_that_matches_is_all_unchanged_and_idle():
    ps = base_ps()
    plan = dl.make_plan(ps, store_of(ps))
    assert verbs(plan) == ["unchanged", "unchanged", "label_policy_unchanged"]
    assert plan.idle and not plan.inserts and plan.activate is None


def test_dimension_order_and_non_hierarchical_vocabulary_order_are_not_changes():
    ps = base_ps()
    s = store_of(ps)
    r = row(s, ACT)
    r["declaration"]["dimensions"].reverse()
    r["declaration"]["dimensions"][0]["vocabulary"].reverse()
    assert dl.make_plan(ps, s).idle


def test_an_added_value_redeclares_under_the_same_id_and_moves_the_activation(tmp_path):
    old = store_of(base_ps())
    ps = variant(tmp_path, **_add_value())
    plan = dl.make_plan(ps, old)
    assert not plan.refusals
    assert ("redeclare", ACT, "added=1") in plan.actions and ("unchanged", NB) in plan.actions
    assert len(plan.inserts) == 1 and plan.inserts[0]["declared_at"] == "2026-12-03T05:00:00.000000Z"
    assert plan.activate == (ACT, plan.inserts[0]["declared_at"])


def test_an_added_value_on_the_non_active_policy_does_not_touch_the_active_flag(tmp_path):
    def edit(data):
        data["policy"]["dimensions"][0]["vocabulary"].append("DRS")
        data["policy"]["declared_at"] = LATER
    ps = variant(tmp_path, **{F_NB: edit})
    plan = dl.make_plan(ps, store_of(base_ps()))
    assert ("redeclare", NB, "added=1") in plan.actions and plan.activate is None


def test_activation_moves_when_another_row_is_active_or_none_is():
    ps = base_ps()
    for active in (NB, None):
        plan = dl.make_plan(ps, store_of(ps, active=active))
        assert plan.activate == (ACT, row(store_of(ps), ACT)["declared_at"])
        assert ("activate", ACT) in plan.actions and not plan.inserts


def test_the_not_later_declared_at_is_policy_id_reused(tmp_path):
    ps = variant(tmp_path, **_add_value(at="2026-12-02T04:10:00Z"))
    plan = dl.make_plan(ps, store_of(base_ps()))
    assert plan.refusals == [(ACT, "policy_id_reused", "declared_at_not_later")]
    assert not plan.inserts


def test_a_removed_value_is_vocabulary_value_removed(tmp_path):
    s = store_of(base_ps())
    row(s, ACT)["declaration"]["dimensions"][1]["vocabulary"].append("H3")
    plan = dl.make_plan(base_ps(), s)
    assert reasons(plan) == [(ACT, "vocabulary_value_removed")]
    assert plan.refusals[0][2] == "data_rights_holder=1"


def test_removed_and_reused_are_both_reported():
    s = store_of(base_ps())
    d = row(s, ACT)["declaration"]["dimensions"]
    d[1]["vocabulary"].append("H3")
    d[1]["owner"] = "someone-else"
    assert reasons(dl.make_plan(base_ps(), s)) == [(ACT, "policy_id_reused"), (ACT, "vocabulary_value_removed")]


def _mut_new_dimension(r):
    r["declaration"]["dimensions"].append({"name": "extra", "type": "restrictive", "vocabulary": ["H1"],
                                           "has_author": False, "owner": "x"})


def _mut_removed_dimension(r):
    r["declaration"]["dimensions"].pop()
    r["declaration"]["dimensions"].append({"name": "extra", "type": "restrictive", "vocabulary": ["H1"],
                                           "has_author": False, "owner": "x"})


def _mut_pop_dimension(r):
    r["declaration"]["dimensions"].pop(0)


@pytest.mark.parametrize("mutate,detail", [
    (_mut_new_dimension, "dimension_removed:extra"),   # the store has one the file lacks
    (_mut_pop_dimension, "dimension_added:nation"),    # the file has one the store lacks
    (lambda r: r["declaration"]["dimensions"][1].update(type="exclusionary"), "type:data_rights_holder"),
    (lambda r: r["declaration"]["dimensions"][1].update(owner="other-steward"), "owner:data_rights_holder"),
    (lambda r: r["declaration"]["dimensions"][1].update(widen_roles=[]), "widen_roles:data_rights_holder"),
    (lambda r: r["declaration"]["dimensions"][0].update(has_author=False), "has_author:nation"),
    (lambda r: r.update(exports_4774=True), "exports_4774"),
    (lambda r: r.update(review_period="P90D"), "review_period"),
    (lambda r: r.update(supersedes=NB), "supersedes"),
    (lambda r: r.update(policy_identifier="another identifier"), "policy_identifier"),
])
def test_a_changed_member_is_policy_id_reused(mutate, detail):
    s = store_of(base_ps())
    mutate(row(s, ACT))
    plan = dl.make_plan(base_ps(), s)
    assert reasons(plan) == [(ACT, "policy_id_reused")]
    assert detail in plan.refusals[0][2].split(",")
    assert not plan.inserts


def test_a_hierarchical_dimension_keeps_its_levels_in_order(tmp_path):
    def hier(data):
        _holder(data)["type"] = "hierarchical"
    old = store_of(variant(tmp_path, **{F_ACT: hier}))

    def more(front):
        def edit(data):
            hier(data)
            v = _holder(data)["vocabulary"]
            v.insert(0, "CRD") if front else v.append("CRD")
            data["policy"]["declared_at"] = LATER
        return edit
    # Added at either end keeps the existing relative order: allowed.
    for front in (True, False):
        ps = variant(tmp_path, **{F_ACT: more(front)})
        plan = dl.make_plan(ps, old)
        assert not plan.refusals and ("redeclare", ACT, "added=1") in plan.actions

    def swapped(data):
        hier(data)
        _holder(data)["vocabulary"].reverse()
        data["policy"]["declared_at"] = LATER
    plan = dl.make_plan(variant(tmp_path, **{F_ACT: swapped}), old)
    assert reasons(plan) == [(ACT, "policy_id_reused")]
    assert plan.refusals[0][2] == "level_order:data_rights_holder"

    def inside(data):
        hier(data)
        _holder(data)["vocabulary"].insert(1, "CRD")
        data["policy"]["declared_at"] = LATER
    plan = dl.make_plan(variant(tmp_path, **{F_ACT: inside}), old)
    assert not plan.refusals     # between two levels keeps their relative order


def test_supersedes_unknown_and_known(tmp_path):
    def sup(value):
        def edit(data):
            data["policy"]["supersedes"] = value
        return edit
    ps = variant(tmp_path, **{F_ACT: sup(OTHER)})
    plan = dl.make_plan(ps, dl.Store([], []))
    assert (ACT, "supersedes_unknown", "") in plan.refusals
    # Naming the other file of the index is known, with an empty store.
    assert not dl.make_plan(variant(tmp_path, **{F_ACT: sup(NB)}), dl.Store([], [])).refusals
    # Naming an id the store holds is known.
    s = store_of(base_ps())
    s.held.append(dict(row(s, NB), policy_id=OTHER, declaration=dict(row(s, NB)["declaration"], policy_id=OTHER),
                       active=False))
    s.held.sort(key=lambda r: (r["policy_id"], r["declared_at"]))
    ps = variant(tmp_path, **{F_ACT: sup(OTHER)})
    assert (ACT, "supersedes_unknown", "") not in dl.make_plan(ps, s).refusals


def test_no_body_id_changed():
    s = store_of(base_ps())
    s.policy[0]["policy_id"] = OTHER
    plan = dl.make_plan(base_ps(), s)
    assert plan.refusals == [(NB, "no_body_id_changed", "")] and plan.policy_insert is None


def test_label_policy_row_with_the_same_id_is_never_written():
    ps = base_ps()
    plan = dl.make_plan(ps, store_of(ps, active=None))
    assert plan.policy_insert is None
    sql = dl.write_inner_sql(plan, store_of(ps, active=None))
    assert "INSERT INTO label_policy " not in sql and "UPDATE label_policy " not in sql
    assert "declaration" not in sql.split("label_policy_held")[0].replace("label_policy_held", "")


def _copied(s):
    r = row(s, NB)
    r["reason"] = dl.COPY_REASON
    r["declared_at"] = "2026-11-20T00:00:00.000000Z"
    r["policy_identifier"] = r["review_period"] = r["supersedes"] = None
    r["exports_4774"] = False
    for d in r["declaration"]["dimensions"]:
        del d["owner"], d["widen_roles"]
    return r


def test_a_copied_row_with_matching_content_is_redeclared_in_full():
    ps = base_ps()
    s = store_of(ps)
    _copied(s)
    plan = dl.make_plan(ps, s)
    assert ("redeclare", NB, "added=0") in plan.actions and not plan.refusals
    assert plan.inserts[0]["declaration"]["dimensions"][0]["owner"] == "nation-steward"
    assert plan.activate is None


def test_a_copied_row_still_follows_the_declared_at_rule_and_removal():
    ps = base_ps()
    s = store_of(ps)
    _copied(s)["declared_at"] = "2026-11-21T00:00:00.000000Z"
    assert dl.make_plan(ps, s).refusals == [(NB, "policy_id_reused", "declared_at_not_later")]
    s = store_of(ps)
    _copied(s)["declaration"]["dimensions"][0]["vocabulary"].append("H3")
    assert reasons(dl.make_plan(ps, s)) == [(NB, "vocabulary_value_removed")]
    s = store_of(ps)
    _copied(s)["declaration"]["dimensions"][0]["type"] = "restrictive"
    assert reasons(dl.make_plan(ps, s)) == [(NB, "policy_id_reused")]


def test_a_row_that_is_not_the_copy_reason_gets_no_exception():
    ps = base_ps()
    s = store_of(ps)
    r = _copied(s)
    r["reason"] = "something else"
    assert (NB, "policy_id_reused") in reasons(dl.make_plan(ps, s))


def test_held_and_not_in_the_index_is_left_alone():
    ps = base_ps()
    s = store_of(ps)
    s.held.append(dict(row(s, NB), policy_id=OTHER, declaration=dict(row(s, NB)["declaration"], policy_id=OTHER)))
    s.held.sort(key=lambda r: (r["policy_id"], r["declared_at"]))
    plan = dl.make_plan(ps, s)
    assert plan.idle and plan.not_in_index == [OTHER]
    assert f"held, not in the index\t{OTHER}" in dl.render(plan)
    s2 = dl.Store([dict(r, active=False) for r in s.held], s.policy)
    sql = dl.write_inner_sql(dl.make_plan(ps, s2), s2)
    writes = [x for x in sql.split(chr(10)) if x.startswith(("INSERT", "UPDATE"))]
    assert writes and not [x for x in writes if OTHER in x]


def test_every_refusal_is_collected():
    s = store_of(base_ps())
    row(s, ACT)["exports_4774"] = True
    row(s, NB)["declaration"]["dimensions"][0]["vocabulary"].append("H3")
    s.policy[0]["policy_id"] = OTHER
    plan = dl.make_plan(base_ps(), s)
    assert reasons(plan) == [(NB, "no_body_id_changed"), (NB, "vocabulary_value_removed"), (ACT, "policy_id_reused")]


# --- digest ------------------------------------------------------------------

def _digest(ps, s):
    return dl.plan_digest(dl.make_plan(ps, s), ps, s)


def test_the_digest_is_stable_and_changes_with_the_store_or_a_file(tmp_path):
    ps, s = base_ps(), store_of(base_ps())
    d = _digest(ps, s)
    assert re.fullmatch(r"[0-9a-f]{64}", d) and d == _digest(ps, clean(s))
    s2 = clean(s)
    s2.held[0]["active"] = not s2.held[0]["active"]
    assert _digest(ps, s2) != d
    s3 = clean(s)
    s3.held[0]["declared_at"] = "2026-11-20T00:00:00.000000Z"
    assert _digest(ps, s3) != d
    s4 = clean(s)
    s4.held[0]["declaration"]["dimensions"][0]["vocabulary"].append("H3")
    assert _digest(ps, s4) != d
    s5 = clean(s)
    s5.held.append(dict(s5.held[0], policy_id=OTHER, declaration=dict(s5.held[0]["declaration"], policy_id=OTHER)))
    assert _digest(ps, s5) != d
    # A file change that leaves every action the same still changes it.
    def edit(data):
        data["policy"]["reason"] = "reworded"
    assert _digest(variant(tmp_path, **{F_ACT: edit}), s) != d


# --- SQL text ----------------------------------------------------------------

def test_the_write_sql_is_one_transaction_with_a_lock_and_a_recheck():
    ps = base_ps()
    s = dl.Store([], [])
    plan = dl.make_plan(ps, s)
    sql = dl.write_sql(plan, s)
    assert sql.startswith("BEGIN;") and "\nCOMMIT;" in sql
    # the count is read after COMMIT, from a session setting; nothing else follows
    assert sql.rstrip().split("\nCOMMIT;")[1].lstrip().startswith("SELECT 'restamped'")
    assert sql.count("BEGIN;") == 1 and sql.count("COMMIT;") == 1
    assert "SET LOCAL lock_timeout" in sql and "SET LOCAL statement_timeout" in sql
    assert "LOCK TABLE label_policy, label_policy_held IN SHARE ROW EXCLUSIVE MODE;" in sql
    assert sql.index("LOCK TABLE") < sql.index("DO $chk$") < sql.index("INSERT INTO label_policy_held")
    assert sql.index("INSERT INTO label_policy_held") < sql.index("SET active = false WHERE active;") \
        < sql.index("SET active = true")
    inner = dl.write_inner_sql(plan, s)
    assert not re.search(r"\b(BEGIN|COMMIT|ROLLBACK|SET LOCAL)\b", inner.replace("DO $chk$ BEGIN", "").replace(
        "DO $act$ BEGIN", ""))
    assert sql.count("INSERT INTO label_policy_held") == 2
    assert sql.count("INSERT INTO label_policy (") == 1


def test_every_value_in_the_sql_goes_through_lit(tmp_path):
    def edit(data):
        data["policy"]["reason"] = "it's a test"
        data["policy"]["policy_identifier"] = "o'clock"
    ps = variant(tmp_path, **{F_ACT: edit})
    s = dl.Store([], [])
    sql = dl.write_inner_sql(dl.make_plan(ps, s), s)
    assert "'it''s a test'" in sql and "'o''clock'" in sql


def test_kube_runs_the_write_as_one_statement_with_stop_on_error():
    seen = []
    kube = dl.Kube("c", "n", "p", "d", run=lambda a, **k: seen.append(a) or _cp())
    kube.psql("BEGIN; SELECT 1; COMMIT;")
    assert "ON_ERROR_STOP=1" in seen[0] and seen[0].count("-c") == 1 and seen[0][-1].startswith("BEGIN;")


def test_parse_store_reads_what_the_read_sql_returns_and_refuses_junk():
    s = store_of(base_ps())
    assert dl.parse_store(store_json(s)) == s
    for junk in ("", "not json", '{"held": 1, "policy": []}', "{}"):
        with pytest.raises(dl.Refusal):
            dl.parse_store(junk)


# --- main, runner faked ------------------------------------------------------

def store_json(s) -> str:
    return json.dumps({"held": s.held, "policy": s.policy})


class Cluster:
    def __init__(self, before, after=None, exists="t\tt", guard_rc=0):
        self.cur, self.after, self.exists, self.guard_rc = before, after, exists, guard_rc
        self.calls, self.writes = [], []

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        if argv[0] == "bash":
            return _cp("cluster: ctx-a (asserted)\n", self.guard_rc, "")
        sql = argv[-1]
        if sql == dl.EXISTS_SQL:
            return _cp(self.exists + "\n")
        if sql == dl.READ_SQL:
            return _cp(store_json(self.cur) + "\n")
        if sql.startswith("BEGIN;"):
            self.writes.append(sql)
            if self.after is not None:
                self.cur = self.after
            return _cp()
        raise AssertionError(sql)

    @property
    def kubectl(self):
        return [c for c in self.calls if c[0] == "kubectl"]


def _helm(tmp_path):
    g = tmp_path / "helm" / "scripts" / "lib"
    g.mkdir(parents=True, exist_ok=True)
    (g / "require-cluster.sh").write_text("echo 'cluster: ctx-a (asserted)'\n", encoding="utf-8", newline="")
    return tmp_path / "helm"


def _args(tmp_path, *flags, index=None):
    return list(flags) + ["--index", str(index or POLICIES / "index.json"), "--helm-dir", str(_helm(tmp_path)),
                          "-n", "ns-a", "--pod", "pod-0"]


def _digest_of_run(tmp_path, cluster, capsys):
    assert dl.main(_args(tmp_path, "--dry-run"), run=cluster) == 0
    out = capsys.readouterr().out
    return re.search(r"^plan_digest\t([0-9a-f]{64})$", out, re.M).group(1), out


def test_dry_run_prints_actions_and_digest_and_writes_nothing(tmp_path, capsys):
    c = Cluster(dl.Store([], []))
    d, out = _digest_of_run(tmp_path, c, capsys)
    assert "declare\t" + NB + "\tdimensions=1" in out and f"activate\t{ACT}" in out
    assert not c.writes and c.calls[0][0] == "bash"
    assert all(k[:5] == ["kubectl", "--context", "ctx-a", "-n", "ns-a"] for k in c.kubectl)


def test_write_with_the_right_expect_writes_once_and_verifies(tmp_path, capsys):
    ps = base_ps()
    c = Cluster(dl.Store([], []), after=store_of(ps))
    d, _ = _digest_of_run(tmp_path, c, capsys)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=c) == 0
    assert len(c.writes) == 1 and "verified all unchanged" in capsys.readouterr().out


def test_write_with_a_wrong_expect_writes_nothing(tmp_path, capsys):
    c = Cluster(dl.Store([], []), after=store_of(base_ps()))
    assert dl.main(_args(tmp_path, "--write", "--expect", "0" * 64), run=c) == 3
    assert not c.writes and "does not equal" in capsys.readouterr().err


def test_write_after_the_store_moved_since_the_dry_run_writes_nothing(tmp_path, capsys):
    c = Cluster(dl.Store([], []), after=store_of(base_ps()))
    d, _ = _digest_of_run(tmp_path, c, capsys)
    c.cur = store_of(base_ps(), active=None)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=c) == 3
    assert not c.writes


def test_write_exits_3_when_the_read_back_is_not_all_unchanged(tmp_path, capsys):
    c = Cluster(dl.Store([], []), after=store_of(base_ps(), active=NB))
    d, _ = _digest_of_run(tmp_path, c, capsys)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=c) == 3
    assert "after the write" in capsys.readouterr().err
    c2 = Cluster(dl.Store([], []))   # the write changed nothing
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=c2) == 3


@pytest.mark.parametrize("mode", ["--dry-run", "--write"])
def test_nothing_to_do_exits_0_and_says_so(tmp_path, capsys, mode):
    c = Cluster(store_of(base_ps()))
    d, out = _digest_of_run(tmp_path, c, capsys)
    assert "nothing to do" in out
    flags = [mode] if mode == "--dry-run" else [mode, "--expect", d]
    assert dl.main(_args(tmp_path, *flags), run=c) == 0
    assert "nothing to do" in capsys.readouterr().out and not c.writes


def test_a_refusal_exits_3_in_both_modes_and_prints_every_one(tmp_path, capsys):
    s = store_of(base_ps())
    row(s, ACT)["exports_4774"] = True
    s.policy[0]["policy_id"] = OTHER
    c = Cluster(s)
    assert dl.main(_args(tmp_path, "--dry-run"), run=c) == 3
    out = capsys.readouterr().out
    assert f"refused\t{ACT}\tpolicy_id_reused\texports_4774" in out and f"refused\t{NB}\tno_body_id_changed" in out
    d = re.search(r"plan_digest\t(\S+)", out).group(1)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=c) == 3 and not c.writes


def test_migration_not_applied_exits_3(tmp_path, capsys):
    c = Cluster(dl.Store([], []), exists="f\tt")
    assert dl.main(_args(tmp_path, "--dry-run"), run=c) == 3
    assert "migration_not_applied" in capsys.readouterr().err and not c.writes


def test_no_output_carries_a_vocabulary_value_or_free_text(tmp_path, capsys):
    ps = variant(tmp_path, **_add_value())
    index = tmp_path / "index.json"
    s = store_of(base_ps())
    row(s, NB)["declaration"]["dimensions"][0]["vocabulary"].append("H3")
    row(s, ACT)["declaration"]["dimensions"][1]["owner"] = "other-steward"
    for store in (dl.Store([], []), store_of(base_ps()), s):
        c = Cluster(store)
        dl.main(_args(tmp_path, "--dry-run", index=index), run=c)
        cap = capsys.readouterr()
        text = cap.out + cap.err
        for v in VOCAB_VALUES + ("H3", "example policy for tests", "nation-steward", "other-steward"):
            assert v not in text, v


@pytest.mark.parametrize("flags", [
    [],
    ["--write"],
    ["--dry-run", "--expect", "0" * 64],
    ["--dry-run", "--write", "--expect", "0" * 64],
    ["--write", "--expect", "12"],
    ["--write", "--expect", "G" * 64],
])
def test_argument_errors_exit_2_and_run_nothing(tmp_path, flags):
    c = Cluster(dl.Store([], []))
    with pytest.raises(SystemExit) as e:
        dl.main(_args(tmp_path, *flags), run=c)
    assert e.value.code == 2 and c.calls == []


def test_missing_required_arguments_exit_2(tmp_path):
    c = Cluster(dl.Store([], []))
    for drop in ("--index", "--helm-dir", "-n", "--pod"):
        argv = _args(tmp_path, "--dry-run")
        i = argv.index(drop)
        del argv[i:i + 2]
        with pytest.raises(SystemExit) as e:
            dl.main(argv, run=c)
        assert e.value.code == 2
    assert c.calls == []


@pytest.mark.parametrize("flags", [["--dry-run"], ["--write", "--expect", "0" * 64]])
def test_guard_exit_78_stops_before_anything_else(tmp_path, flags):
    c = Cluster(dl.Store([], []), guard_rc=78)
    with pytest.raises(SystemExit) as e:
        dl.main(_args(tmp_path, *flags), run=c)
    assert e.value.code == 78 and len(c.calls) == 1 and not c.kubectl


def test_context_flag_must_match_the_asserted_context(tmp_path):
    c = Cluster(dl.Store([], []))
    assert dl.main(_args(tmp_path, "--dry-run", "--context", "ctx-b"), run=c) == 3
    assert not c.kubectl


@pytest.mark.parametrize("break_it", ["missing", "malformed", "bad_policy", "dup"])
def test_a_bad_index_exits_3_before_any_kubectl_call(tmp_path, capsys, break_it):
    for name in ("index.json", F_NB, F_ACT):
        shutil.copyfile(POLICIES / name, tmp_path / name)
    if break_it == "missing":
        (tmp_path / F_ACT).unlink()
    elif break_it == "malformed":
        (tmp_path / "index.json").write_bytes(b"{")
    elif break_it == "bad_policy":
        data = json.loads((tmp_path / F_ACT).read_text(encoding="utf-8"))
        data["policy"]["id"] = "nope"
        (tmp_path / F_ACT).write_bytes(json.dumps(data).encode("utf-8"))
    else:
        (tmp_path / "index.json").write_bytes(
            json.dumps({"policy_set": {"active": F_ACT, "no_body": F_NB, "files": [F_NB, F_ACT, F_ACT]}}).encode())
    c = Cluster(dl.Store([], []))
    assert dl.main(_args(tmp_path, "--dry-run", index=tmp_path / "index.json"), run=c) == 3
    assert not c.kubectl
    assert "REFUSED" in capsys.readouterr().err


# --- nothing runs this on its own -------------------------------------------

def test_nothing_that_runs_on_its_own_names_the_script():
    places = [REPO_ROOT / d for d in ("schema", "helm", "electric", ".github")]
    places.append(REPO_ROOT / "docker-compose.yml")
    assert (REPO_ROOT / "schema").is_dir()
    seen = 0
    for p in places:
        files = [p] if p.is_file() else (sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [])
        for f in files:
            seen += 1
            assert "declare_label_policies" not in f.read_bytes().decode("utf-8", "replace"), str(f)
    assert seen > 0


def test_docstring_names_the_order_the_refusals_and_that_it_never_guesses():
    doc = " ".join(SCRIPT.read_text(encoding="utf-8").split())
    for word in ("every tier", "before any activation", "policy_id_reused", "vocabulary_value_removed",
                 "supersedes_unknown", "no_body_id_changed", "migration_not_applied", "exit", "78",
                 "Never run by a migration or a helm hook", "refuses"):
        assert word in doc or word.lower() in doc.lower(), word


def test_the_script_and_its_tests_have_lf_line_endings():
    for f in (SCRIPT, Path(__file__)):
        assert b"\r" not in f.read_bytes()


# ---------------------------------------------------------------------------
# Postgres: the script's own SQL strings against the real chain
# ---------------------------------------------------------------------------

def _read_tag(tag: str) -> str:
    return lbv._tag(tag, "(" + dl.READ_SQL + ")")


def _parse(rows, tag) -> "dl.Store":
    return dl.parse_store(rows[tag][0][0])


def _first_declare():
    ps = base_ps()
    s = dl.Store([], [])
    return ps, dl.write_inner_sql(dl.make_plan(ps, s), s)


def _fails(script_body: str) -> str:
    proc = lbv._run_psql("\n".join(
        ["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, lbv._chain(), script_body, "ROLLBACK;", ""]))
    assert proc.returncode != 0, script_body
    return proc.stderr


@requires_pg
def test_pg_first_declare_then_a_replan_is_all_unchanged():
    ps, first = _first_declare()
    rows = lbv._run("\n".join([
        first, _read_tag("r"),
        lbv._tag("held", "(SELECT count(*) FROM label_policy_held)"),
        lbv._tag("active", "(SELECT count(*) FROM label_policy_held WHERE active)"),
        lbv._tag("activeid", "(SELECT policy_id FROM label_policy_held WHERE active)"),
        lbv._tag("lp", "(SELECT policy_id || '|' || coalesce(declaration::text, 'NULL') FROM label_policy)"),
    ]))
    assert rows["held"] == [["2"]] and rows["active"] == [["1"]] and rows["activeid"] == [[ACT]]
    assert rows["lp"] == [[NB + "|NULL"]]
    store = _parse(rows, "r")
    again = dl.make_plan(ps, store)
    assert verbs(again) == ["unchanged", "unchanged", "label_policy_unchanged"] and again.idle
    assert dl.plan_digest(again, ps, store) == dl.plan_digest(again, ps, _parse(rows, "r"))


@requires_pg
def test_pg_a_redeclare_keeps_the_old_row_and_moves_the_active_flag(tmp_path):
    ps, first = _first_declare()
    store1 = _parse(lbv._run("\n".join([first, _read_tag("r")])), "r")
    ps2 = variant(tmp_path, **_add_value())
    plan2 = dl.make_plan(ps2, store1)
    assert ("redeclare", ACT, "added=1") in plan2.actions
    rows = lbv._run("\n".join([
        first, dl.write_inner_sql(plan2, store1), _read_tag("r"),
        lbv._tag("n", "(SELECT count(*) FROM label_policy_held WHERE policy_id = %s)" % lbv._lit(ACT)),
        lbv._tag("act", "(SELECT to_char(declared_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS') "
                        "FROM label_policy_held WHERE active)"),
        lbv._tag("cnt", "(SELECT count(*) FROM label_policy_held WHERE active)"),
    ]))
    assert rows["n"] == [["2"]] and rows["cnt"] == [["1"]] and rows["act"] == [["2026-12-03T05:00:00"]]
    store2 = _parse(rows, "r")
    assert [r["active"] for r in store2.held if r["policy_id"] == ACT] == [False, True]
    assert dl.make_plan(ps2, store2).idle


@requires_pg
def test_pg_the_recheck_raises_when_a_row_appeared_since_the_plan(tmp_path):
    ps, first = _first_declare()
    store1 = _parse(lbv._run("\n".join([first, _read_tag("r")])), "r")
    plan2 = dl.make_plan(variant(tmp_path, **_add_value()), store1)
    sneaked = lbv._held(lbv.NATION_ONLY_P2)
    err = _fails("\n".join([first, sneaked, dl.write_inner_sql(plan2, store1)]))
    assert "changed since the plan" in err
    # And with the label_policy row changed since the plan.
    err = _fails("\n".join([first, "UPDATE label_policy SET policy_id = 'urn:oid:1.3.6.1.4.1.32473.7';",
                            dl.write_inner_sql(plan2, store1)]))
    assert "changed since the plan" in err


@requires_pg
def test_pg_the_active_flag_moves_from_another_row_in_one_step():
    ps, first = _first_declare()
    store1 = _parse(lbv._run("\n".join([first, "UPDATE label_policy_held SET active = false WHERE active;",
                                        "UPDATE label_policy_held SET active = true WHERE policy_id = %s;"
                                        % lbv._lit(NB), _read_tag("r")])), "r")
    plan = dl.make_plan(ps, store1)
    assert verbs(plan) == ["unchanged", "unchanged", "label_policy_unchanged", "activate"]
    rows = lbv._run("\n".join([
        first, "UPDATE label_policy_held SET active = false WHERE active;",
        "UPDATE label_policy_held SET active = true WHERE policy_id = %s;" % lbv._lit(NB),
        dl.write_inner_sql(plan, store1), _read_tag("r")]))
    assert dl.make_plan(ps, _parse(rows, "r")).idle


# ---------------------------------------------------------------------------
# The activate step restamps declarations (migration 20261213000000)
# ---------------------------------------------------------------------------

def test_the_restamp_is_in_the_activation_transaction_after_the_active_flag_moves():
    ps = base_ps()
    s = dl.Store([], [])
    sql = dl.write_sql(dl.make_plan(ps, s), s)
    restamp = "UPDATE asset_declaration SET updated_at = updated_at RETURNING 1"
    assert sql.count(restamp) == 1
    assert sql.index("SET active = true") < sql.index("DO $act$") < sql.index(restamp) < sql.index("\nCOMMIT;")
    assert "asset_correlation" not in sql        # correlations follow through the store's trigger


def test_no_activation_means_no_restamp():
    ps = base_ps()
    s = store_of(ps)
    plan = dl.make_plan(ps, s)
    assert plan.idle
    sql = dl.write_sql(plan, s)
    assert "asset_declaration" not in sql and "restamped" not in sql


def test_the_activate_step_prints_the_count_and_nothing_of_a_label(tmp_path, capsys):
    ps = base_ps()
    c = Cluster(dl.Store([], []), after=store_of(ps))
    d, _ = _digest_of_run(tmp_path, c, capsys)
    real = c.__call__

    def run(argv, **kw):
        if argv[0] != "bash" and argv[-1].startswith("BEGIN;"):
            real(argv, **kw)
            return _cp("2\nrestamped\t2\n")
        return real(argv, **kw)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=run) == 0
    out = capsys.readouterr().out
    assert "restamped\t2\tdeclaration rows" in out
    for v in VOCAB_VALUES + ("lk1:", "lk2:", "refused:", "data_rights_holder"):
        assert v not in out, v


def test_the_count_says_so_when_psql_did_not_return_it(tmp_path, capsys):
    c = Cluster(dl.Store([], []), after=store_of(base_ps()))
    d, _ = _digest_of_run(tmp_path, c, capsys)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=c) == 0
    assert "restamped\tnot reported\tdeclaration rows" in capsys.readouterr().out


@requires_pg
def test_pg_activation_restamps_every_declaration_and_correlation_in_the_same_transaction():
    ps, first = _first_declare()
    drop_to_nb = ["UPDATE label_policy_held SET active = false WHERE active;",
                  "UPDATE label_policy_held SET active = true WHERE policy_id = %s;" % lbv._lit(NB)]
    decl = ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, declared_by, "
            "declared_at, source, edge_id, owning_tier, dims) VALUES ('1010', 'u', 'ATL', '{}', 'example', now(), "
            "'declare', 'e1', 'edge', NULL);")
    corr = ("INSERT INTO asset_correlation (serial, asset_id, edge_id, originator_nation, releasable_to, declared_by, "
            "declared_at, source) VALUES ('s1', '1010', 'e1', 'ATL', '{}', 'example', now(), 'declare');")
    under = ("SELECT 'under', (SELECT count(*) FROM asset_declaration WHERE label_declared_under = %s), "
             "(SELECT count(*) FROM asset_correlation WHERE label_declared_under = %s), "
             "(SELECT count(*) FROM asset_declaration WHERE label_declared_under = %s), "
             "(SELECT count(*) FROM asset_correlation WHERE label_declared_under = %s);"
             % tuple(lbv._lit(x) for x in (NB, NB, ACT, ACT)))
    prep = [first] + drop_to_nb + [decl, corr]
    store1 = _parse(lbv._run("\n".join(prep + [_read_tag("r")])), "r")
    plan = dl.make_plan(ps, store1)
    assert plan.activate
    rows = lbv._run("\n".join(prep + [
        # stamped under the nation-only policy before the activation
        "SELECT 'nb', (SELECT label_declared_under FROM asset_declaration), (SELECT label_declared_under FROM asset_correlation);",
        dl.write_inner_sql(plan, store1), under,
        "SELECT 'keys', (SELECT label_key = 'refused:dimension_missing' FROM asset_declaration), "
        "(SELECT label_key = 'refused:dimension_missing' FROM asset_correlation);"]))
    assert rows["nb"] == [[NB, NB]]
    assert rows["under"] == [["0", "0", "1", "1"]]
    assert rows["keys"] == [["t", "t"]]


# ---------------------------------------------------------------------------
# The activate step also restamps asset_registry (migration 20261214000000)
# ---------------------------------------------------------------------------

def test_the_registry_restamp_follows_the_declaration_restamp_in_the_activation_transaction():
    ps = base_ps()
    s = dl.Store([], [])
    sql = dl.write_sql(dl.make_plan(ps, s), s)
    decl = "UPDATE asset_declaration SET updated_at = updated_at RETURNING 1"
    reg = "UPDATE asset_registry SET asset_id = asset_id RETURNING 1"
    assert sql.count(reg) == 1
    assert sql.index("SET active = true") < sql.index(decl) < sql.index(reg) < sql.index("\nCOMMIT;")


def test_no_activation_means_no_registry_restamp():
    ps = base_ps()
    s = store_of(ps)
    plan = dl.make_plan(ps, s)
    assert plan.idle
    assert "asset_registry" not in dl.write_sql(plan, s)


def test_the_registry_count_is_printed_as_a_second_line_and_nothing_of_a_label(tmp_path, capsys):
    ps = base_ps()
    c = Cluster(dl.Store([], []), after=store_of(ps))
    d, _ = _digest_of_run(tmp_path, c, capsys)
    real = c.__call__

    def run(argv, **kw):
        if argv[0] != "bash" and argv[-1].startswith("BEGIN;"):
            real(argv, **kw)
            return _cp("2\nrestamped\t2\nrestamped_registry\t7\n")
        return real(argv, **kw)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=run) == 0
    out = capsys.readouterr().out
    assert "restamped\t2\tdeclaration rows\nrestamped\t7\tasset_registry rows\n" in out
    for v in VOCAB_VALUES + ("lk1:", "lk2:", "refused:", "data_rights_holder"):
        assert v not in out, v


def test_the_registry_count_says_so_when_psql_did_not_return_it(tmp_path, capsys):
    c = Cluster(dl.Store([], []), after=store_of(base_ps()))
    d, _ = _digest_of_run(tmp_path, c, capsys)
    assert dl.main(_args(tmp_path, "--write", "--expect", d), run=c) == 0
    assert "restamped\tnot reported\tasset_registry rows" in capsys.readouterr().out


@requires_pg
def test_pg_activation_restamps_every_registry_row_including_one_with_no_declaration():
    ps, first = _first_declare()
    drop_to_nb = ["UPDATE label_policy_held SET active = false WHERE active;",
                  "UPDATE label_policy_held SET active = true WHERE policy_id = %s;" % lbv._lit(NB)]
    decl = ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, declared_by, "
            "declared_at, source, edge_id, owning_tier, dims) VALUES ('1010', 'u', 'ATL', '{}', 'example', now(), "
            "'declare', 'e1', 'edge', NULL);")
    # Registry rows stored with the stamp off, so they carry no label until the
    # activation restamps them: one with a declaration, one without.
    regs = ["ALTER TABLE asset_registry DISABLE TRIGGER trg_label_stamp_registry;",
            "INSERT INTO asset_registry (asset_id, edge_id, region_id, assignment_source) "
            "VALUES ('1010', 'e1', 'R1', 'static'), ('nodecl', 'e1', 'R1', 'static');",
            "ALTER TABLE asset_registry ENABLE TRIGGER trg_label_stamp_registry;"]
    shown = ("SELECT 'reg', asset_id, coalesce(label_key, '<none>'), coalesce(label_declared_under, '<none>') "
             "FROM asset_registry ORDER BY asset_id;")
    prep = [first] + drop_to_nb + [decl] + regs
    store1 = _parse(lbv._run("\n".join(prep + [_read_tag("r")])), "r")
    plan = dl.make_plan(ps, store1)
    assert plan.activate
    rows = lbv._run("\n".join(prep + [
        shown, dl.write_inner_sql(plan, store1), "SELECT 'regafter', asset_id, label_key, label_declared_under "
        "FROM asset_registry ORDER BY asset_id;"]))
    assert rows["reg"] == [["1010", "<none>", "<none>"], ["nodecl", "<none>", "<none>"]]
    after = {r[0]: r[1:] for r in rows["regafter"]}
    assert after["nodecl"][0] == "refused:no_label_record"
    assert after["1010"][0] == "refused:dimension_missing" and after["1010"][1] == ACT
