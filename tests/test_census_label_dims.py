"""
scripts/census_label_dims.py: the census of declarations that state no value for
a dimension the policy declares (DRAFT-SPEC-label-dims-site-and-census, Part A).
The checks of A7: 1 to 6 offline with the store and kubectl faked; 7 and 8
against postgres when OPENDDIL_TEST_PG_DSN is set (skipped otherwise, exactly as
tests/test_label_body_verify_sql.py skips; CI fails the job on any skip).

Fixtures use invented values only: nations ATL, BDR, CRD; holders H1, H2;
policy ids urn:oid:1.3.6.1.4.1.32473.N.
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
SCRIPT = REPO_ROOT / "scripts" / "census_label_dims.py"
POLICIES = TESTS / "policies"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cd = _load("census_label_dims_offline", SCRIPT)
lbv = _load("label_body_verify_helpers_census", TESTS / "test_label_body_verify_sql.py")
requires_pg = lbv.requires_pg

# Values that must never reach the output (every nation and holder used below).
SECRET_VALUES = ("ATL", "BDR", "CRD", "H1", "H2", "H9", "L1", "L2", "L9")


def _cp(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


# --- policy files -------------------------------------------------------------

def _policy_file(tmp_path: Path, extra_dims: list | None = None, name: str = "policy.json") -> Path:
    data = json.loads((POLICIES / "policy-first-dimension.json").read_text(encoding="utf-8"))
    data["policy"]["dimensions"] += extra_dims or []
    p = tmp_path / name
    p.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    return p


CLEARANCE = {"name": "clearance", "type": "hierarchical", "author": False,
             "vocabulary": ["L1", "L2"], "owner": "rights-steward", "widen_roles": []}


@pytest.fixture
def pol(tmp_path):
    return _policy_file(tmp_path)


@pytest.fixture
def pol2(tmp_path):
    return _policy_file(tmp_path, [CLEARANCE], "policy2.json")


@pytest.fixture
def pol_nation_only():
    return POLICIES / "policy-nation-only.json"


# --- the fake store and cluster -----------------------------------------------

def dep(name, containers):
    return {"metadata": {"name": name}, "spec": {"template": {"spec": {"containers": containers}}}}


def pod(dep_name, phase="Running"):
    return {"metadata": {"name": f"{dep_name}-abc12-xyz",
                         "ownerReferences": [{"kind": "ReplicaSet", "name": f"{dep_name}-abc12"}]},
            "status": {"phase": phase}}


URN_A = "urn:oid:1.3.6.1.4.1.32473.7"
URN_EX = "urn:oid:1.3.6.1.4.1.32473.8"
URN_FILE = "urn:oid:1.3.6.1.4.1.32473.9"
RULES = {"overrides": {URN_A: "ATL", URN_EX: "exempt"}, "rules": [{"name": "r", "match": {}, "nation": "BDR"}]}
FILE_DOC = {"default_originator_nation": "ATL",
            "assets": {URN_FILE: {"originator_nation": "ATL", "releasable_to": [],
                                  "declared_by": "owner-1", "declared_at": "2026-01-01T00:00:00Z"}}}
SIM_CFG = {"parts_availability": {"sites": {"site-a": {"nation": "CRD"}}}}


def ingest_dep(rules=RULES, value_from=False):
    env = [{"name": "OPENDDIL_EDGE_ID", "value": "edge-1"}]
    env.append({"name": "DIS_NATION_RULES", "valueFrom": {"configMapKeyRef": {"name": "x", "key": "y"}}}
               if value_from else {"name": "DIS_NATION_RULES", "value": json.dumps(rules)})
    return dep("ingest", [{"name": "sidecar", "env": env}])


MAPPER_DEP = dep("mapper", [{"name": "m", "volumeMounts": [{"mountPath": "/ontology"}]}])
SIM_DEP = dep("sim", [{"name": "s", "env": [
    {"name": "LOGISTICS_SIM_CONFIG_PATH", "value": "/cfg/sim.yaml"},
    {"name": "LOGISTICS_SIM_RELEASABILITY_EDGE_DEFAULTS", "value": "edge-1=ATL"},
    {"name": "LOGISTICS_SIM_SITE_NATION", "value": "BDR"}]}])
ALL_DEPS = [ingest_dep(), MAPPER_DEP, SIM_DEP]
FILES = {"/ontology/releasability.yaml": json.dumps(FILE_DOC), "/cfg/sim.yaml": json.dumps(SIM_CFG)}


def asset(id_, dims=None, by="owner-1", at="2026-02-01 00:00:00+00"):
    return ["asset", id_, "", "", by, at, "" if dims is None else json.dumps(dims), ""]


def site(id_, dims=None, kind="site", status="active", by="owner-2", at="2026-03-01 00:00:00+00",
         records="entity"):
    return ["site", id_, kind, status, by, at, "" if dims is None else json.dumps(dims), records]


class Fake:
    """kubectl and bash, faked. `rows` are census rows; `site_table` says whether
    site_declaration exists and `site_cols` its columns."""

    def __init__(self, rows=(), deployments=(), files=None, site_table=False, site_dims_col=True,
                 asset_dims_col=True, records_col=True, drift=0, guard_rc=0, fail=None, psql_out=None,
                 nb_tables=None, nb_policy=None, nb_policy_table=None, region_cols=None,
                 registry=(), telemetry=(), cm=(), no_universe_table=None, held=None):
        # nb_tables: {table: {"label": bool, "rows": n, "no_body": n, "body": n}}; absent = no such table
        self.nb_tables = dict(nb_tables or {})
        self.nb_policy = nb_policy
        self.nb_policy_table = (nb_policy is not None) if nb_policy_table is None else nb_policy_table
        self.nb_sql: list[str] = []
        # the asset universe: registry is [(asset_id, edge_id) or (asset_id, edge_id, observed_edge_id)]; telemetry and cm are [asset_id];
        # no_universe_table names a table that is missing (the read fails, as psql would)
        self.universe = {"asset_registry": [(r[0], r[1], r[2] if len(r) > 2 else "") for r in registry],
                         "telemetry_latest_state": [(a, "", "") for a in telemetry],
                         "asset_cm_state": [(a, "", "") for a in cm]}
        self.no_universe_table = no_universe_table
        # held: None = no label_policy_held table; else [(policy_id, active, declaration text)], newest rows
        self.held = None if held is None else list(held)
        self.held_sql: list[str] = []
        self.universe_sql: list[str] = []
        # region_cols: {table: [columns]}; default, every region table has label_key and label
        self.region_cols = {t: ['label_key', 'label'] for t in cd.REGION_TABLES} if region_cols is None \
            else dict(region_cols)
        self.region_sql: list[str] = []
        self.rows, self.deployments = list(rows), list(deployments)
        self.files = dict(FILES if files is None else files)
        self.site_table, self.site_dims_col, self.asset_dims_col = site_table, site_dims_col, asset_dims_col
        self.records_col = records_col
        self.drift, self.guard_rc, self.fail, self.psql_out = drift, guard_rc, fail, psql_out
        self.calls: list[list[str]] = []
        self.counts_seen: dict[str, int] = {}

    def __call__(self, argv, **kw):
        self.calls.append(list(argv))
        if argv[0] == "bash":
            return _cp("cluster: ctx-a (asserted)\n", self.guard_rc, "")
        assert argv[:5] == ["kubectl", "--context", "ctx-a", "-n", "ns-a"], argv
        verb = argv[5]
        if self.fail == verb + ":" + argv[6]:
            return _cp("", 1, "boom")
        if verb == "get":
            if argv[6] == "deployments":
                return _cp(json.dumps({"items": self.deployments}))
            names = {d["metadata"]["name"] for d in self.deployments}
            return _cp(json.dumps({"items": [pod(n) for n in sorted(names)]}))
        if "cat" in argv:
            path = argv[-1]
            if self.fail == "cat" or path not in self.files:
                return _cp("", 1, "no such file")
            return _cp(self.files[path])
        return self._psql(argv[-1])

    def _nb(self, sql):
        if "'nb_tbl'" in sql:
            lines = [f"nb_tbl\t{t}\t{'true' if t in self.nb_tables else 'false'}\t\t"
                     for t in cd.LABELLED_TABLES]
            lines += [f"nb_col\t{t}\tlabel\t\t" for t, v in self.nb_tables.items() if v.get("label")]
            lines.append(f"nb_pol_tbl\t\t{'true' if self.nb_policy_table else 'false'}\t\t")
            return _cp("\n".join(lines + ["end\t\t\t\t"]) + "\n")
        lines = []
        for t, v in self.nb_tables.items():
            assert f"'{t}'" in sql, t
            if v.get("label"):
                body = str(v.get("body", 0)) if self.nb_policy_table else ""
                lines.append(f"nb_cnt\t{t}\t{v['rows']}\t{v['no_body']}\t{body}")
            else:
                lines.append(f"nb_cnt\t{t}\t{v['rows']}\t\t")
        if self.nb_policy_table and self.nb_policy is not None:
            lines.append(f"nb_pol\t{self.nb_policy}\t\t\t")
        return _cp("\n".join(lines + ["end\t\t\t\t"]) + "\n")

    def _psql(self, sql):
        if self.fail == "psql":
            return _cp("", 1, "psql boom")
        if self.psql_out is not None:
            return _cp(self.psql_out)
        if "'held_tbl'" in sql or "'held'" in sql:
            self.held_sql.append(sql)
            if "'held_tbl'" in sql:
                return _cp(f"held_tbl\t{'true' if self.held is not None else 'false'}\t\t\nend\t\t\t\n")
            lines = [f"held\t{i}\t{'true' if a else 'false'}\t{d}" for i, a, d in self.held]
            return _cp("\n".join(lines + ["end\t\t\t"]) + "\n")
        if "'rg_col'" in sql:
            self.region_sql.append(sql)
            if self.fail == "region":
                return _cp("", 1, "region boom")
            lines = [f"rg_col\t{t}\t{c}" for t, cs in self.region_cols.items() for c in cs]
            return _cp("\n".join(lines + ["end\t\t"]) + "\n")
        if "'uni'" in sql:
            self.universe_sql.append(sql)
            table = re.search(r"FROM (\w+)", sql).group(1)
            if table == self.no_universe_table:
                return _cp("", 1, f'ERROR: relation "{table}" does not exist')
            lines = [f"uni\t{a}\t{e}\t{o}" for a, e, o in self.universe[table]]
            return _cp("\n".join(lines + ["end\t\t\t"]) + "\n")
        if "'nb_tbl'" in sql or "'nb_cnt'" in sql or "'nb_pol'" in sql:
            self.nb_sql.append(sql)
            return self._nb(sql)
        if "information_schema.columns" in sql:
            lines = [f"tbl\tasset_declaration\ttrue", f"tbl\tsite_declaration\t{'true' if self.site_table else 'false'}"]
            for c in ("asset_id", "declared_by", "declared_at") + (("dims",) if self.asset_dims_col else ()):
                lines.append(f"col\tasset_declaration\t{c}")
            if self.site_table:
                for c in ("declaration_id", "kind", "status", "declared_by", "declared_at") + \
                        (("dims",) if self.site_dims_col else ()) + (("records",) if self.records_col else ()):
                    lines.append(f"col\tsite_declaration\t{c}")
            return _cp("\n".join(lines + ["end\t\t"]) + "\n")
        if "'count'" in sql:
            table = re.search(r"FROM (\w+)", sql).group(1)
            n = {"asset_declaration": sum(1 for r in self.rows if r[0] == "asset"),
                 "site_declaration": sum(1 for r in self.rows if r[0] == "site")}[table]
            seen = self.counts_seen.get(table, 0)
            self.counts_seen[table] = seen + 1
            return _cp(f"count\t{n + (self.drift if seen else 0)}\t\nend\t\t\n")
        assert "'asset'" in sql, sql
        return _cp("".join("\t".join(r) + "\n" for r in self.rows) + "end" + "\t" * 7 + "\n")


ARGS = ["-n", "ns-a", "--pod", "pod-0"]


def _helm(tmp_path):
    g = tmp_path / "helm" / "scripts" / "lib"
    g.mkdir(parents=True, exist_ok=True)
    (g / "require-cluster.sh").write_text("echo 'cluster: ctx-a (asserted)'\n", encoding="utf-8")
    return tmp_path / "helm"


def go(tmp_path, policy, fake, *flags, capsys=None):
    """Run main. Returns (exit code, out dir, stdout, stderr)."""
    out = tmp_path / "out"
    code = cd.main(["--policy", str(policy), "--helm-dir", str(_helm(tmp_path)), *ARGS,
                    "--out", str(out), *flags], run=fake)
    cap = capsys.readouterr() if capsys else None
    return code, out, (cap.out if cap else ""), (cap.err if cap else "")


def listed(stdout):
    """(source, id, dimension, verdict) of each listed line."""
    rows = []
    for line in stdout.splitlines():
        f = line.split("\t")
        if len(f) == 6:
            rows.append(tuple(f[:4]))
    return rows


def result_json(out):
    return json.loads((out / "census.json").read_text(encoding="utf-8"))


# --- A7.1: one fixture per source, none stating the dimension ------------------

def test_every_source_is_listed_under_its_own_id_when_none_states_the_dimension(tmp_path, pol, capsys):
    fake = Fake([asset("A1"), site("sd:edge:1", {"data_rights_holder": ["H1"]})], ALL_DEPS, site_table=True)
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    d = "data_rights_holder"
    assert code == 1
    assert sorted(listed(so)) == sorted([
        ("asset_declaration", "A1", d, "no_value"),
        ("site_declaration", "sd:edge:1", d, "cannot_state"),
        ("file_assets_row", URN_FILE, d, "cannot_state"),
        ("file_default", "file-default", d, "cannot_state"),
        ("sidecar", f"edge-1/override/{URN_A}", d, "cannot_state"),
        ("sidecar", "edge-1/rule/0", d, "cannot_state"),
        ("sim_defaults", "edge:edge-1", d, "cannot_state"),
        ("sim_defaults", "site:site-a", d, "cannot_state"),
    ])
    r = result_json(out)
    assert {s: v["state"] for s, v in r["sources"].items()} == {s: "read" for s in cd.SOURCES}
    assert r["not_stated"] and len(r["not_stated"]) == 8


# --- a file assets row covered by the asset's own declaration; sim site rows ----

FILE_ROW_ONLY = {"/ontology/releasability.yaml": json.dumps({"assets": FILE_DOC["assets"]})}
HOLDER = "data_rights_holder"


def _file_row_run(tmp_path, pol, capsys, rows):
    fake = Fake(rows, [MAPPER_DEP], files=FILE_ROW_ONLY)
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    return code, out, listed(so)


def test_a_file_row_is_covered_when_its_asset_declaration_states_the_dimension(tmp_path, pol, capsys):
    code, out, got = _file_row_run(tmp_path, pol, capsys, [asset(URN_FILE, {HOLDER: ["H1"]})])
    assert got == [("file_assets_row", URN_FILE, HOLDER, "covered_by_declaration")]
    assert code == 0
    r = result_json(out)
    assert r["counts_by_verdict"] == {"covered_by_declaration": 1, "stated": 1}
    assert r["sources"]["file_assets_row"]["verdicts"] == {"covered_by_declaration": 1}
    assert [j["verdict"] for j in r["not_stated"]] == ["covered_by_declaration"]  # listed, never hidden


def test_a_declaration_with_no_value_does_not_cover_the_file_row(tmp_path, pol, capsys):
    code, _, got = _file_row_run(tmp_path, pol, capsys, [asset(URN_FILE)])
    assert code == 1
    assert sorted(got) == [("asset_declaration", URN_FILE, HOLDER, "no_value"),
                           ("file_assets_row", URN_FILE, HOLDER, "cannot_state")]


def test_a_declaration_out_of_vocabulary_does_not_cover_the_file_row(tmp_path, pol, capsys):
    code, _, got = _file_row_run(tmp_path, pol, capsys, [asset(URN_FILE, {HOLDER: ["H9"]})])
    assert code == 1
    assert ("file_assets_row", URN_FILE, HOLDER, "cannot_state") in got
    assert ("asset_declaration", URN_FILE, HOLDER, "out_of_vocabulary") in got


def test_a_declaration_for_another_asset_does_not_cover_the_file_row(tmp_path, pol, capsys):
    code, _, got = _file_row_run(tmp_path, pol, capsys, [asset(URN_A, {HOLDER: ["H1"]})])
    assert code == 1
    assert got == [("file_assets_row", URN_FILE, HOLDER, "cannot_state")]


def test_a_file_row_is_covered_per_dimension(tmp_path, pol2, capsys):
    fake = Fake([asset(URN_FILE, {HOLDER: ["H1"]})], [MAPPER_DEP], files=FILE_ROW_ONLY)
    code, _, so, _ = go(tmp_path, pol2, fake, capsys=capsys)
    assert code == 1
    assert ("file_assets_row", URN_FILE, HOLDER, "covered_by_declaration") in listed(so)
    assert ("file_assets_row", URN_FILE, "clearance", "cannot_state") in listed(so)


def _sim_run(tmp_path, pol, capsys, *flags):
    fake = Fake([asset("A1")], [ingest_dep(), SIM_DEP])
    code, _, so, _ = go(tmp_path, pol, fake, *flags, capsys=capsys)
    return code, {(s, i): v for s, i, _, v in listed(so) if s == "sim_defaults"}


def test_a_sim_site_row_is_accepted_when_parts_availability_is_listed_and_the_edge_default_is_not(tmp_path, pol, capsys):
    lst = _accepted(tmp_path, ["parts_availability"])
    code, got = _sim_run(tmp_path, pol, capsys, "--accepted-list", str(lst))
    assert got == {("sim_defaults", "site:site-a"): "dims_not_carried_accepted",
                   ("sim_defaults", "edge:edge-1"): "cannot_state"}
    assert code == 1


def test_a_sim_site_row_stays_cannot_state_when_parts_availability_is_not_listed(tmp_path, pol, capsys):
    lst = _accepted(tmp_path, ["asset_logistics_status"])
    code, got = _sim_run(tmp_path, pol, capsys, "--accepted-list", str(lst))
    assert code == 1
    assert got[("sim_defaults", "site:site-a")] == "cannot_state"


# A sim site row with no accepted list stays cannot_state: asserted by A7.1 above.


def test_owner_and_date_are_printed_where_the_source_has_them(tmp_path, pol, capsys):
    fake = Fake([asset("A1")], ALL_DEPS)
    _, _, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    lines = {tuple(l.split("\t")[:2]): l.split("\t")[4:] for l in so.splitlines() if l.count("\t") == 5}
    assert lines[("asset_declaration", "A1")] == ["owner-1", "2026-02-01 00:00:00+00"]
    assert lines[("file_assets_row", URN_FILE)] == ["owner-1", "2026-01-01T00:00:00Z"]
    assert lines[("file_default", "file-default")] == ["-", "-"]


def test_a_tier_without_a_source_says_not_at_this_tier_from_the_deployments(tmp_path, pol, capsys):
    fake = Fake([asset("A1")], [ingest_dep()], site_table=False)
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    st = {s: v["state"] for s, v in result_json(out)["sources"].items()}
    assert st == {"asset_declaration": "read", "site_declaration": "absent table",
                  "file_assets_row": "not at this tier", "file_default": "not at this tier",
                  "sidecar": "read", "sim_defaults": "not at this tier"}
    assert not any(c for c in fake.calls if "cat" in c)


def test_a_source_a_deployment_holds_but_cannot_be_read_is_a_refusal_not_not_at_this_tier(tmp_path, pol, capsys):
    fake = Fake([asset("A1")], [MAPPER_DEP], files={})
    code, out, _, err = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 3 and "REFUSED" in err and "releasability" in err
    assert not out.exists()


# --- A7.2: [] is stated; absent and NULL are no_value ---------------------------

def _dim(pol_path, name="data_rights_holder"):
    policy, _ = cd.lpf.load_policy_file(pol_path)
    return next(d for d in policy.declaration.dimensions if d.name == name)


def test_empty_list_is_stated_and_absent_or_null_is_no_value(pol):
    d = _dim(pol)
    assert cd.judge_dimension(d, {"data_rights_holder": []}) == "stated"
    assert cd.judge_dimension(d, {"data_rights_holder": ["H1", "H2"]}) == "stated"
    assert cd.judge_dimension(d, {}) == "no_value"
    assert cd.judge_dimension(d, None) == "no_value"
    assert cd.judge_dimension(d, {"data_rights_holder": None}) == "no_value"


def test_a_run_with_every_declaration_stated_exits_0(tmp_path, pol, capsys):
    fake = Fake([asset("A1", {"data_rights_holder": []}), asset("A2", {"data_rights_holder": ["H1"]})])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 0 and listed(so) == []
    assert result_json(out)["not_stated"] == []


def test_a_null_dims_and_an_absent_key_are_listed_as_no_value(tmp_path, pol2, capsys):
    fake = Fake([asset("A1"), asset("A2", {"clearance": "L1"}), asset("A3", {})])
    code, _, so, _ = go(tmp_path, pol2, fake, capsys=capsys)
    got = set(listed(so))
    assert code == 1
    assert ("asset_declaration", "A1", "data_rights_holder", "no_value") in got
    assert ("asset_declaration", "A1", "clearance", "no_value") in got
    assert ("asset_declaration", "A2", "data_rights_holder", "no_value") in got
    assert ("asset_declaration", "A2", "clearance", "no_value") not in got
    assert ("asset_declaration", "A3", "clearance", "no_value") in got


# --- A7.3: out of vocabulary, wrong shape, undeclared key -----------------------

def test_out_of_vocabulary_malformed_and_undeclared_key_each_have_their_own_verdict(tmp_path, pol2, capsys):
    ok_c = {"clearance": "L1"}
    fake = Fake([
        asset("oov", {"data_rights_holder": ["H9"], **ok_c}),
        asset("shape", {"data_rights_holder": "H1", **ok_c}),
        asset("shape_h", {"data_rights_holder": [], "clearance": ["L1"]}),
        asset("oov_h", {"data_rights_holder": [], "clearance": "L9"}),
        asset("undecl", {"data_rights_holder": [], "colour": ["x"], **ok_c}),
        asset("nation_in_dims", {"data_rights_holder": [], "nation": {"author": "x"}, **ok_c}),
        asset("good", {"data_rights_holder": ["H2"], **ok_c}),
    ])
    code, out, so, _ = go(tmp_path, pol2, fake, capsys=capsys)
    assert code == 1
    assert sorted(listed(so)) == sorted([
        ("asset_declaration", "oov", "data_rights_holder", "out_of_vocabulary"),
        ("asset_declaration", "shape", "data_rights_holder", "malformed"),
        ("asset_declaration", "shape_h", "clearance", "malformed"),
        ("asset_declaration", "oov_h", "clearance", "out_of_vocabulary"),
        ("asset_declaration", "undecl", "colour", "undeclared_key"),
        ("asset_declaration", "nation_in_dims", "nation", "undeclared_key"),
    ])
    assert result_json(out)["counts_by_verdict"]["undeclared_key"] == 2


def test_a_nation_only_policy_has_nothing_to_check_but_undeclared_keys_still_count(tmp_path, pol_nation_only, capsys):
    ok = Fake([asset("A1"), asset("A2", {})], ALL_DEPS)
    code, out, so, _ = go(tmp_path, pol_nation_only, ok, capsys=capsys)
    assert code == 0 and "nothing to check" in so and listed(so) == []
    assert (out / "census.json").exists() and (out / "census.md").exists()
    assert result_json(out)["dimensions_checked"] == []
    bad = Fake([asset("A1", {"colour": ["x"]})])
    code, _, so, _ = go(tmp_path / "again", pol_nation_only, bad, capsys=capsys) if (tmp_path / "again").mkdir() is None else (0,)
    assert code == 1
    assert listed(so) == [("asset_declaration", "A1", "colour", "undeclared_key")]


# --- a key a held, not-active policy declares is waiting for activation -------------

HELD_ID = "urn:oid:1.3.6.1.4.1.32473.9"
HELD_DIM = {"name": "data_rights_holder", "type": "restrictive", "vocabulary": ["H1", "H2"],
            "owner": "rights-steward", "has_author": False}


def _held_decl(pid=HELD_ID, dims=(HELD_DIM,)):
    return json.dumps({"policy_id": pid, "dimensions": list(dims)})


def _held_run(tmp_path, capsys, rows, held, policy="nation", *flags):
    p = POLICIES / "policy-nation-only.json"
    fake = Fake(rows, ALL_DEPS, held=held)
    return fake, *go(tmp_path, p, fake, *flags, capsys=capsys)


def test_a_held_not_active_policy_declaring_the_key_makes_it_awaiting_and_exits_0(tmp_path, capsys):
    fake, code, out, so, _ = _held_run(tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})],
                                       [(HELD_ID, False, _held_decl())], "nation", "--before-activation")
    assert code == 0
    assert "summary\tawaiting\t1\tphase=before_activation" in so.splitlines()
    assert "still waiting after activation" not in so
    assert result_json(out)["phase"] == "before_activation" and result_json(out)["awaiting_count"] == 1
    assert listed(so) == [("asset_declaration", "A1", "data_rights_holder", "declared_awaiting_activation")]
    r = result_json(out)
    assert r["held_awaiting_policy_ids"] == [HELD_ID]
    assert r["counts_by_verdict"] == {"declared_awaiting_activation": 1}
    assert "declared_awaiting_activation" in (out / "census.md").read_text(encoding="utf-8")


def test_a_waiting_key_without_the_flag_is_a_failure_after_activation(tmp_path, capsys):
    _, code, out, so, _ = _held_run(tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})],
                                    [(HELD_ID, False, _held_decl())])
    assert code == 1
    assert listed(so) == [("asset_declaration", "A1", "data_rights_holder", "declared_awaiting_activation")]
    assert "summary\tawaiting\t1\tphase=after_activation" in so.splitlines()
    assert f"still waiting after activation: 1 key(s); held policy ids: {HELD_ID}" in so.splitlines()
    assert result_json(out)["phase"] == "after_activation"


def test_the_flag_with_no_waiting_key_says_zero(tmp_path, capsys):
    _, code, out, so, _ = _held_run(tmp_path, capsys, [asset("A1")], [(HELD_ID, False, _held_decl())],
                                    "nation", "--before-activation")
    assert code == 0
    assert "summary\tawaiting\t0\tphase=before_activation" in so.splitlines()


def test_the_flag_with_a_waiting_key_and_another_gap_still_exits_1_and_lists_both(tmp_path, capsys):
    _, code, out, so, _ = _held_run(
        tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]}), asset("A2", {"colour": ["x"]})],
        [(HELD_ID, False, _held_decl())], "nation", "--before-activation")
    assert code == 1
    assert listed(so) == [("asset_declaration", "A1", "data_rights_holder", "declared_awaiting_activation"),
                          ("asset_declaration", "A2", "colour", "undeclared_key")]
    assert "summary\tawaiting\t1\tphase=before_activation" in so.splitlines()
    assert "still waiting after activation" not in so
    assert result_json(out)["awaiting_count"] == 1


HELD_ID2 = "urn:oid:1.3.6.1.4.1.32473.8"
OWN_ID = "urn:oid:1.3.6.1.4.1.32473.1"


@pytest.mark.parametrize("flags", [(), ("--before-activation",)])
def test_two_held_policies_stop_the_run_and_name_both(tmp_path, capsys, flags):
    _, code, out, so, err = _held_run(
        tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})],
        [(HELD_ID, False, _held_decl()), (HELD_ID2, False, _held_decl(HELD_ID2, (HELD_DIM,)))],
        "nation", *flags)
    assert code == 3 and not out.exists()
    assert f"held_policies_several: {HELD_ID2},{HELD_ID}" in err
    assert "rights-steward" not in so + err and "H2" not in so + err


def test_one_held_id_plus_the_policy_files_own_id_is_not_several(tmp_path, capsys):
    _, code, out, so, err = _held_run(
        tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})],
        [(HELD_ID, False, _held_decl()), (OWN_ID, False, _held_decl(OWN_ID))], "nation", "--before-activation")
    assert code == 0, err
    assert result_json(out)["held_awaiting_policy_ids"] == [HELD_ID]


def test_the_active_row_plus_one_held_row_is_not_several(tmp_path, capsys):
    _, code, out, so, err = _held_run(
        tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})],
        [(HELD_ID, False, _held_decl()), (HELD_ID2, True, _held_decl(HELD_ID2))], "nation", "--before-activation")
    assert code == 0, err
    assert result_json(out)["held_awaiting_policy_ids"] == [HELD_ID]


def test_a_held_policy_does_not_excuse_a_value_outside_its_vocabulary(tmp_path, capsys):
    _, code, _, so, _ = _held_run(tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H9"]})],
                                  [(HELD_ID, False, _held_decl())])
    assert code == 1
    assert listed(so) == [("asset_declaration", "A1", "data_rights_holder", "undeclared_key")]


def test_a_key_no_held_policy_declares_stays_undeclared(tmp_path, capsys):
    _, code, _, so, _ = _held_run(tmp_path, capsys, [asset("A1", {"colour": ["H1"]})],
                                  [(HELD_ID, False, _held_decl())])
    assert code == 1
    assert listed(so) == [("asset_declaration", "A1", "colour", "undeclared_key")]


def test_no_held_table_is_as_before(tmp_path, capsys):
    fake, code, out, so, _ = _held_run(tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})], None)
    assert code == 1
    assert listed(so) == [("asset_declaration", "A1", "data_rights_holder", "undeclared_key")]
    assert result_json(out)["held_awaiting_policy_ids"] == []
    assert len(fake.held_sql) == 1


@pytest.mark.parametrize("pid,active", [(HELD_ID, True), ("urn:oid:1.3.6.1.4.1.32473.1", False)])
def test_the_active_row_and_the_policy_files_own_id_are_not_used(tmp_path, capsys, pid, active):
    _, code, out, so, _ = _held_run(tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})],
                                    [(pid, active, _held_decl(pid))])
    assert code == 1
    assert listed(so) == [("asset_declaration", "A1", "data_rights_holder", "undeclared_key")]
    assert result_json(out)["held_awaiting_policy_ids"] == []


@pytest.mark.parametrize("text", ["not json", "{}", json.dumps({"policy_id": "x", "dimensions": [{"name": "k"}]}),
                                  json.dumps({"policy_id": "x", "dimensions": [
                                      {**HELD_DIM, "vocabulary": ["SECRETBODY"], "has_author": "yes"}]})])
def test_an_unreadable_held_declaration_is_exit_3_and_its_body_is_not_printed(tmp_path, capsys, text):
    _, code, out, so, err = _held_run(tmp_path, capsys, [asset("A1")], [(HELD_ID, False, text)])
    assert code == 3 and not out.exists()
    assert f"{HELD_ID}: held_declaration_unreadable" in err
    assert "SECRETBODY" not in so + err and "not json" not in so + err


def test_the_held_value_is_never_printed_or_written(tmp_path, capsys):
    _, code, out, so, err = _held_run(tmp_path, capsys, [asset("A1", {"data_rights_holder": ["H1"]})],
                                      [(HELD_ID, False, _held_decl())], "nation", "--before-activation")
    assert code == 0
    for text in (so, err, (out / "census.json").read_text(encoding="utf-8"),
                 (out / "census.md").read_text(encoding="utf-8")):
        assert "H1" not in text and "H2" not in text and "rights-steward" not in text


# --- A7.4: a site declaration needs the flag ------------------------------------

def test_a_site_declaration_stating_the_value_is_cannot_state_without_the_flag_and_stated_with_it(tmp_path, pol, capsys):
    rows = [site("sd:edge:1", {"data_rights_holder": ["H1"]}), site("sd:edge:2", {"data_rights_holder": []})]
    code, out, so, _ = go(tmp_path / "a", pol, Fake(rows, site_table=True), capsys=capsys) \
        if (tmp_path / "a").mkdir() is None else (0,)
    assert code == 1
    assert sorted(listed(so)) == [("site_declaration", "sd:edge:1", "data_rights_holder", "cannot_state"),
                                  ("site_declaration", "sd:edge:2", "data_rights_holder", "cannot_state")]
    assert result_json(out)["site_dims_read"] is False
    (tmp_path / "b").mkdir()
    code, out, so, _ = go(tmp_path / "b", pol, Fake(rows, site_table=True), "--site-dims-read", capsys=capsys)
    assert code == 0 and listed(so) == []
    assert result_json(out)["site_dims_read"] is True


def test_without_the_flag_the_site_dims_are_not_even_selected():
    assert "dims" not in cd.census_sql(True, False).split("FROM site_declaration")[0].split("'site'")[1]
    assert "records" not in cd.census_sql(True, False)
    assert "coalesce(dims::text" in cd.census_sql(True, True).split("'site'")[1]
    assert "array_to_string(records" in cd.census_sql(True, True).split("'site'")[1]


@pytest.mark.parametrize("records", ["logistics", "spares", "logistics,spares"])
@pytest.mark.parametrize("kind", ["site", "rule"])
def test_a_declaration_for_logistics_or_spares_only_is_listed_as_dims_not_carried(
        tmp_path, pol, capsys, records, kind):
    rows = [asset("a1", {"data_rights_holder": ["H1"]}), site("sd:l", None, kind=kind, records=records)]
    code, out, so, _ = go(tmp_path, pol, Fake(rows, site_table=True), "--site-dims-read", capsys=capsys)
    assert code == 1  # listed, not skipped: whether this alone may exit 0 is not decided
    assert listed(so) == [("site_declaration", "sd:l", "data_rights_holder", "dims_not_carried")]
    r = result_json(out)
    assert r["counts_by_verdict"] == {"dims_not_carried": 1, "stated": 1}
    assert r["sources"]["site_declaration"]["declarations"] == 1


def test_dims_not_carried_is_the_verdict_whatever_the_row_holds_and_an_undeclared_key_still_shows(
        tmp_path, pol, capsys):
    rows = [site("sd:1", {"data_rights_holder": ["H1"], "colour": ["x"]}, records="spares")]
    code, _, so, _ = go(tmp_path, pol, Fake(rows, site_table=True), "--site-dims-read", capsys=capsys)
    assert code == 1 and sorted(listed(so)) == [
        ("site_declaration", "sd:1", "colour", "undeclared_key"),
        ("site_declaration", "sd:1", "data_rights_holder", "dims_not_carried")]


def test_one_entity_record_beside_the_others_is_judged_by_its_dims(tmp_path, pol, capsys):
    rows = [site("sd:1", None, records="entity,logistics"),
            site("sd:2", {"data_rights_holder": []}, records="logistics,entity")]
    _, _, so, _ = go(tmp_path, pol, Fake(rows, site_table=True), "--site-dims-read", capsys=capsys)
    assert listed(so) == [("site_declaration", "sd:1", "data_rights_holder", "no_value")]


def test_without_the_flag_a_logistics_declaration_stays_cannot_state(tmp_path, pol, capsys):
    # the records are not selected without the flag, so the column may be absent
    rows = [site("sd:l", None, records="")]
    code, _, so, _ = go(tmp_path, pol, Fake(rows, site_table=True, records_col=False), capsys=capsys)
    assert code == 1 and listed(so) == [("site_declaration", "sd:l", "data_rights_holder", "cannot_state")]


def test_with_the_flag_a_site_declaration_is_judged_like_an_asset_declaration(tmp_path, pol, capsys):
    rows = [site("s1", None), site("s2", {"data_rights_holder": ["H9"]}), site("s3", {"colour": ["x"]})]
    code, _, so, _ = go(tmp_path, pol, Fake(rows, site_table=True), "--site-dims-read", capsys=capsys)
    assert code == 1
    assert sorted(listed(so)) == sorted([
        ("site_declaration", "s1", "data_rights_holder", "no_value"),
        ("site_declaration", "s2", "data_rights_holder", "out_of_vocabulary"),
        ("site_declaration", "s3", "data_rights_holder", "no_value"),
        ("site_declaration", "s3", "colour", "undeclared_key")])


# --- A7.5: withdrawn and exemption are not listed -------------------------------

def test_a_withdrawn_site_declaration_and_an_exemption_are_not_listed(tmp_path, pol, capsys):
    rows = [site("sd:w", None, status="withdrawn"), site("sd:e", None, kind="exemption"),
            site("sd:ew", None, kind="exemption", status="withdrawn"), site("sd:r", None, kind="rule")]
    code, out, so, _ = go(tmp_path, pol, Fake(rows, site_table=True), "--site-dims-read", capsys=capsys)
    assert listed(so) == [("site_declaration", "sd:r", "data_rights_holder", "no_value")]
    assert result_json(out)["notes"]["site_declarations_left_out"] == {"exemption": 1, "withdrawn": 2}


def test_an_exempt_sidecar_override_is_not_listed(tmp_path, pol, capsys):
    _, out, so, _ = go(tmp_path, pol, Fake([], [ingest_dep()]), capsys=capsys)
    assert all(URN_EX not in l for l in so.splitlines())
    assert result_json(out)["notes"]["exempt_overrides_left_out"] == 1


# --- A7.6: each refusal exits 3 and writes no census file ----------------------

def _refused(tmp_path, policy, fake, capsys, *flags, needle):
    code, out, _, err = go(tmp_path, policy, fake, *flags, capsys=capsys)
    assert code == 3, err
    assert "REFUSED" in err and needle in err
    assert not out.exists()
    return fake


def test_a_policy_file_the_loader_refuses_is_exit_3_before_the_guard(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    fake = Fake(guard_rc=78)
    _refused(tmp_path, bad, fake, capsys, needle="policy file")
    assert fake.calls == []


def test_a_missing_policy_file_is_exit_3(tmp_path, capsys):
    _refused(tmp_path, tmp_path / "none.json", Fake(), capsys, needle="policy file")


def test_the_guard_runs_before_any_read_and_exit_78_halts(tmp_path, pol, capsys):
    fake = Fake(guard_rc=78)
    with pytest.raises(SystemExit) as e:
        go(tmp_path, pol, fake, capsys=capsys)
    assert e.value.code == 78
    out = tmp_path / "out"
    assert not out.exists() and [c[0] for c in fake.calls] == ["bash"]


def test_asset_declaration_dims_absent_is_exit_3(tmp_path, pol, capsys):
    _refused(tmp_path, pol, Fake([asset("A1")], asset_dims_col=False), capsys, needle="asset_declaration.dims")


def test_site_dims_read_with_no_site_dims_is_exit_3(tmp_path, pol, capsys):
    _refused(tmp_path, pol, Fake([asset("A1")], site_table=False), capsys, "--site-dims-read",
             needle="site_declaration.dims")
    (tmp_path / "x").mkdir()
    _refused(tmp_path / "x", pol, Fake([asset("A1")], site_table=True, site_dims_col=False), capsys,
             "--site-dims-read", needle="site_declaration.dims")


@pytest.mark.parametrize("fail,needle", [
    ("get:deployments", "deployments"),
    ("get:pods", "pods"),
    ("cat", "cat /ontology/releasability.yaml"),
    ("psql", "psql"),
])
def test_a_source_that_cannot_be_read_is_exit_3_never_an_empty_list(tmp_path, pol, capsys, fail, needle):
    _refused(tmp_path, pol, Fake([asset("A1")], ALL_DEPS, fail=fail), capsys, needle=needle)


def test_a_store_result_with_no_end_row_is_exit_3(tmp_path, pol, capsys):
    _refused(tmp_path, pol, Fake(psql_out=""), capsys, needle="did not end as expected")
    (tmp_path / "x").mkdir()
    _refused(tmp_path / "x", pol, Fake(psql_out="COMMIT\n"), capsys, needle="store shape")


def test_an_env_var_that_is_not_inline_is_exit_3(tmp_path, pol, capsys):
    _refused(tmp_path, pol, Fake([asset("A1")], [ingest_dep(value_from=True)]), capsys,
             needle="DIS_NATION_RULES is not inline")


@pytest.mark.parametrize("files,needle", [
    ({"/ontology/releasability.yaml": "[1, 2]", "/cfg/sim.yaml": "{}"}, "not a mapping"),
    ({"/ontology/releasability.yaml": json.dumps({"assets": [1]}), "/cfg/sim.yaml": "{}"}, "assets is not a mapping"),
    ({"/ontology/releasability.yaml": "{}", "/cfg/sim.yaml": "{}"}, None),
])
def test_a_legacy_file_that_parses_wrong_is_exit_3(tmp_path, pol, capsys, files, needle):
    fake = Fake([asset("A1")], [MAPPER_DEP], files=files)
    if needle is None:
        code, out, _, _ = go(tmp_path, pol, fake, capsys=capsys)
        assert code == 1 and out.exists()
    else:
        _refused(tmp_path, pol, fake, capsys, needle=needle)


def test_rules_that_are_not_json_or_two_different_rule_sets_are_exit_3(tmp_path, pol, capsys):
    bad = dep("ingest", [{"name": "s", "env": [{"name": "OPENDDIL_EDGE_ID", "value": "e"},
                                               {"name": "DIS_NATION_RULES", "value": "{nope"}]}])
    _refused(tmp_path, pol, Fake([], [bad]), capsys, needle="DIS_NATION_RULES is not JSON")
    (tmp_path / "x").mkdir()
    two = [ingest_dep({"rules": []}), dep("ingest-b", [{"name": "s", "env": [
        {"name": "OPENDDIL_EDGE_ID", "value": "edge-1"}, {"name": "DIS_NATION_RULES", "value": "{}"}]}])]
    _refused(tmp_path / "x", pol, Fake([], two), capsys, needle="two different DIS_NATION_RULES")


def test_site_declaration_row_outside_the_design_is_exit_3(tmp_path, pol, capsys):
    _refused(tmp_path, pol, Fake([site("s", None, kind="other")], site_table=True), capsys, needle="site_declaration")


@pytest.mark.parametrize("records", ["", "parts", "logistics,parts"])
def test_with_the_flag_records_outside_the_design_are_exit_3(tmp_path, pol, capsys, records):
    _refused(tmp_path, pol, Fake([site("s", None, records=records)], site_table=True), capsys,
             "--site-dims-read", needle="record")


def test_with_the_flag_a_site_table_with_no_records_column_is_exit_3(tmp_path, pol, capsys):
    _refused(tmp_path, pol, Fake([], site_table=True, records_col=False), capsys,
             "--site-dims-read", needle="records")


@pytest.mark.parametrize("flags", [[], ["--policy", "p"], ["--out", "o"]])
def test_argument_errors_exit_2_and_run_nothing(tmp_path, flags):
    fake = Fake()
    with pytest.raises(SystemExit) as e:
        cd.main(flags + ["--helm-dir", str(_helm(tmp_path))] + ARGS, run=fake)
    assert e.value.code == 2 and fake.calls == []


def test_the_context_flag_must_match_the_asserted_context(tmp_path, pol, capsys):
    fake = Fake([asset("A1")])
    out = tmp_path / "out"
    code = cd.main(["--policy", str(pol), "--helm-dir", str(_helm(tmp_path)), *ARGS, "--out", str(out),
                    "--context", "ctx-b"], run=fake)
    assert code == 3 and not out.exists()
    assert not [c for c in fake.calls if c[0] == "kubectl"]


# --- read-only: how it is shown --------------------------------------------------

def test_the_wrapper_is_one_read_only_repeatable_read_transaction():
    assert cd.wrap_read_only("SELECT 1") == \
        "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; SELECT 1; COMMIT;"
    assert "READ ONLY" in cd.RO_BEGIN and "REPEATABLE READ" in cd.RO_BEGIN
    assert cd.read_only("SELECT 1;") == cd.wrap_read_only("SELECT 1")


@pytest.mark.parametrize("sql", ["INSERT INTO t VALUES (1)", "SELECT 1; DELETE FROM t", "UPDATE t SET a = 1",
                                 "WITH x AS (DELETE FROM t RETURNING 1) SELECT 1", "CREATE TABLE t (a int)"])
def test_read_only_takes_a_single_select_only(sql):
    with pytest.raises(cd.Refusal):
        cd.read_only(sql)


def test_every_store_read_runs_inside_the_wrapper_and_counts_are_their_own_transactions(tmp_path, pol, capsys):
    fake = Fake([asset("A1"), site("s1", None)], ALL_DEPS, site_table=True)
    go(tmp_path, pol, fake, "--site-dims-read", capsys=capsys)
    psql = [c for c in fake.calls if "psql" in c]
    assert psql
    for c in psql:
        assert c.count("-c") == 1
        assert c[-1].startswith(cd.RO_BEGIN + " ") and c[-1].endswith(" COMMIT;")
        assert c[-1].count("BEGIN") == 1 and c[-1].count("COMMIT") == 1
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|CREATE|TRUNCATE|COPY)\b", c[-1])
    kinds = ["count" if "'count'" in c[-1] else "census" if "'asset'" in c[-1]
             else "universe" if "'uni'" in c[-1] else "held" if "'held_tbl'" in c[-1] else "shape" for c in psql]
    assert kinds == ["shape", "count", "count", "census", "universe", "universe", "universe",
                     "shape", "held", "count", "count"]  # + the no-body shape read, the held-table read
    assert kinds.count("census") == 1
    assert "FROM asset_declaration" in psql[3][-1] and "FROM site_declaration" in psql[3][-1]
    assert [re.search(r"FROM (\w+)", c[-1]).group(1) for c in psql[4:7]] == [t for t, _ in cd.UNIVERSE_TABLES]


def test_a_row_count_that_changed_is_printed_and_does_not_fail_the_run(tmp_path, pol, capsys):
    fake = Fake([asset("A1", {"data_rights_holder": []})], drift=2)
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 0
    assert "row count changed during the read: asset_declaration 1 -> 3" in so
    r = result_json(out)
    assert r["row_counts"] == {"before": {"asset_declaration": 1}, "after": {"asset_declaration": 3},
                               "changed": ["asset_declaration"]}


# --- kubectl: only get and exec ---------------------------------------------------

BASE = ["kubectl", "--context", "ctx-a", "-n", "ns-a"]
GOOD_SQL = cd.wrap_read_only("SELECT 1")
PSQL = ["pod-0", "--", "psql", "-q", "-U", "u", "-d", "d", "-v", "ON_ERROR_STOP=1", "-tA", "-F", "\t",
        "-c", GOOD_SQL]


@pytest.mark.parametrize("verb", ["delete", "apply", "patch", "create", "edit", "logs", "cp", "rollout",
                                  "scale", "port-forward", "replace", "label", "annotate", "run", "describe"])
def test_no_verb_but_get_and_exec(verb):
    with pytest.raises(cd.Refusal):
        cd.kubectl_argv(BASE, verb, ["deployments", "-o", "json"])


@pytest.mark.parametrize("rest", [["secrets", "-o", "json"], ["configmaps", "-o", "json"],
                                  ["deployments", "-o", "yaml"], ["deployments"],
                                  ["deployments", "-o", "json", "--all-namespaces"]])
def test_get_reads_only_deployments_and_pods_as_json(rest):
    with pytest.raises(cd.Refusal):
        cd.kubectl_argv(BASE, "get", rest)


@pytest.mark.parametrize("rest", [
    ["pod-0", "--", "sh", "-c", "id"],
    ["pod-0", "--", "cat"],
    ["pod-0", "--", "cat", "relative/path"],
    ["pod-0", "--", "cat", "/a", "/b"],
    ["pod-0", "--", "cat", "/ontology/../etc/x"],
    ["pod-0", "--", "cat", "/var/run/secrets/kubernetes.io/serviceaccount/token"],
    ["pod-0", "--", "psql", "-c", "SELECT 1"],
    ["pod-0", "psql"],
    ["pod-0", "--"],
    ["pod-0", "-it", "--", "cat", "/a"],
    PSQL[:-1] + ["INSERT INTO t VALUES (1)"],
    PSQL[:-1] + ["SELECT 1; COMMIT;"],
    PSQL[:-3] + ["-c", "SET x = 1", "-c", GOOD_SQL],
    PSQL[:3] + ["-X"] + PSQL[3:],
])
def test_exec_runs_only_psql_in_the_wrapper_or_a_plain_cat(rest):
    with pytest.raises(cd.Refusal):
        cd.kubectl_argv(BASE, "exec", rest)


def test_the_allowed_argv_pass_unchanged():
    assert cd.kubectl_argv(BASE, "get", ["pods", "-o", "json"]) == BASE + ["get", "pods", "-o", "json"]
    assert cd.kubectl_argv(BASE, "exec", PSQL) == BASE + ["exec", "pod-0", "--", "timeout", "120"] + PSQL[2:]
    cat = ["pod-0", "-c", "c", "--", "cat", "/ontology/releasability.yaml"]
    assert cd.kubectl_argv(BASE, "exec", cat) == BASE + ["exec", "pod-0", "-c", "c", "--", "timeout", "120"] + cat[4:]


def test_every_kubectl_call_a_full_run_makes_went_through_that_function(tmp_path, pol, capsys):
    fake = Fake([asset("A1"), site("s1")], ALL_DEPS, site_table=True)
    go(tmp_path, pol, fake, "--site-dims-read", capsys=capsys)
    k = [c for c in fake.calls if c[0] == "kubectl"]
    assert k and all(c[:5] == BASE for c in k)
    for c in k:
        assert c[5] in ("get", "exec")
        if c[5] == "get":
            assert c[6:] in (["deployments", "-o", "json"], ["pods", "-o", "json"])
        else:
            assert ("cat" in c) != ("psql" in c)
    assert not any("secret" in " ".join(c).lower() for c in k)


def test_the_script_has_no_other_subprocess_path_to_kubectl():
    text = SCRIPT.read_text(encoding="utf-8")
    assert text.count('"kubectl"') == 0  # bf.Kube's base names it, once
    assert len(re.findall(r"\bsubprocess\.run\(", text)) == 0
    assert len(re.findall(r"self\.run\(", text)) == 1


# --- no value is printed ---------------------------------------------------------

def test_nothing_with_a_nation_or_vocabulary_value_is_printed_or_written(tmp_path, pol2, capsys):
    rows = [asset("A1", {"data_rights_holder": ["H9"], "clearance": "L9"}),
            asset("A2", {"data_rights_holder": "H1", "clearance": ["L1"], "colour": ["H2"]}),
            asset("A3", {"data_rights_holder": ["H1"], "clearance": "L1"}),
            site("s1", {"data_rights_holder": ["H1", "H2"], "clearance": "L2"})]
    fake = Fake(rows, ALL_DEPS, site_table=True)
    code, out, so, err = go(tmp_path, pol2, fake, "--site-dims-read", capsys=capsys)
    assert code == 1
    text = so + err + (out / "census.json").read_text(encoding="utf-8") + (out / "census.md").read_text(encoding="utf-8")
    for v in SECRET_VALUES:
        assert v not in text, v
    assert "holder" not in text.replace("data_rights_holder", "")


def test_unsafe_key_names_and_control_characters_are_not_echoed(tmp_path, pol, capsys):
    rows = [asset("A1", {"Not A Name\x1bATL": ["x"]}, by="who\x1b[31mATL")]
    code, out, so, _ = go(tmp_path, pol, Fake(rows), capsys=capsys)
    assert ("asset_declaration", "A1", "<invalid-name>", "undeclared_key") in listed(so)
    assert all(len(l.split("\t")) in (6, 4, 5, 7) for l in so.splitlines() if l)


def test_the_two_files_hold_the_policy_the_flag_the_counts_and_the_list(tmp_path, pol, capsys):
    fake = Fake([asset("A1"), asset("A2", {"data_rights_holder": []})], [MAPPER_DEP])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    r = result_json(out)
    raw = (out / "census.json").read_text(encoding="utf-8")
    import hashlib
    assert r["policy_id"] == "urn:oid:1.3.6.1.4.1.32473.2"
    assert r["policy_sha256"] == hashlib.sha256(pol.read_bytes()).hexdigest()
    assert r["site_dims_read"] is False
    assert r["sources"]["asset_declaration"] == {"declarations": 2, "state": "read",
                                                 "verdicts": {"no_value": 1, "stated": 1}}
    assert r["row_counts"]["before"] == r["row_counts"]["after"] == {"asset_declaration": 2}
    assert json.loads(raw) == r and raw == json.dumps(r, indent=2, sort_keys=True) + "\n"
    md = (out / "census.md").read_text(encoding="utf-8")
    assert md.index("## Counts") < md.index("## Not stated") and "A1" in md
    assert not list(out.glob("*.tmp"))
    assert b"\r" not in (out / "census.json").read_bytes() + (out / "census.md").read_bytes()


# --- nothing runs this on its own; the file itself --------------------------------

def test_nothing_that_runs_on_its_own_names_the_script():
    places = [REPO_ROOT / d for d in ("schema", "helm", "electric", ".github")]
    places.append(REPO_ROOT / "docker-compose.yml")
    assert (REPO_ROOT / "schema").is_dir()
    seen = 0
    for p in places:
        files = [p] if p.is_file() else (sorted(x for x in p.rglob("*") if x.is_file()) if p.is_dir() else [])
        for f in files:
            seen += 1
            assert "census_label_dims" not in f.read_bytes().decode("utf-8", "replace"), str(f)
    assert seen > 0


def test_docstring_and_line_endings():
    doc = " ".join(SCRIPT.read_text(encoding="utf-8").split())
    for phrase in ("READ ONLY", "never an empty list", "EXIT CODES", "not at this tier", "--site-dims-read"):
        assert phrase in doc, phrase
    assert b"\r" not in SCRIPT.read_bytes()
    assert b"\r" not in Path(__file__).read_bytes()




# ---------------------------------------------------------------------------
# SPEC F: the signed accepted list (C-1) and the no-body counts (C-3)
# ---------------------------------------------------------------------------

ACCEPTED_FILE = TESTS / "accepted" / "accepted-logistics-spares.json"
SIGNER = "signer-qx-test"
LOGISTICS_TABLES = ["asset_logistics_status", "asset_fielding"]


POL_ID = "urn:oid:1.3.6.1.4.1.32473.2"   # the policy file the tests use


def _accepted(tmp_path: Path, tables=None, name="accepted.json", policy_ids=None, **over) -> Path:
    body = {"signed_by": SIGNER, "signed_at": "2026-12-03",
            "tables": LOGISTICS_TABLES if tables is None else tables}
    body.update(over)
    p = tmp_path / name
    p.write_text(json.dumps({"accepted_nation_only": body,
                             "policy_ids": [POL_ID] if policy_ids is None else policy_ids}), encoding="utf-8")
    return p


def _go_accepted(tmp_path, pol, rows, lst, capsys, *extra):
    return go(tmp_path, pol, Fake(rows, site_table=True), "--site-dims-read",
              "--accepted-list", str(lst), *extra, capsys=capsys)


def test_the_committed_accepted_list_fixture_loads():
    tables, sha = cd.load_accepted_list(str(ACCEPTED_FILE))
    assert tables == {"asset_logistics_status", "asset_fielding", "parts_availability"}
    assert re.fullmatch(r"[0-9a-f]{64}", sha)


@pytest.mark.parametrize("make,reason", [
    ("missing", "accepted_list_unreadable"),
    ("notjson", "accepted_list_unreadable"),
    ("extra_key", "accepted_list_malformed"),
    ("wrong_type", "accepted_list_malformed"),
    ("empty_tables", "accepted_list_malformed"),
    ("dup_tables", "accepted_list_malformed"),
    ("bad_date", "accepted_list_malformed"),
    ("unsigned_by", "accepted_list_unsigned"),
    ("unsigned_at", "accepted_list_unsigned"),
    ("unknown", "accepted_list_unknown_table"),
    ("forbidden_cm", "accepted_list_forbidden_table"),
    ("forbidden_events", "accepted_list_forbidden_table"),
    ("forbidden_failure", "accepted_list_forbidden_table"),
])
def test_each_accepted_list_refusal_is_exit_3_with_its_reason_and_writes_nothing(
        tmp_path, pol, capsys, make, reason):
    d = tmp_path / "lists"
    d.mkdir()
    lst = d / "a.json"
    if make == "notjson":
        lst.write_text("{nope", encoding="utf-8")
    elif make != "missing":
        body = {"signed_by": SIGNER, "signed_at": "2026-12-03", "tables": ["asset_fielding"]}
        doc = {"accepted_nation_only": body, "policy_ids": [POL_ID]}
        if make == "extra_key":
            body["note"] = "x"
        elif make == "wrong_type":
            body["tables"] = "asset_fielding"
        elif make == "empty_tables":
            body["tables"] = []
        elif make == "dup_tables":
            body["tables"] = ["asset_fielding", "asset_fielding"]
        elif make == "bad_date":
            body["signed_at"] = "03/12/2026"
        elif make == "unsigned_by":
            body["signed_by"] = "  "
        elif make == "unsigned_at":
            body["signed_at"] = ""
        elif make == "unknown":
            body["tables"] = ["not_a_labelled_table"]
        elif make == "forbidden_cm":
            body["tables"] = ["asset_fielding", "asset_cm_state"]
        elif make == "forbidden_events":
            body["tables"] = ["tactical_events"]
        elif make == "forbidden_failure":
            body["tables"] = ["failure_episodes"]
        lst.write_text(json.dumps(doc), encoding="utf-8")
    fake = Fake([asset("A1")], site_table=True)
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(lst), capsys=capsys)
    assert code == 3 and reason in err and "REFUSED" in err
    assert not out.exists()
    assert SIGNER not in so + err
    assert not any("kubectl" in c or "bash" in c for c in fake.calls)  # before the guard


def test_a_logistics_only_declaration_with_both_tables_listed_is_accepted_and_exits_0(tmp_path, pol, capsys):
    rows = [asset("a1", {"data_rights_holder": ["H1"]}), site("sd:l", None, records="logistics")]
    code, out, so, _ = _go_accepted(tmp_path, pol, rows, _accepted(tmp_path), capsys)
    assert code == 0
    assert listed(so) == [("site_declaration", "sd:l", "data_rights_holder", "dims_not_carried_accepted")]
    r = result_json(out)
    assert r["counts_by_verdict"] == {"dims_not_carried_accepted": 1, "stated": 1}
    assert [j["verdict"] for j in r["not_stated"]] == ["dims_not_carried_accepted"]  # listed, never hidden
    import hashlib
    lst = tmp_path / "accepted.json"
    assert r["accepted_list"] == {"sha256": hashlib.sha256(lst.read_bytes()).hexdigest(),
                                  "tables": sorted(LOGISTICS_TABLES)}
    md = (out / "census.md").read_text(encoding="utf-8")
    assert r["accepted_list"]["sha256"] in md and "asset_fielding" in md and "dims_not_carried_accepted" in md


def test_logistics_and_spares_with_only_the_logistics_tables_listed_stays_dims_not_carried(tmp_path, pol, capsys):
    rows = [site("sd:ls", None, records="logistics,spares")]
    code, _, so, _ = _go_accepted(tmp_path, pol, rows, _accepted(tmp_path), capsys)
    assert code == 1
    assert listed(so) == [("site_declaration", "sd:ls", "data_rights_holder", "dims_not_carried")]


def test_a_spares_declaration_is_accepted_when_parts_availability_is_listed(tmp_path, pol, capsys):
    rows = [site("sd:s", None, records="spares")]
    code, _, so, _ = _go_accepted(tmp_path, pol, rows, _accepted(tmp_path, ["parts_availability"]), capsys)
    assert code == 0 and listed(so)[0][3] == "dims_not_carried_accepted"


def test_without_the_flag_the_verdict_and_exit_are_today_s(tmp_path, pol, capsys):
    rows = [site("sd:l", None, records="logistics")]
    code, out, so, _ = go(tmp_path, pol, Fake(rows, site_table=True), "--site-dims-read", capsys=capsys)
    assert code == 1
    assert listed(so) == [("site_declaration", "sd:l", "data_rights_holder", "dims_not_carried")]
    assert result_json(out)["accepted_list"] is None
    assert "none given" in (out / "census.md").read_text(encoding="utf-8")


def test_the_list_never_excuses_a_gap_other_than_dims_not_carried(tmp_path, pol, capsys):
    rows = [site("sd:e", None, records="entity"), site("sd:l", None, records="logistics")]
    code, _, so, _ = _go_accepted(tmp_path, pol, rows, _accepted(tmp_path), capsys)
    assert code == 1
    assert sorted(listed(so)) == [("site_declaration", "sd:e", "data_rights_holder", "no_value"),
                                  ("site_declaration", "sd:l", "data_rights_holder", "dims_not_carried_accepted")]


def test_the_list_does_not_change_cannot_state_without_the_site_dims_flag(tmp_path, pol, capsys):
    rows = [site("sd:l", None, records="")]
    code, _, so, _ = go(tmp_path, pol, Fake(rows, site_table=True, records_col=False),
                        "--accepted-list", str(_accepted(tmp_path)), capsys=capsys)
    assert code == 1 and listed(so) == [("site_declaration", "sd:l", "data_rights_holder", "cannot_state")]


def test_the_signer_is_never_printed_or_written(tmp_path, pol, capsys):
    rows = [site("sd:l", None, records="logistics")]
    code, out, so, err = _go_accepted(tmp_path, pol, rows, _accepted(tmp_path), capsys)
    text = so + err + (out / "census.json").read_text(encoding="utf-8") + (out / "census.md").read_text(encoding="utf-8")
    assert code == 0 and SIGNER not in text and "signed_by" not in text and "2026-12-03" not in text


# --- no-body counts ---------------------------------------------------------------

def _summary(so, table):
    for line in so.splitlines():
        f = line.split("\t")
        if f[:3] == ["summary", "no_body", table]:
            return f[3:]
    raise AssertionError(table)


def test_a_store_with_no_label_policy_and_no_tables_reads_absent(tmp_path, pol, capsys):
    code, out, so, _ = go(tmp_path, pol, Fake([asset("A1", {"data_rights_holder": []})]), capsys=capsys)
    assert code == 0
    assert _summary(so, "label_policy") == ["absent"]
    assert _summary(so, "parts_availability") == ["table_absent", "rows=-", "no_body=-", "body_under_store_id=-"]
    nb = result_json(out)["no_body"]
    assert nb["label_policy"] == "absent" and nb["label_policy_id"] is None
    assert set(nb["tables"]) == set(cd.LABELLED_TABLES) and len(nb["tables"]) == 18
    assert nb["tables"]["asset_fielding"] == {"state": "table_absent", "rows": None, "no_body": None,
                                              "body_under_store_id": None}


def test_counts_with_a_policy_a_missing_column_and_known_numbers(tmp_path, pol, capsys):
    pid = "urn:oid:1.3.6.1.4.1.32473.2"
    tables = {"asset_fielding": {"label": True, "rows": 10, "no_body": 4, "body": 5},
              "asset_cm_state": {"label": False, "rows": 7},
              "tactical_events": {"label": True, "rows": 0, "no_body": 0, "body": 0}}
    fake = Fake([asset("A1", {"data_rights_holder": []})], nb_tables=tables, nb_policy=pid)
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 0  # the counts never change the exit code
    assert _summary(so, "label_policy") == ["present"]
    assert _summary(so, "asset_fielding") == ["counted", "rows=10", "no_body=4", "body_under_store_id=5"]
    assert _summary(so, "asset_cm_state") == ["label_column_absent", "rows=7", "no_body=-", "body_under_store_id=-"]
    assert _summary(so, "tactical_events") == ["counted", "rows=0", "no_body=0", "body_under_store_id=0"]
    assert _summary(so, "munition_track")[0] == "table_absent"
    nb = result_json(out)["no_body"]
    assert nb["label_policy"] == "present" and nb["label_policy_id"] == pid
    assert nb["tables"]["asset_fielding"] == {"state": "counted", "rows": 10, "no_body": 4,
                                              "body_under_store_id": 5}
    assert nb["tables"]["asset_cm_state"]["state"] == "label_column_absent"
    assert "label_policy: present" in (out / "census.md").read_text(encoding="utf-8")


def test_a_policy_table_with_no_row_is_absent_and_body_under_store_id_is_a_dash(tmp_path, pol, capsys):
    tables = {"asset_fielding": {"label": True, "rows": 3, "no_body": 3}}
    fake = Fake([asset("A1", {"data_rights_holder": []})], nb_tables=tables, nb_policy=None,
                nb_policy_table=True)
    _, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert _summary(so, "label_policy") == ["absent"]
    assert _summary(so, "asset_fielding") == ["counted", "rows=3", "no_body=3", "body_under_store_id=-"]


def test_the_no_body_sql_names_only_constant_tables_and_never_writes(tmp_path, pol, capsys):
    tables = {t: {"label": True, "rows": 1, "no_body": 0, "body": 1} for t in cd.LABELLED_TABLES}
    fake = Fake([asset("A1", {"data_rights_holder": []})], nb_tables=tables, nb_policy="urn:x")
    go(tmp_path, pol, fake, capsys=capsys)
    assert len(fake.nb_sql) == 2
    allowed = set(cd.LABELLED_TABLES) | {"label_policy"}
    for sql in fake.nb_sql:
        assert not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|CREATE|TRUNCATE|COPY)\b", sql, re.I)
        assert set(re.findall(r"\bFROM (\w+)", sql)) - {"unnest", "information_schema"} <= allowed
        assert sql.startswith(cd.RO_BEGIN + " ") and sql.endswith(" COMMIT;")
        for name in re.findall(r"'([a-z_]+)'", sql):
            assert name in allowed | {"nb_tbl", "nb_col", "nb_pol_tbl", "nb_cnt", "nb_pol", "end", "public",
                                      "label", "policy"} or name.startswith("public"), name
    # only counts are selected: no nation, holder, key or body column
    counts = fake.nb_sql[1]
    assert "originator_nation" not in counts and "label_key" not in counts and "releasable_to" not in counts


def test_the_no_body_read_sits_between_the_census_and_the_after_counts(tmp_path, pol, capsys):
    fake = Fake([asset("A1")], ALL_DEPS, nb_tables={"asset_fielding": {"label": True, "rows": 1, "no_body": 1}})
    go(tmp_path, pol, fake, capsys=capsys)
    sqls = [c[-1] for c in fake.calls if "psql" in c]
    tags = ["nb" if "'nb_" in q else "census" if "'asset'" in q else "count" if "'count'" in q
            else "uni" if "'uni'" in q else "held" if "'held_tbl'" in q else "shape" for q in sqls]
    assert tags == ["shape", "count", "census", "uni", "uni", "uni", "nb", "nb", "held", "count"]



# ---------------------------------------------------------------------------
# SPEC H: three tables only (D1), and the activation gate (D2)
# ---------------------------------------------------------------------------

GATE_DIR = TESTS / "gate"
STORE_ID = "urn:oid:1.3.6.1.4.1.32473.1"      # no-body-a.json
OTHER_ID = "urn:oid:1.3.6.1.4.1.32473.3"      # no-body-b.json
THREE = ["asset_logistics_status", "asset_fielding", "parts_availability"]
PRIVATE_BITS = ("nation-steward", "the policy rows were keyed", "test-fixture-signer", SIGNER, "ATL", "BDR")


@pytest.mark.parametrize("table", ["asset_capability_state", "intake_records", "munition_track",
                                   "asset_cm_state", "tactical_events", "failure_episodes", "inventory_items"])
def test_d1_a_labelled_table_beyond_the_three_is_refused_as_forbidden(tmp_path, pol, capsys, table):
    fake = Fake([asset("A1")], site_table=True)
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list",
                            str(_accepted(tmp_path, [table])), capsys=capsys)
    assert code == 3 and "accepted_list_forbidden_table" in err and table in err
    assert "only asset_logistics_status, asset_fielding, parts_availability" in err
    assert not out.exists() and fake.calls == []


def test_d1_exactly_the_three_pass_and_the_sha256_line_is_printed(tmp_path, pol, capsys):
    import hashlib
    lst = _accepted(tmp_path, THREE)
    code, out, so, _ = go(tmp_path, pol, Fake([asset("A1", {"data_rights_holder": []})]),
                          "--accepted-list", str(lst), capsys=capsys)
    assert code == 0
    sha = hashlib.sha256(lst.read_bytes()).hexdigest()
    assert (f"summary\taccepted_list\tsha256={sha}\ttables=asset_fielding,asset_logistics_status,parts_availability\t"
            f"policy_ids={POL_ID}\n") in so
    assert result_json(out)["accepted_list"]["sha256"] == sha


def test_d1_no_accepted_list_prints_no_sha256_line(tmp_path, pol, capsys):
    _, _, so, _ = go(tmp_path, pol, Fake([asset("A1", {"data_rights_holder": []})]), capsys=capsys)
    assert "summary\taccepted_list" not in so


def test_d1_an_unknown_name_is_still_unknown_not_forbidden(tmp_path, pol, capsys):
    code, out, _, err = go(tmp_path, pol, Fake([asset("A1")]), "--accepted-list",
                           str(_accepted(tmp_path, ["not_a_labelled_table"])), capsys=capsys)
    assert code == 3 and "accepted_list_unknown_table" in err and "forbidden" not in err


def test_d1_three_plus_one_forbidden_is_refused_whole(tmp_path, pol, capsys):
    fake = Fake([asset("A1")])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list",
                            str(_accepted(tmp_path, THREE + ["munition_track"])), capsys=capsys)
    assert code == 3 and "accepted_list_forbidden_table: munition_track" in err
    assert not out.exists() and fake.calls == [] and "summary" not in so


# --- the gate ---------------------------------------------------------------------

def _gt(name):
    return (GATE_DIR / name).read_text(encoding="utf-8")


class GateFake(Fake):
    """Fake, with a stamp Deployment and a PEP Deployment whose pods each read
    their own index (stamp: /lp-stamp/index.json, pep: /lp-pep/index.json)."""

    def __init__(self, stamp_index="index.json", pep_indexes=("index.json",), phases=None,
                 stamp_env=None, pep_env=None, extra_stamp_container=False, **kw):
        self.stamp_dep = dep("stamp", [{"name": "main", "env": stamp_env if stamp_env is not None else
                                        [{"name": "OPENDDIL_LABEL_POLICY_SET", "value": "/lp-stamp/index.json"}]}]
                             + ([{"name": "side", "env": [{"name": "OPENDDIL_LABEL_POLICY_SET",
                                                           "value": "/lp-stamp/index.json"}]}]
                                if extra_stamp_container else []))
        self.pep_dep = dep("pep", [{"name": "pep", "env": pep_env if pep_env is not None else
                                    [{"name": "OPENDDIL_LABEL_POLICY_SET", "value": "/lp-pep/index.json"}]}])
        super().__init__(deployments=[self.stamp_dep, self.pep_dep], **kw)
        self.pod_files = {}
        self.phases = phases or {}
        self.pep_pods = [f"pep-abc12-p{i}" for i in range(len(pep_indexes))]
        self.stamp_pod = "stamp-abc12-s0"
        self.set_pod("stamp-abc12-s0", "/lp-stamp", stamp_index)
        for p, ix in zip(self.pep_pods, pep_indexes):
            self.set_pod(p, "/lp-pep", ix)
        self.cats: list[tuple] = []

    def set_pod(self, pod_name, d, index_name):
        self.pod_files[(pod_name, d + "/index.json")] = _gt(index_name)
        for f in ("no-body-a.json", "no-body-b.json", "not-nation-only.json"):
            self.pod_files[(pod_name, f"{d}/{f}")] = _gt(f)

    def __call__(self, argv, **kw):
        if argv[:1] == ["kubectl"] and argv[5:7] == ["get", "pods"]:
            self.calls.append(list(argv))
            items = []
            for name in [self.stamp_pod] + self.pep_pods:
                owner = name.rsplit("-", 2)[0]
                items.append({"metadata": {"name": name, "ownerReferences":
                                           [{"kind": "ReplicaSet", "name": owner + "-abc12"}]},
                              "status": {"phase": self.phases.get(name, "Running")}})
            return _cp(json.dumps({"items": items}))
        if argv[:1] == ["kubectl"] and "cat" in argv:
            self.calls.append(list(argv))
            pod_name, path = argv[argv.index("exec") + 1], argv[-1]
            self.cats.append((pod_name, path))
            if (pod_name, path) in self.pod_files:
                return _cp(self.pod_files[(pod_name, path)])
            return _cp("", 1, "no such file")
        return super().__call__(argv, **kw)


GATE_FLAGS = ["--gate", "--accepted-list", str(ACCEPTED_FILE),
              "--stamp-deployment", "stamp", "--pep-deployment", "pep"]
GOOD_ROWS = [asset("A1", {"data_rights_holder": []})]


def _gate(tmp_path, pol, capsys, fake=None, flags=GATE_FLAGS, rows=GOOD_ROWS, nb_policy=STORE_ID):
    fake = fake or GateFake(rows=rows, nb_policy=nb_policy,
                            nb_tables={"asset_fielding": {"label": True, "rows": 4, "no_body": 2, "body": 1}})
    return fake, go(tmp_path, pol, fake, *flags, capsys=capsys)


def _gate_lines(so):
    return [l.split("\t") for l in so.splitlines() if l.startswith("gate\t")]


def test_gate_all_three_equal_passes_with_the_census_exit_and_counts_beside_it(tmp_path, pol, capsys):
    fake, (code, out, so, err) = _gate(tmp_path, pol, capsys)
    assert code == 0 and err == ""
    lines = _gate_lines(so)
    assert ["gate", "no_body_id", "store", STORE_ID] in lines
    assert ["gate", "no_body_id", "stamp", "stamp/main", "stamp-abc12-s0", STORE_ID] in lines
    assert ["gate", "no_body_id", "pep", "pep/pep", "pep-abc12-p0", STORE_ID] in lines
    assert lines[-1] == ["gate", "result", "pass"]
    assert ["gate", "accepted_list_sha256", cd.load_accepted_list(str(ACCEPTED_FILE))[1]] in lines
    assert _summary(so, "asset_fielding") == ["counted", "rows=4", "no_body=2", "body_under_store_id=1"]
    g = result_json(out)["gate"]
    assert g["result"] == "pass" and g["store"] == STORE_ID and g["context"] == "ctx-a"
    assert g["namespace"] == "ns-a" and len(g["reads"]) == 2
    assert set(g["reads"][0]) == {"role", "deployment", "container", "pod", "no_body_id", "active_id", "held_ids"}
    assert "## Gate" in (out / "census.md").read_text(encoding="utf-8")


def test_without_the_gate_census_json_has_no_gate_key(tmp_path, pol, capsys):
    _, out, _, _ = go(tmp_path, pol, Fake(GOOD_ROWS), capsys=capsys)
    assert "gate" not in result_json(out)


NNO_ID = "urn:oid:1.3.6.1.4.1.32473.2"        # not-nation-only.json, the index's active file
ONE_MORE = json.dumps({"policy_set": {"active": "not-nation-only.json", "no_body": "no-body-a.json",
                                      "files": ["not-nation-only.json", "no-body-a.json", "no-body-b.json"]}})


def _gate_held(tmp_path, pol, capsys, held, fake_kw=None):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID, held=held,
                    nb_tables={"asset_fielding": {"label": True, "rows": 4, "no_body": 2, "body": 1}},
                    **(fake_kw or {}))
    return fake, _gate(tmp_path, pol, capsys, fake)[1]


def _hrows(active, *others):
    return [(active, True, _held_decl(active))] + [(i, False, _held_decl(i)) for i in others]


def test_gate_active_and_held_all_equal_both_agree_and_pass(tmp_path, pol, capsys):
    _, (code, out, so, err) = _gate_held(tmp_path, pol, capsys, _hrows(NNO_ID, STORE_ID))
    lines = _gate_lines(so)
    both = f"{STORE_ID},{NNO_ID}"
    assert code == 0 and ["gate", "result", "pass"] in lines
    assert ["gate", "active_id", "store", NNO_ID] in lines
    assert ["gate", "active_id", "stamp", "stamp/main", "stamp-abc12-s0", NNO_ID] in lines
    assert ["gate", "active_id", "pep", "pep/pep", "pep-abc12-p0", NNO_ID] in lines
    assert ["gate", "held_ids", "store", both] in lines
    assert ["gate", "held_ids", "pep", "pep/pep", "pep-abc12-p0", both] in lines
    assert ["gate", "active_id_agree", "yes"] in lines and ["gate", "held_ids_agree", "yes"] in lines
    assert lines.index(["gate", "active_id", "store", NNO_ID]) > lines.index(["gate", "no_body_id", "store", STORE_ID])
    assert lines.index(["gate", "held_ids_agree", "yes"]) < [l[1] for l in lines].index("accepted_list_sha256")
    g = result_json(out)["gate"]
    assert g["store_active_id"] == NNO_ID and g["store_held_ids"] == sorted([STORE_ID, NNO_ID])
    assert g["active_id_agree"] is True and g["held_ids_agree"] is True
    assert g["reads"][0]["active_id"] == NNO_ID and g["reads"][0]["held_ids"] == sorted([STORE_ID, NNO_ID])


def test_gate_the_gap_store_active_on_the_new_id_pods_on_the_old(tmp_path, pol, capsys):
    _, (code, out, so, err) = _gate_held(tmp_path, pol, capsys, _hrows(STORE_ID, NNO_ID))
    lines = _gate_lines(so)
    assert code == 0 and err == "" and ["gate", "result", "pass"] in lines
    assert ["gate", "active_id", "store", STORE_ID] in lines
    assert ["gate", "active_id", "stamp", "stamp/main", "stamp-abc12-s0", NNO_ID] in lines
    assert ["gate", "active_id_agree", "no"] in lines and ["gate", "held_ids_agree", "yes"] in lines
    assert result_json(out)["gate"]["active_id_agree"] is False


def test_gate_a_pod_index_with_one_more_file_than_the_store_held_ids_disagree(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID, held=_hrows(NNO_ID, STORE_ID),
                    nb_tables={"asset_fielding": {"label": True, "rows": 4, "no_body": 2, "body": 1}})
    fake.pod_files[("pep-abc12-p0", "/lp-pep/index.json")] = ONE_MORE
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake)
    lines = _gate_lines(so)
    assert code == 0 and ["gate", "held_ids_agree", "no"] in lines and ["gate", "active_id_agree", "yes"] in lines
    assert ["gate", "held_ids", "pep", "pep/pep", "pep-abc12-p0",
            ",".join(sorted([STORE_ID, NNO_ID, OTHER_ID]))] in lines


def test_gate_no_held_table_store_ids_absent_and_both_agree_lines_do_not_apply(tmp_path, pol, capsys):
    _, (code, out, so, err) = _gate_held(tmp_path, pol, capsys, None)
    lines = _gate_lines(so)
    assert code == 0 and ["gate", "result", "pass"] in lines
    assert ["gate", "active_id", "store", "absent"] in lines and ["gate", "held_ids", "store", "absent"] in lines
    assert ["gate", "active_id_agree", "does not apply (no label_policy_held table)"] in lines
    assert ["gate", "held_ids_agree", "does not apply (no label_policy_held table)"] in lines
    g = result_json(out)["gate"]
    assert g["store_active_id"] is None and g["store_held_ids"] is None
    assert g["active_id_agree"] is None and g["held_ids_agree"] is None
    assert g["active_id_agree_reason"] == g["held_ids_agree_reason"] == "no label_policy_held table"


def test_gate_a_no_body_id_that_is_not_a_held_row_makes_the_held_line_not_apply(tmp_path, pol, capsys):
    _, (code, out, so, err) = _gate_held(tmp_path, pol, capsys, [(NNO_ID, True, _held_decl(NNO_ID))])
    lines = _gate_lines(so)
    why = f"the store's no-body policy {STORE_ID} is not a label_policy_held row"
    assert code == 0 and ["gate", "result", "pass"] in lines
    assert ["gate", "held_ids_agree", f"does not apply ({why})"] in lines
    assert ["gate", "active_id_agree", "yes"] in lines
    g = result_json(out)["gate"]
    assert g["held_ids_agree"] is None and g["held_ids_agree_reason"] == why
    assert g["active_id_agree"] is True and g["active_id_agree_reason"] is None


def test_gate_held_rows_and_no_active_row_make_the_active_line_not_apply(tmp_path, pol, capsys):
    held = [(STORE_ID, False, _held_decl(STORE_ID)), (NNO_ID, False, _held_decl(NNO_ID))]
    _, (code, out, so, err) = _gate_held(tmp_path, pol, capsys, held)
    lines = _gate_lines(so)
    assert code == 0 and ["gate", "result", "pass"] in lines
    assert ["gate", "active_id_agree", "does not apply (the store has no active row)"] in lines
    assert ["gate", "held_ids_agree", "yes"] in lines
    g = result_json(out)["gate"]
    assert g["active_id_agree"] is None and g["active_id_agree_reason"] == "the store has no active row"
    assert g["held_ids_agree"] is True


def test_gate_two_active_held_rows_make_the_active_line_not_apply_and_the_result_is_unchanged(tmp_path, pol, capsys):
    held = [(STORE_ID, True, _held_decl(STORE_ID)), (NNO_ID, True, _held_decl(NNO_ID))]
    _, (code, out, so, err) = _gate_held(tmp_path, pol, capsys, held)
    lines = _gate_lines(so)
    why = "the store has 2 active rows"
    assert code == 0 and ["gate", "result", "pass"] in lines
    assert ["gate", "active_id_agree", f"does not apply ({why})"] in lines
    assert ["gate", "held_ids_agree", "yes"] in lines
    g = result_json(out)["gate"]
    assert g["active_id_agree"] is None and g["active_id_agree_reason"] == why
    assert g["store_active_id"] is None and g["result"] == "pass"


def test_gate_no_label_policy_row_with_a_held_table_makes_the_held_line_not_apply(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=None, held=_hrows(NNO_ID, STORE_ID),
                    nb_tables={"asset_fielding": {"label": True, "rows": 4, "no_body": 2, "body": 1}})
    flags = ["--gate", "--accepted-list", str(_accepted(tmp_path, policy_ids=[POL_ID])),
             "--stamp-deployment", "stamp", "--pep-deployment", "pep"]
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake, flags=flags)
    lines = _gate_lines(so)
    why = "the store has no label_policy row"
    assert code == 4
    assert ["gate", "held_ids_agree", f"does not apply ({why})"] in lines
    g = result_json(out)["gate"]
    assert g["held_ids_agree"] is None and g["held_ids_agree_reason"] == why
    assert g["result"] == "no_body_id_mismatch" and g["store"] is None


def test_gate_a_real_mismatch_where_both_lines_apply_says_no(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID, held=_hrows(STORE_ID, NNO_ID),
                    nb_tables={"asset_fielding": {"label": True, "rows": 4, "no_body": 2, "body": 1}})
    fake.pod_files[("pep-abc12-p0", "/lp-pep/index.json")] = ONE_MORE
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake)
    lines = _gate_lines(so)
    assert code == 0 and ["gate", "result", "pass"] in lines
    assert ["gate", "active_id_agree", "no"] in lines and ["gate", "held_ids_agree", "no"] in lines
    g = result_json(out)["gate"]
    assert g["active_id_agree"] is False and g["held_ids_agree"] is False
    assert g["active_id_agree_reason"] is None and g["held_ids_agree_reason"] is None


def test_gate_an_index_file_that_does_not_parse_is_exit_3_and_names_no_body(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID, held=_hrows(NNO_ID, STORE_ID))
    fake.pod_files[("stamp-abc12-s0", "/lp-stamp/not-nation-only.json")] = '{"body": "SECRETVOCAB"}'
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake)
    assert code == 3 and "gate_unreadable: stamp stamp: file not-nation-only.json" in err
    assert not out.exists()
    assert "SECRETVOCAB" not in so + err


def test_gate_output_holds_no_vocabulary_or_body(tmp_path, pol, capsys):
    _, (code, out, so, err) = _gate_held(tmp_path, pol, capsys, _hrows(NNO_ID, STORE_ID))
    assert code == 0
    for bit in ("ATL", "BDR", "CRD", "vocabulary", "nation-steward"):
        assert bit not in so + err


def test_gate_the_stamp_id_differs_is_exit_4_files_written(tmp_path, pol, capsys):
    fake = GateFake(stamp_index="index-b.json", rows=GOOD_ROWS, nb_policy=STORE_ID,
                    nb_tables={"asset_fielding": {"label": True, "rows": 4, "no_body": 2, "body": 1}})
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake)
    assert code == 4
    assert f"REFUSED: no_body_id_mismatch: ctx-a/ns-a store={STORE_ID} stamp={OTHER_ID} pep={STORE_ID}" in err
    assert result_json(out)["gate"]["result"] == "no_body_id_mismatch"
    assert (out / "census.md").exists()
    assert ["gate", "result", "no_body_id_mismatch"] in _gate_lines(so)
    assert _summary(so, "asset_fielding")[0] == "counted"


def test_gate_the_pep_id_differs_is_exit_4(tmp_path, pol, capsys):
    fake = GateFake(pep_indexes=("index-b.json",), rows=GOOD_ROWS, nb_policy=STORE_ID)
    _, (code, out, _, err) = _gate(tmp_path, pol, capsys, fake)
    assert code == 4 and "no_body_id_mismatch" in err and f"pep={OTHER_ID}" in err
    assert out.exists()


def test_gate_a_store_with_no_label_policy_row_is_exit_4_and_prints_absent(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=None)
    flags = ["--gate", "--accepted-list", str(_accepted(tmp_path, policy_ids=[POL_ID])),
             "--stamp-deployment", "stamp", "--pep-deployment", "pep"]
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake, flags=flags)
    assert code == 4 and "store=absent" in err
    assert ["gate", "no_body_id", "store", "absent"] in _gate_lines(so)
    assert result_json(out)["gate"]["store"] is None
    assert _summary(so, "label_policy") == ["absent"]


def test_gate_two_running_pep_pods_with_different_ids_is_exit_4(tmp_path, pol, capsys):
    fake = GateFake(pep_indexes=("index.json", "index-b.json"), rows=GOOD_ROWS, nb_policy=STORE_ID)
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake)
    assert code == 4 and f"pep={STORE_ID},{OTHER_ID}" in err
    assert len(result_json(out)["gate"]["reads"]) == 3


def test_gate_a_pod_that_is_not_running_is_not_read(tmp_path, pol, capsys):
    fake = GateFake(pep_indexes=("index.json", "index-b.json"), rows=GOOD_ROWS, nb_policy=STORE_ID,
                    phases={"pep-abc12-p1": "Pending"})
    _, (code, _, _, _) = _gate(tmp_path, pol, capsys, fake)
    assert code == 0
    assert not any(p == "pep-abc12-p1" for p, _ in fake.cats)


def test_gate_pass_with_a_census_gap_exits_1(tmp_path, pol, capsys):
    _, (code, out, so, _) = _gate(tmp_path, pol, capsys, rows=[asset("A1")])
    assert code == 1 and ["gate", "result", "pass"] in _gate_lines(so)
    assert result_json(out)["gate"]["result"] == "pass"


def test_gate_mismatch_beats_a_census_gap(tmp_path, pol, capsys):
    fake = GateFake(pep_indexes=("index-b.json",), rows=[asset("A1")], nb_policy=STORE_ID)
    _, (code, _, _, _) = _gate(tmp_path, pol, capsys, fake)
    assert code == 4


@pytest.mark.parametrize("flags,reason", [
    (["--gate", "--stamp-deployment", "stamp", "--pep-deployment", "pep"], "gate_needs_accepted_list"),
    (["--gate", "--accepted-list", str(ACCEPTED_FILE), "--pep-deployment", "pep"],
     "gate_needs_stamp_deployment"),
    (["--gate", "--accepted-list", str(ACCEPTED_FILE), "--stamp-deployment", "stamp"],
     "gate_needs_pep_deployment"),
    (["--stamp-deployment", "stamp"], "gate_flags_without_gate"),
    (["--pep-deployment", "pep"], "gate_flags_without_gate"),
])
def test_gate_each_argument_refusal_is_exit_3_before_anything_runs(tmp_path, capsys, flags, reason):
    fake = GateFake(rows=GOOD_ROWS)
    code, out, so, err = go(tmp_path, tmp_path / "missing-policy.json", fake, *flags, capsys=capsys)
    assert code == 3 and reason in err
    assert "policy file" not in err  # checked before the policy file loads
    assert not out.exists() and fake.calls == []


@pytest.mark.parametrize("make,needle", [
    ("no_deployment", "the deployment does not exist"),
    ("value_from", "not inline"),
    ("no_running", "no Running pod"),
    ("relative", "not an absolute path"),
    ("dotdot", "not an absolute path"),
    ("two_containers", "2 containers set OPENDDIL_LABEL_POLICY_SET"),
    ("no_env", "0 containers set OPENDDIL_LABEL_POLICY_SET"),
    ("named_missing", "the named container does not exist"),
    ("malformed_index", "policy_set_malformed"),
    ("not_nation_only", "policy_set_no_body_not_nation_only"),
    ("file_unreadable", "gate_unreadable"),
    ("duplicate_key", "policy_set_malformed"),
])
def test_gate_each_unreadable_case_is_exit_3_with_nothing_written(tmp_path, pol, capsys, make, needle):
    flags = list(GATE_FLAGS)
    kw = {}
    if make == "no_deployment":
        flags[flags.index("pep")] = "nope"
    elif make == "value_from":
        kw["pep_env"] = [{"name": "OPENDDIL_LABEL_POLICY_SET",
                          "valueFrom": {"configMapKeyRef": {"name": "x", "key": "y"}}}]
    elif make == "no_running":
        kw["phases"] = {"stamp-abc12-s0": "Pending"}
    elif make == "relative":
        kw["stamp_env"] = [{"name": "OPENDDIL_LABEL_POLICY_SET", "value": "lp-stamp/index.json"}]
    elif make == "dotdot":
        kw["stamp_env"] = [{"name": "OPENDDIL_LABEL_POLICY_SET", "value": "/lp-stamp/../index.json"}]
    elif make == "two_containers":
        kw["extra_stamp_container"] = True
    elif make == "no_env":
        kw["stamp_env"] = []
    elif make == "named_missing":
        flags[flags.index("stamp")] = "stamp/other"
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID, **kw)
    if make == "malformed_index":
        fake.pod_files[("stamp-abc12-s0", "/lp-stamp/index.json")] = '{"policy_set": {"active": 1}}'
    elif make == "duplicate_key":
        fake.pod_files[("stamp-abc12-s0", "/lp-stamp/index.json")] = '{"policy_set": {}, "policy_set": {}}'
    elif make == "not_nation_only":
        fake.pod_files[("stamp-abc12-s0", "/lp-stamp/index.json")] = _gt("index-bad-no-body.json")
    elif make == "file_unreadable":
        del fake.pod_files[("stamp-abc12-s0", "/lp-stamp/no-body-a.json")]
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake, flags=flags)
    assert code == 3 and "gate_unreadable" in err and needle in err, err
    assert not out.exists()
    for bit in PRIVATE_BITS:
        assert bit not in err


def test_gate_every_kubectl_argv_is_a_get_or_a_cat_of_the_index_and_each_of_its_files(tmp_path, pol, capsys):
    fake, (code, _, _, _) = _gate(tmp_path, pol, capsys)
    assert code == 0
    cats = []
    for c in fake.calls:
        if c[0] != "kubectl":
            continue
        rest = c[5:]
        if rest[0] == "get":
            assert rest[1] in ("deployments", "pods") and rest[2:] == ["-o", "json"]
        elif "cat" in rest:
            assert rest[0] == "exec" and rest[2] == "-c" and rest[4:8] == ["--", "timeout", "120", "cat"]
            cats.append((rest[1], rest[3], rest[8]))
        else:
            assert "psql" in rest
    gate_cats = [c for c in cats if c[2].startswith("/lp-")]
    assert sorted(gate_cats) == sorted([("stamp-abc12-s0", "main", "/lp-stamp/index.json"),
                                        ("stamp-abc12-s0", "main", "/lp-stamp/no-body-a.json"),
                                        ("stamp-abc12-s0", "main", "/lp-stamp/not-nation-only.json"),
                                        ("pep-abc12-p0", "pep", "/lp-pep/index.json"),
                                        ("pep-abc12-p0", "pep", "/lp-pep/no-body-a.json"),
                                        ("pep-abc12-p0", "pep", "/lp-pep/not-nation-only.json")])
    # the gate reads each of the two lists once
    assert sum(1 for c in fake.calls if c[0] == "kubectl" and c[5:7] == ["get", "pods"]) == 2  # census + gate


def test_gate_no_policy_content_or_signer_in_stdout_json_or_md(tmp_path, pol, capsys):
    for n, fake in enumerate((GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID),
                              GateFake(pep_indexes=("index-b.json",), rows=GOOD_ROWS, nb_policy=STORE_ID))):
        sub = tmp_path / f"r{n}"
        sub.mkdir()
        code, out, so, err = go(sub, pol, fake, *GATE_FLAGS, capsys=capsys)
        text = so + err + (out / "census.json").read_text(encoding="utf-8") + \
            (out / "census.md").read_text(encoding="utf-8")
        for bit in PRIVATE_BITS:
            assert bit not in text, bit


def test_gate_docstring_has_the_run_list_and_the_exit_code():
    doc = " ".join(SCRIPT.read_text(encoding="utf-8").split())
    for phrase in ("GATE (D2", "no_body_id_mismatch", "Compare the SHA-256 the census prints for the accepted "
                   "list with the hash of the list the project owner signed",
                   "Activation at that tier waits until they are equal and the census exits 0",
                   "4 the gate refused: no_body_id_mismatch (the files are written)"):
        assert phrase in doc, phrase
    for f in GATE_DIR.iterdir():
        assert b"\r" not in f.read_bytes()



# --- SPEC K: the gate refuses unlabelled region tables ----------------------------------

R1, R2, R3 = cd.REGION_TABLES


def _region_list(tmp_path, region=None, name="region.json", ids=None, **over):
    nation = {"signed_by": SIGNER, "signed_at": "2026-12-03", "tables": LOGISTICS_TABLES}
    doc = {"accepted_nation_only": nation, "policy_ids": ids or [POL_ID, STORE_ID]}
    if region is not None:
        body = {"signed_by": SIGNER, "signed_at": "2026-12-04", "tables": list(region)}
        body.update(over)
        doc["accepted_region_unlabelled"] = body
    p = tmp_path / name
    p.write_text(json.dumps(doc), encoding="utf-8", newline="\n")
    return p


def _rflags(lst):
    return ["--gate", "--accepted-list", str(lst), "--stamp-deployment", "stamp", "--pep-deployment", "pep"]


def _rgate(tmp_path, pol, capsys, lst, fake=None, **kw):
    fake = fake or GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID, **kw)
    return fake, go(tmp_path, pol, fake, *_rflags(lst), capsys=capsys)


def test_k_a_file_with_both_sections_loads_and_the_region_tables_come_back(tmp_path):
    lst = _region_list(tmp_path, [R1, R3])
    assert cd.load_region_section(str(lst)) == frozenset({R1, R3})
    assert cd.load_accepted_list(str(lst))[0] == frozenset(LOGISTICS_TABLES)


def test_k_a_file_with_only_the_nation_section_has_an_empty_region_set(tmp_path):
    assert cd.load_region_section(str(_region_list(tmp_path))) == frozenset()


@pytest.mark.parametrize("table", ["asset_fielding", "no_such_table", "tactical_events"])
def test_k_a_region_section_naming_another_table_is_forbidden(tmp_path, table):
    lst = _region_list(tmp_path, [R1, table])
    for fn in (cd.load_region_section, cd.load_accepted_list):
        with pytest.raises(cd.Refusal) as e:
            fn(str(lst))
        assert "accepted_list_forbidden_table" in e.value.reason and table in e.value.reason
        assert "region section" in e.value.reason


@pytest.mark.parametrize("over,needle", [
    ({"signed_by": ""}, "accepted_list_unsigned"),
    ({"signed_by": "  "}, "accepted_list_unsigned"),
    ({"signed_at": "04-12-2026"}, "accepted_list_malformed"),
    ({"signed_at": "2026-13-45"}, "accepted_list_malformed"),
    ({"tables": []}, "accepted_list_malformed"),
    ({"tables": [R1, R1]}, "accepted_list_malformed"),
    ({"tables": [R1, 7]}, "accepted_list_malformed"),
])
def test_k_a_bad_region_section_refuses_the_whole_list(tmp_path, over, needle):
    lst = _region_list(tmp_path, [R1], **over)
    for fn in (cd.load_region_section, cd.load_accepted_list):
        with pytest.raises(cd.Refusal) as e:
            fn(str(lst))
        assert needle in e.value.reason
        assert SIGNER not in e.value.reason


def test_k_an_extra_top_level_key_is_malformed_and_names_both_shapes(tmp_path):
    doc = json.loads(_region_list(tmp_path, [R1]).read_text(encoding="utf-8"))
    doc["extra"] = {}
    p = tmp_path / "extra.json"
    p.write_text(json.dumps(doc), encoding="utf-8", newline="\n")
    with pytest.raises(cd.Refusal) as e:
        cd.load_accepted_list(str(p))
    assert "accepted_list_malformed" in e.value.reason and "accepted_region_unlabelled" in e.value.reason


def test_k_the_sha256_changes_when_only_the_region_section_changes(tmp_path):
    a = cd.load_accepted_list(str(_region_list(tmp_path, [R1], name="a.json")))[1]
    b = cd.load_accepted_list(str(_region_list(tmp_path, [R1, R2], name="b.json")))[1]
    assert a != b


def test_k_a_nation_only_policy_reads_no_region_table_and_exits_with_the_census(tmp_path, pol_nation_only, capsys):
    fake = GateFake(rows=[asset("A1")], nb_policy=STORE_ID)
    nation_id = cd.lpf.load_policy_file(str(pol_nation_only))[0].policy_id
    assert nation_id == STORE_ID  # the same id on both sides: the list has one
    lst = _region_list(tmp_path, ids=[nation_id])
    code, out, so, err = go(tmp_path, pol_nation_only, fake, *_rflags(lst), capsys=capsys)
    assert code == 0 and err == "" and fake.region_sql == []
    assert not any("rg_col" in " ".join(c) for c in fake.calls)
    assert ["gate", "region", "skipped", "nation_only_policy"] in _gate_lines(so)
    g = result_json(out)["gate"]
    assert g["region"] == {"checked": False, "tables": {}} and g["region_result"] == "pass"
    assert "skipped: nation-only policy" in (out / "census.md").read_text(encoding="utf-8")


def test_k_all_three_listed_with_no_label_columns_passes_with_the_census_exit(tmp_path, pol, capsys):
    lst = _region_list(tmp_path, [R1, R2, R3])
    _, (code, out, so, err) = _rgate(tmp_path, pol, capsys, lst, region_cols={})
    assert code == 0 and err == ""
    lines = _gate_lines(so)
    assert [["gate", "region", t, "listed"] for t in (R1, R2, R3)] == [l for l in lines if l[1] == "region"]
    assert ["gate", "region_result", "pass"] in lines
    assert lines.index(["gate", "region", R3, "listed"]) < lines.index(["gate", "region_result", "pass"])
    g = result_json(out)["gate"]
    assert g["region_result"] == "pass" and g["result"] == "pass"
    assert g["region"] == {"checked": True, "tables": {R1: "listed", R2: "listed", R3: "listed"}}
    assert f"| {R2} | listed |" in (out / "census.md").read_text(encoding="utf-8")


def test_k_all_three_listed_with_a_census_gap_still_exits_1(tmp_path, pol, capsys):
    lst = _region_list(tmp_path, [R1, R2, R3])
    _, (code, _, _, _) = _rgate(tmp_path, pol, capsys, lst, region_cols={},
                                fake=GateFake(rows=[asset("A1")], nb_policy=STORE_ID, region_cols={}))
    assert code == 1


def test_k_two_listed_one_not_is_exit_4_naming_only_that_table(tmp_path, pol, capsys):
    lst = _region_list(tmp_path, [R1, R3])
    _, (code, out, so, err) = _rgate(tmp_path, pol, capsys, lst, region_cols={})
    assert code == 4
    assert f"REFUSED: region_table_unlabelled: ctx-a/ns-a tables={R2}" in err
    assert R1 not in err and R3 not in err and "no_body_id_mismatch" not in err
    g = result_json(out)["gate"]
    assert g["region_result"] == "region_table_unlabelled" and g["result"] == "pass"
    assert g["region"]["tables"][R2] == "unlabelled"
    assert ["gate", "region_result", "region_table_unlabelled"] in _gate_lines(so)


def test_k_none_listed_one_table_with_both_label_columns(tmp_path, pol, capsys):
    cols = {R2: ["label_key", "label"], R1: [], R3: []}
    _, (code, out, so, err) = _rgate(tmp_path, pol, capsys, _region_list(tmp_path), region_cols=cols)
    assert code == 4
    assert result_json(out)["gate"]["region"]["tables"] == {R1: "unlabelled", R2: "label_column",
                                                            R3: "unlabelled"}
    assert f"tables={R1},{R3}" in err


def test_k_a_table_with_both_columns_and_also_listed_is_label_column(tmp_path, pol, capsys):
    cols = {R1: ["label_key", "label"]}
    _, (code, out, _, err) = _rgate(tmp_path, pol, capsys, _region_list(tmp_path, [R1, R2, R3]),
                                    region_cols=cols)
    assert code == 0 and result_json(out)["gate"]["region"]["tables"][R1] == "label_column"


@pytest.mark.parametrize("have", ["label_key", "label"])
def test_k_a_table_with_only_one_of_the_two_columns_is_not_label_column(tmp_path, pol, capsys, have):
    cols = {R1: [have], R2: ["label_key", "label"], R3: ["label_key", "label"]}
    _, (code, out, _, err) = _rgate(tmp_path, pol, capsys, _region_list(tmp_path), region_cols=cols)
    assert code == 4 and f"tables={R1}" in err
    assert result_json(out)["gate"]["region"]["tables"][R1] == "unlabelled"


def test_k_a_no_body_mismatch_and_a_region_refusal_together_print_both_lines(tmp_path, pol, capsys):
    fake = GateFake(pep_indexes=("index-b.json",), rows=GOOD_ROWS, nb_policy=STORE_ID, region_cols={})
    _, (code, out, so, err) = _rgate(tmp_path, pol, capsys, _region_list(tmp_path), fake=fake)
    assert code == 4
    assert "REFUSED: no_body_id_mismatch" in err and "REFUSED: region_table_unlabelled" in err
    g = result_json(out)["gate"]
    assert g["result"] == "no_body_id_mismatch" and g["region_result"] == "region_table_unlabelled"


def test_k_a_failed_region_read_is_exit_3_with_nothing_written(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID)
    fake.fail = "region"
    _, (code, out, so, err) = _rgate(tmp_path, pol, capsys, _region_list(tmp_path, [R1, R2, R3]), fake=fake)
    assert code == 3 and "gate_unreadable: store region tables" in err
    assert not out.exists()


def test_k_the_region_read_is_one_read_only_select_of_constant_names(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID)
    _rgate(tmp_path, pol, capsys, _region_list(tmp_path, [R1, R2, R3]), fake=fake)
    assert len(fake.region_sql) == 1
    sql = fake.region_sql[0]
    assert sql.startswith(cd.RO_BEGIN) and sql.rstrip().endswith(cd.RO_END)
    assert "table_schema = 'public'" in sql and all(f"'{t}'" in sql for t in cd.REGION_TABLES)
    assert not re.search(r"\b(insert|update|delete|drop|alter|create)\b", sql, re.I)


def test_k_the_signer_is_in_no_stdout_stderr_or_written_file(tmp_path, pol, capsys):
    lst = _region_list(tmp_path, [R1])
    _, (code, out, so, err) = _rgate(tmp_path, pol, capsys, lst, region_cols={})
    assert code == 4
    text = so + err + (out / "census.json").read_text(encoding="utf-8") + \
        (out / "census.md").read_text(encoding="utf-8")
    assert SIGNER not in text


# ---------------------------------------------------------------------------
# Postgres
# ---------------------------------------------------------------------------

@requires_pg
def test_pg_a_write_through_the_scripts_own_wrapper_is_refused_by_the_server():
    """The wrapper runs alone, as its own psql call (the chain's own BEGIN would
    swallow a nested one). CREATE TABLE is refused before it can leave a table."""
    dsn = __import__("os").environ["OPENDDIL_TEST_PG_DSN"]
    probe = "census_ro_probe"
    for stmt in (f"CREATE TABLE {probe} (a int)",
                 f"CREATE TABLE {probe} AS SELECT 1 AS a"):
        proc = lbv._run_psql("\\set ON_ERROR_STOP 1\n" + cd.wrap_read_only(stmt) + "\n")
        assert proc.returncode != 0, stmt
        assert "read-only transaction" in proc.stderr, proc.stderr
    gone = lbv._run_psql(f"SELECT to_regclass('{probe}') IS NULL;")
    assert gone.stdout.strip() == "t"
    # and the same text, sent the way the script sends it (one -c), reads fine
    ok = subprocess.run(["psql", "-X", "-q", "-tA", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-d", dsn, "-c",
                         cd.read_only("SELECT 'count', 1::text, '' UNION ALL SELECT 'end', '', ''")],
                        capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert ok.returncode == 0, ok.stderr
    assert cd.parse_rows(ok.stdout, 3, "probe") == [["count", "1", ""]]


@requires_pg
def test_pg_the_wrapper_with_an_insert_is_refused_in_a_table_that_exists():
    """An INSERT into a table that exists, in a psql call of its own: the table
    is made, written through the wrapper (refused), and dropped in one rolled
    back transaction that does not use the wrapper."""
    script = ("\\set ON_ERROR_STOP 1\n"
              "BEGIN;\nCREATE TABLE census_ro_probe2 (a int);\nCOMMIT;\n")
    drop = "DROP TABLE IF EXISTS census_ro_probe2;\n"
    try:
        assert lbv._run_psql(script).returncode == 0
        proc = lbv._run_psql("\\set ON_ERROR_STOP 1\n"
                             + cd.wrap_read_only("INSERT INTO census_ro_probe2 VALUES (1)") + "\n")
        assert proc.returncode != 0 and "read-only transaction" in proc.stderr
        rows = lbv._run_psql("SELECT count(*) FROM census_ro_probe2;")
        assert rows.stdout.strip() == "0"
    finally:
        lbv._run_psql(drop)


def _asset_row(id_: str, dims: dict | None) -> str:
    cols = "dims, declared_under" if dims is not None else "dims"
    vals = (f"{lbv._jb(dims)}, 'example'" if dims is not None else "NULL")
    return ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, declared_by, "
            f"declared_at, source, edge_id, owning_tier, {cols}) "
            f"VALUES ({lbv._lit(id_)}, 'u', 'ATL', ARRAY['BDR']::text[], 'owner-1', now(), 'declare', 'e1', 'edge', {vals});")


def _site_row(id_: str, kind="site", status="active", dims: dict | None = None, records="entity") -> str:
    d = "NULL" if dims is None else lbv._jb(dims)
    under = "NULL" if dims is None else "'example'"
    if kind == "exemption":
        return ("INSERT INTO site_declaration (declaration_id, kind, asset_id, declared_by, declared_at, "
                "declared_role, reason, status, edge_id, owning_tier) "
                f"VALUES ({lbv._lit(id_)}, 'exemption', 'x1', 'owner-2', now(), 'supervisor', 'r', "
                f"{lbv._lit(status)}, 'e1', 'edge');")
    return ("INSERT INTO site_declaration (declaration_id, kind, scope_kind, scope_id, records, match, "
            "originator_nation, releasable_to, declared_by, declared_at, declared_role, reason, status, "
            "edge_id, owning_tier, dims, declared_under) "
            f"VALUES ({lbv._lit(id_)}, {lbv._lit(kind)}, 'edge', 'e1', string_to_array({lbv._lit(records)}, ','), "
            f"{'NULL' if kind == 'site' else chr(39) + '{}' + chr(39) + '::jsonb'}, 'ATL', ARRAY[]::text[], "
            f"'owner-2', now(), 'supervisor', 'r', {lbv._lit(status)}, 'e1', 'edge', {d}, {under});")


PG_ASSETS = {
    "pa_null": None,
    "pa_empty_list": {"data_rights_holder": []},
    "pa_holder": {"data_rights_holder": ["H1"]},
    "pa_absent": {},
    "pa_oov": {"data_rights_holder": ["H9"]},
    "pa_shape": {"data_rights_holder": "H1"},
    "pa_undeclared": {"data_rights_holder": [], "colour": ["x"]},
}
PG_SITES = [("ps_site", "site", "active", {"data_rights_holder": ["H1"]}),
            ("ps_rule_empty", "rule", "active", {"data_rights_holder": []}),
            ("ps_rule_none", "rule", "active", None),
            ("ps_withdrawn", "site", "withdrawn", {"data_rights_holder": ["H1"]}),
            ("ps_exempt", "exemption", "active", None),
            ("ps_logistics", "site", "active", None, "logistics,spares"),
            ("ps_both", "site", "active", None, "entity,logistics")]


def _pg_setup() -> str:
    lines = [_asset_row(i, d) for i, d in PG_ASSETS.items()]
    lines += [_site_row(*r) for r in PG_SITES]
    return "\n".join(lines)


def _pg_query(select: str) -> str:
    """The script's own SELECT, run over the real chain with the rows above,
    printed the way psql -tA prints it (TAB-separated, NULL empty)."""
    rows = lbv._run(_pg_setup() + "\n" + select.rstrip(";") + ";")
    return "".join("\t".join([tag] + f) + "\n" for tag, fields in rows.items() for f in fields)


@pytest.fixture(scope="module")
def pg_reads():
    cases = {"shape": cd.SHAPE_SQL, "count_asset": cd.count_sql("asset_declaration"),
             "count_site": cd.count_sql("site_declaration"),
             "census_flag": cd.census_sql(True, True), "census_noflag": cd.census_sql(True, False)}
    return {k: _pg_query(v) for k, v in cases.items()}


class _Stub:
    """A store whose psql answers with what the real server printed."""

    def __init__(self, reads):
        self.reads = reads

    def psql(self, sql, timeouts=False):
        inner = sql[len(cd.RO_BEGIN) + 1:-len(" COMMIT;")].rstrip(";")
        for key, text in self.reads.items():
            expected = {"shape": cd.SHAPE_SQL, "count_asset": cd.count_sql("asset_declaration"),
                        "count_site": cd.count_sql("site_declaration"),
                        "census_flag": cd.census_sql(True, True),
                        "census_noflag": cd.census_sql(True, False)}[key]
            if inner == expected.rstrip(";"):
                return text
        raise AssertionError("an unexpected read: " + inner[:80])


@requires_pg
def test_pg_shape_and_counts_from_the_real_tables(pg_reads):
    kube = _Stub(pg_reads)
    assert cd.read_shape(kube, True) == {"site_table": True, "site_dims_column": True}
    assert cd.read_counts(kube, ["asset_declaration", "site_declaration"]) == \
        {"asset_declaration": len(PG_ASSETS), "site_declaration": len(PG_SITES)}


def _judged(reads, key, policy, flag):
    decls, excluded = cd.store_declarations(cd.parse_rows(reads[key], 8, "census"))
    return {(j["source"], j["id"], j["dimension"]): j["verdict"] for j in cd.judge(decls, policy, flag)}, excluded


@requires_pg
def test_pg_real_rows_give_the_verdicts_of_checks_1_to_5(pg_reads, pol):
    policy, _ = cd.lpf.load_policy_file(pol)
    got, excluded = _judged(pg_reads, "census_flag", policy, True)
    a, d = "asset_declaration", "data_rights_holder"
    assert got[(a, "pa_null", d)] == "no_value"
    assert got[(a, "pa_absent", d)] == "no_value"
    assert got[(a, "pa_empty_list", d)] == "stated"
    assert got[(a, "pa_holder", d)] == "stated"
    assert got[(a, "pa_oov", d)] == "out_of_vocabulary"
    assert got[(a, "pa_shape", d)] == "malformed"
    assert got[(a, "pa_undeclared", "colour")] == "undeclared_key" and got[(a, "pa_undeclared", d)] == "stated"
    s = "site_declaration"
    assert got[(s, "ps_site", d)] == "stated" and got[(s, "ps_rule_empty", d)] == "stated"
    assert got[(s, "ps_rule_none", d)] == "no_value"
    assert got[(s, "ps_logistics", d)] == "dims_not_carried" and got[(s, "ps_both", d)] == "no_value"
    assert not any(k[1] in ("ps_withdrawn", "ps_exempt") for k in got)
    assert excluded == {"exemption": 1, "withdrawn": 1}
    noflag, _ = _judged(pg_reads, "census_noflag", policy, False)
    assert {v for k, v in noflag.items() if k[0] == s} == {"cannot_state"}
    assert {k: v for k, v in noflag.items() if k[0] == a} == {k: v for k, v in got.items() if k[0] == a}


@requires_pg
def test_pg_a_site_row_with_no_dims_column_reads_without_the_flag(pg_reads):
    # the no-flag census never names site_declaration.dims, so it reads on a table without it
    assert "dims" not in cd.census_sql(True, False).split("'site'")[1].split("FROM")[0]


class _PgRun(Fake):
    """The fake cluster, with every psql call sent to a real server: the argv
    the script built, after the pod, run here with the test's own connection."""

    def __init__(self, dsn, deployments):
        super().__init__((), deployments)
        self.dsn, self.sqls = dsn, []

    def _psql(self, sql):
        self.sqls.append(sql)
        return _psql_at(self.dsn, sql)


def _psql_at(dsn, sql):
    return subprocess.run(["psql", "-X", "-q", "-tA", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-d", dsn, "-c", sql],
                          capture_output=True, text=True, encoding="utf-8", timeout=120)


def _state_of_every_table(dsn) -> dict:
    """{table: (row count, md5 of all rows)} for every table in the database."""
    def one(sql):
        p = _psql_at(dsn, sql)
        assert p.returncode == 0, p.stderr
        return p.stdout.strip()
    names = one("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1").split()
    return {n: tuple(one(f'SELECT count(*), md5(coalesce(string_agg(t::text, chr(10) ORDER BY t::text), \'\')) '
                         f'FROM "public"."{n}" AS t').split("\t")) for n in names}


@requires_pg
def test_pg_the_whole_script_leaves_every_table_as_it_was(tmp_path, pol, capsys):
    """The whole script, over committed rows in a database of its own: the row
    count and the content of every table are equal before and after."""
    admin = __import__("os").environ["OPENDDIL_TEST_PG_DSN"]
    name = "census_whole_script"
    dsn = admin.rsplit("/", 1)[0] + "/" + name
    assert _psql_at(admin, f"CREATE DATABASE {name}").returncode == 0
    try:
        sql = tmp_path / "setup.sql"
        sql.write_bytes(("\\set ON_ERROR_STOP 1\nBEGIN;\n" + lbv._chain(True, None) + "\n" + _pg_setup()
                         + "\nCOMMIT;\n").encode("utf-8"))
        p = subprocess.run(["psql", "-X", "-q", "-d", dsn, "-f", str(sql)],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
        assert p.returncode == 0, p.stderr
        before = _state_of_every_table(dsn)
        assert before["asset_declaration"][0] == str(len(PG_ASSETS))
        assert before["site_declaration"][0] == str(len(PG_SITES))
        run = _PgRun(dsn, ALL_DEPS)
        code, out, so, err = go(tmp_path, pol, run, "--site-dims-read", capsys=capsys)
        assert code == 1, err
        # 13: shape, counts before (2 tables), census, the asset universe (3 store tables), no-body shape and
        # counts (C-3), the held table's existence and rows, counts after (2); all READ ONLY.
        assert len(run.sqls) == 13 and all("READ ONLY" in s for s in run.sqls)
        assert _state_of_every_table(dsn) == before
        counts = {"asset_declaration": len(PG_ASSETS), "site_declaration": len(PG_SITES)}
        assert result_json(out)["row_counts"] == {"before": counts, "after": counts, "changed": []}
        assert ("asset_declaration", "pa_null", "data_rights_holder", "no_value") in listed(so)
        assert ("site_declaration", "ps_rule_none", "data_rights_holder", "no_value") in listed(so)
        assert ("site_declaration", "ps_logistics", "data_rights_holder", "dims_not_carried") in listed(so)
    finally:
        _psql_at(admin, f"DROP DATABASE IF EXISTS {name}")


@requires_pg
def test_pg_a_held_not_active_policy_makes_the_holder_awaiting_and_the_run_exit_0(tmp_path, pol_nation_only, capsys):
    """The whole script over a real label_policy_held pair: the nation-only policy active, the
    two-dimension one held. One asset states a holder; the census lists it as awaiting, exit 0."""
    admin = __import__("os").environ["OPENDDIL_TEST_PG_DSN"]
    name = "census_held_awaiting"
    dsn = admin.rsplit("/", 1)[0] + "/" + name
    assert _psql_at(admin, f"CREATE DATABASE {name}").returncode == 0
    try:
        sql = tmp_path / "setup.sql"
        sql.write_bytes(("\\set ON_ERROR_STOP 1\nBEGIN;\n" + lbv._chain(True, None) + "\n"
                         + _asset_row("pa_holder", {"data_rights_holder": ["H1"]}) + "\n"
                         + lbv._held(lbv._decl("nation_only"), True) + "\n"
                         + lbv._held(lbv._decl("nation_rights"), False) + "\nCOMMIT;\n").encode("utf-8"))
        p = subprocess.run(["psql", "-X", "-q", "-d", dsn, "-f", str(sql)],
                           capture_output=True, text=True, encoding="utf-8", timeout=180)
        assert p.returncode == 0, p.stderr
        run = _PgRun(dsn, ALL_DEPS)
        code, out, so, err = go(tmp_path, pol_nation_only, run, "--before-activation", capsys=capsys)
        assert code == 0, err
        assert all("READ ONLY" in s for s in run.sqls)
        assert listed(so) == [("asset_declaration", "pa_holder", "data_rights_holder",
                               "declared_awaiting_activation")]
        assert result_json(out)["held_awaiting_policy_ids"] == ["urn:oid:1.3.6.1.4.1.32473.2"]
    finally:
        _psql_at(admin, f"DROP DATABASE IF EXISTS {name}")


# ---------------------------------------------------------------------------
# The signed sidecar rule on the accepted list (invented name, nation and bounds)
# ---------------------------------------------------------------------------

BOX = {"name": "box-a", "nation": "ATL", "south": 1.0, "north": 3.0, "west": 2.0, "east": 4.0}
BOX_EDGES = ["edge-1"]


def _box_running(**over):
    """The DIS_NATION_RULES document of one running geofence rule, equal to BOX unless overridden."""
    g = {"south": BOX["south"], "west": BOX["west"], "north": BOX["north"], "east": BOX["east"]}
    g.update({k: over.pop(k) for k in list(over) if k in g})
    rule = {"name": BOX["name"], "nation": BOX["nation"], "match": {"geofence": g}}
    rule.update(over)
    return {"overrides": {}, "rules": [rule]}


def _box_list(tmp_path: Path, edges=None, rule_over=None, body_over=None, name="box.json") -> Path:
    rule = {**BOX, "edges": BOX_EDGES if edges is None else edges, **(rule_over or {})}
    body = {"signed_by": SIGNER, "signed_at": "2026-12-03", "rule": rule, **(body_over or {})}
    p = tmp_path / name
    p.write_text(json.dumps({"accepted_nation_only": {"signed_by": SIGNER, "signed_at": "2026-12-03",
                                                      "tables": LOGISTICS_TABLES},
                             "policy_ids": [POL_ID], "accepted_sidecar_rule": body}), encoding="utf-8", newline="\n")
    return p


def _box_run(tmp_path, pol, capsys, running, edges=None, deps=None):
    fake = Fake([], [ingest_dep(running)] if deps is None else deps)
    code, out, so, _ = go(tmp_path, pol, fake, "--accepted-list", str(_box_list(tmp_path, edges)),
                          capsys=capsys)
    return code, out, [r for r in listed(so) if r[0] == "sidecar"]


def test_a_running_rule_equal_to_the_signed_rule_is_accepted_and_exits_0(tmp_path, pol, capsys):
    code, out, got = _box_run(tmp_path, pol, capsys, _box_running())
    assert code == 0
    assert got == [("sidecar", "edge-1/rule/0", HOLDER, "sidecar_rule_accepted")]
    assert result_json(out)["accepted_list"]["sidecar_rule"] == {"name": "box-a", "edges": ["edge-1"]}
    assert result_json(out)["notes"]["accepted_sidecar_rule_not_checked_here"] == 0


@pytest.mark.parametrize("field,value", [
    ("name", "box-b"), ("nation", "BDR"), ("south", 1.5), ("north", 3.5), ("west", 2.5), ("east", 4.5)])
def test_a_running_rule_that_differs_in_one_field_is_not_accepted(tmp_path, pol, capsys, field, value):
    code, _, got = _box_run(tmp_path, pol, capsys, _box_running(**{field: value}))
    assert code == 1
    assert sorted(got) == [("sidecar", "edge-1/rule/0", HOLDER, "cannot_state"),
                           ("sidecar", "edge-1/rule/box-a", HOLDER, "accepted_rule_not_running")]


def test_the_signed_rule_on_an_edge_that_is_not_signed_is_not_accepted(tmp_path, pol, capsys):
    code, _, got = _box_run(tmp_path, pol, capsys, _box_running(), edges=["edge-9"])
    assert code == 1
    assert sorted(got) == [("sidecar", "edge-1/rule/0", HOLDER, "cannot_state"),
                           ("sidecar", "edge-9/rule/box-a", HOLDER, "accepted_rule_not_running")]


def test_a_second_running_rule_stays_cannot_state_beside_the_accepted_one(tmp_path, pol, capsys):
    running = _box_running()
    running["rules"].append({"name": "box-c", "nation": "BDR", "match": {"marking": "x"}})
    code, _, got = _box_run(tmp_path, pol, capsys, running)
    assert code == 1
    assert sorted(got) == [("sidecar", "edge-1/rule/0", HOLDER, "sidecar_rule_accepted"),
                           ("sidecar", "edge-1/rule/1", HOLDER, "cannot_state")]


def test_a_signed_rule_with_an_ingest_deployment_holding_no_rules_is_not_running(tmp_path, pol, capsys):
    code, _, got = _box_run(tmp_path, pol, capsys, {"overrides": {}, "rules": []})
    assert code == 1
    assert got == [("sidecar", "edge-1/rule/box-a", HOLDER, "accepted_rule_not_running")]


def test_a_signed_rule_is_not_checked_where_there_is_no_ingest_deployment(tmp_path, pol, capsys):
    code, out, got = _box_run(tmp_path, pol, capsys, None, deps=[MAPPER_DEP])
    assert got == []
    assert result_json(out)["notes"]["accepted_sidecar_rule_not_checked_here"] == 1


def test_an_integer_bound_equals_the_same_float_bound(tmp_path, pol, capsys):
    code, _, got = _box_run(tmp_path, pol, capsys, _box_running(south=1, north=3, west=2, east=4))
    assert code == 0
    assert got == [("sidecar", "edge-1/rule/0", HOLDER, "sidecar_rule_accepted")]


def test_a_non_geofence_match_under_the_signed_name_is_not_accepted(tmp_path, pol, capsys):
    running = _box_running()
    running["rules"][0]["match"] = {"marking": "x"}
    code, _, got = _box_run(tmp_path, pol, capsys, running)
    assert code == 1
    assert ("sidecar", "edge-1/rule/0", HOLDER, "cannot_state") in got


def test_an_override_stays_cannot_state_beside_the_signed_rule(tmp_path, pol, capsys):
    running = _box_running()
    running["overrides"] = {URN_A: "ATL"}
    code, _, got = _box_run(tmp_path, pol, capsys, running)
    assert code == 1
    assert sorted(got) == [("sidecar", f"edge-1/override/{URN_A}", HOLDER, "cannot_state"),
                           ("sidecar", "edge-1/rule/0", HOLDER, "sidecar_rule_accepted")]


def test_without_a_signed_rule_a_matching_looking_rule_is_cannot_state(tmp_path, pol, capsys):
    fake = Fake([], [ingest_dep(_box_running())])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 1
    assert ("sidecar", "edge-1/rule/0", HOLDER, "cannot_state") in listed(so)
    assert "accepted_sidecar_rule_not_checked_here" not in result_json(out)["notes"]


def test_a_list_without_the_rule_section_has_no_signed_rule(tmp_path):
    assert cd.load_sidecar_rule(str(_accepted(tmp_path))) is None


def test_the_signed_rule_loads_without_its_signer(tmp_path):
    got = cd.load_sidecar_rule(str(_box_list(tmp_path)))
    assert got == {**BOX, "edges": ["edge-1"]}
    assert cd.load_accepted_list(str(_box_list(tmp_path)))[0] == frozenset(LOGISTICS_TABLES)


@pytest.mark.parametrize("make", [
    "body_extra", "rule_extra", "rule_missing", "bool_bound", "string_bound", "nation_lower",
    "empty_name", "empty_edges", "dup_edges", "empty_edge_name", "bad_date", "rule_not_object"])
def test_a_malformed_sidecar_rule_refuses_the_whole_list_without_a_value(tmp_path, make):
    kw = {"body_over": {}, "rule_over": {}}
    if make == "body_extra":
        kw["body_over"] = {"note": "x"}
    elif make == "rule_extra":
        kw["rule_over"] = {"note": "x"}
    elif make == "rule_missing":
        kw["body_over"] = {"rule": {k: v for k, v in {**BOX, "edges": ["edge-1"]}.items() if k != "east"}}
    elif make == "bool_bound":
        kw["rule_over"] = {"south": True}
    elif make == "string_bound":
        kw["rule_over"] = {"south": "1.0"}
    elif make == "nation_lower":
        kw["rule_over"] = {"nation": "atl"}
    elif make == "empty_name":
        kw["rule_over"] = {"name": ""}
    elif make == "empty_edges":
        kw["rule_over"] = {"edges": []}
    elif make == "dup_edges":
        kw["rule_over"] = {"edges": ["edge-1", "edge-1"]}
    elif make == "empty_edge_name":
        kw["rule_over"] = {"edges": [""]}
    elif make == "bad_date":
        kw["body_over"] = {"signed_at": "03/12/2026"}
    elif make == "rule_not_object":
        kw["body_over"] = {"rule": "box-a"}
    with pytest.raises(cd.Refusal) as e:
        cd.load_sidecar_rule(str(_box_list(tmp_path, **kw)))
    assert e.value.reason.startswith("accepted_list_malformed")
    for v in ("ATL", "atl", "1.0", "2.0", "3.0", "4.0", "box-a"):
        assert v not in e.value.reason
    with pytest.raises(cd.Refusal):
        cd.load_accepted_list(str(_box_list(tmp_path, **kw)))


def test_an_unsigned_sidecar_rule_is_unsigned_not_malformed(tmp_path):
    with pytest.raises(cd.Refusal) as e:
        cd.load_sidecar_rule(str(_box_list(tmp_path, body_over={"signed_by": "  "})))
    assert e.value.reason.startswith("accepted_list_unsigned")


# --- SPEC L: the signed list names the policy ids it was signed under ---------------------

PID_TABLES = {"asset_fielding": {"label": True, "rows": 4, "no_body": 2, "body": 1}}


def _ids_list(tmp_path, ids="default", name="ids.json", drop=False):
    p = _accepted(tmp_path, name=name, policy_ids=[POL_ID] if ids == "default" else ids)
    if drop:
        doc = json.loads(p.read_text(encoding="utf-8"))
        del doc["policy_ids"]
        p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def test_l_a_list_without_policy_ids_is_refused_before_the_guard_and_writes_nothing(tmp_path, pol, capsys):
    fake = Fake([asset("A1")])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(_ids_list(tmp_path, drop=True)),
                            capsys=capsys)
    assert code == 3 and "accepted_list_policy_ids_missing" in err and "signed again" in err
    assert not out.exists() and fake.calls == [] and SIGNER not in so + err


@pytest.mark.parametrize("ids", [POL_ID, [], [1], ["2.25.1"], ["urn:oid:"], ["urn:oid:1..2"],
                                 [POL_ID, POL_ID], {"a": POL_ID}])
def test_l_each_malformed_policy_ids_shape_is_malformed(tmp_path, pol, capsys, ids):
    fake = Fake([asset("A1")])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(_ids_list(tmp_path, ids)),
                            capsys=capsys)
    assert code == 3 and "accepted_list_malformed" in err and '"policy_ids": [...]' in err
    assert not out.exists() and fake.calls == []


def test_l_load_policy_ids_returns_the_set_and_keeps_load_accepted_list_a_pair(tmp_path):
    lst = _ids_list(tmp_path, [POL_ID, STORE_ID])
    assert cd.load_policy_ids(str(lst)) == frozenset({POL_ID, STORE_ID})
    assert len(cd.load_accepted_list(str(lst))) == 2
    with pytest.raises(cd.Refusal):
        cd.load_policy_ids(str(_ids_list(tmp_path, drop=True, name="n.json")))


def test_l_the_policy_file_id_not_in_the_list_is_refused_before_the_guard(tmp_path, pol, capsys):
    fake = Fake([asset("A1")])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(_ids_list(tmp_path, [OTHER_ID])),
                            capsys=capsys)
    assert code == 3 and "accepted_list_policy_mismatch: the policy file's id is not one" in err
    assert not out.exists() and fake.calls == [] and so == ""


def test_l_list_equal_to_policy_and_store_ids_passes_and_prints_and_records_them(tmp_path, pol, capsys):
    lst = _ids_list(tmp_path, [STORE_ID, POL_ID])
    fake = Fake([asset("A1", {"data_rights_holder": []})], nb_tables=PID_TABLES, nb_policy=STORE_ID)
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(lst), capsys=capsys)
    assert code == 0 and err == ""
    sha = cd.load_accepted_list(str(lst))[1]
    assert f"summary\taccepted_list\tsha256={sha}\ttables=asset_fielding,asset_logistics_status\t" \
           f"policy_ids={STORE_ID},{POL_ID}\n" in so
    r = result_json(out)
    assert r["accepted_list_policy_ids"] == [STORE_ID, POL_ID]
    assert f"policy ids {STORE_ID}, {POL_ID}" in (out / "census.md").read_text(encoding="utf-8")


def test_l_without_a_list_there_is_no_policy_ids_key(tmp_path, pol, capsys):
    _, out, _, _ = go(tmp_path, pol, Fake(GOOD_ROWS), capsys=capsys)
    assert "accepted_list_policy_ids" not in result_json(out)


@pytest.mark.parametrize("ids,store", [
    ([POL_ID, STORE_ID, OTHER_ID], STORE_ID),   # an extra id on the list
    ([POL_ID, OTHER_ID], STORE_ID),             # the store's id differs from the list's second id
    ([POL_ID], STORE_ID),                       # the store has an id the list lacks
])
def test_l_a_set_that_differs_is_refused_with_both_sets_and_nothing_written(tmp_path, pol, capsys, ids, store):
    fake = Fake([asset("A1")], nb_tables=PID_TABLES, nb_policy=store)
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(_ids_list(tmp_path, ids)),
                            capsys=capsys)
    here = ",".join(sorted({POL_ID, store}))
    assert code == 3 and f"accepted_list_policy_mismatch: list={','.join(sorted(ids))} here={here}" in err
    assert not out.exists() and so == ""
    assert SIGNER not in so + err


def test_l_a_store_with_no_label_policy_row_makes_the_set_the_policy_id_only(tmp_path, pol, capsys):
    fake = Fake([asset("A1", {"data_rights_holder": []})])
    code, _, _, err = go(tmp_path, pol, fake, "--accepted-list", str(_ids_list(tmp_path, [POL_ID])),
                         capsys=capsys)
    assert code == 0 and err == ""
    fake = Fake([asset("A1")])
    (tmp_path / "b").mkdir()
    code, out, so, err = go(tmp_path / "b", pol, fake, "--accepted-list",
                            str(_ids_list(tmp_path, [POL_ID, OTHER_ID], name="two.json")), capsys=capsys)
    assert code == 3 and f"list={POL_ID},{OTHER_ID} here={POL_ID}" in err
    assert not out.exists() and so == ""


def test_l_with_the_gate_a_mismatching_list_is_exit_3_and_the_gate_never_runs(tmp_path, pol, capsys):
    lst = _ids_list(tmp_path, [POL_ID, OTHER_ID])
    flags = ["--gate", "--accepted-list", str(lst), "--stamp-deployment", "stamp", "--pep-deployment", "pep"]
    fake, (code, out, so, err) = _gate(tmp_path, pol, capsys, flags=flags)
    assert code == 3 and "accepted_list_policy_mismatch" in err and "no_body_id_mismatch" not in err
    assert not out.exists() and so == ""
    assert not any(c[:2] == ["kubectl", "exec"] and "cat" in c for c in fake.calls)  # no pod file read
    assert not any("rg_col" in " ".join(c) for c in fake.calls)  # the region read of the gate never ran


def test_l_the_printed_sha256_changes_when_only_policy_ids_changes(tmp_path, pol, capsys):
    shas = []
    for n, ids in enumerate(([POL_ID], [POL_ID, STORE_ID])):
        d = tmp_path / str(n)
        d.mkdir()
        fake = Fake([asset("A1", {"data_rights_holder": []})], nb_tables=PID_TABLES,
                    nb_policy=STORE_ID if STORE_ID in ids else None)
        lst = _ids_list(d, ids)
        _, _, so, _ = go(d, pol, fake, "--accepted-list", str(lst), capsys=capsys)
        shas.append(re.search(r"summary\taccepted_list\tsha256=([0-9a-f]{64})", so).group(1))
    assert shas[0] != shas[1]


# ---------------------------------------------------------------------------
# Undeclared assets: U(store) minus Declared(store), and the signed exceptions
# ---------------------------------------------------------------------------

FULL = {"data_rights_holder": ["H1"]}


def _ua(out):
    return {f["asset_id"]: f for f in result_json(out)["undeclared_assets"]["findings"]}


def _exc_list(tmp_path, assets=None, name="exc.json", ids=None, **over):
    body = {"signed_by": SIGNER, "signed_at": "2026-12-17",
            "assets": [{"asset_id": "dis:2:1:1003", "reason": "a test reason"}] if assets is None else assets}
    body.update(over)
    p = tmp_path / name
    p.write_text(json.dumps({"accepted_nation_only": {"signed_by": SIGNER, "signed_at": "2026-12-03",
                                                      "tables": LOGISTICS_TABLES},
                             "accepted_undeclared_assets": body,
                             "policy_ids": ids or [POL_ID]}), encoding="utf-8", newline="\n")
    return p


def test_u_four_findings_with_seen_in_for_registry_telemetry_cm_and_all_three(tmp_path, pol, capsys):
    fake = Fake([asset("D1", FULL)], registry=[("R1", "edge-1"), ("ALL", "edge-2"), ("D1", "edge-1")],
                telemetry=["T1", "ALL", "D1"], cm=["C1", "ALL"])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 1
    f = _ua(out)
    assert set(f) == {"R1", "T1", "C1", "ALL"}
    assert f["R1"] == {"asset_id": "R1", "verdict": "asset_undeclared", "seen_in": ["registry"],
                       "registry_edge": "edge-1", "observed_edge": ""}
    assert f["T1"]["seen_in"] == ["telemetry"] and f["T1"]["registry_edge"] == ""
    assert f["C1"]["seen_in"] == ["cm"]
    assert f["ALL"]["seen_in"] == ["registry", "telemetry", "cm"] and f["ALL"]["registry_edge"] == "edge-2"
    r = result_json(out)["undeclared_assets"]
    assert r["counts_by_seen_in"] == {"registry": 2, "telemetry": 2, "cm": 2}
    assert "undeclared_asset\tR1\tasset_undeclared\tregistry\tedge-1\t-\n" in so
    assert "undeclared_asset\tALL\tasset_undeclared\tregistry,telemetry,cm\tedge-2\t-\n" in so
    assert "## Undeclared assets" in (out / "census.md").read_text(encoding="utf-8")


def test_u_an_undeclared_asset_shows_its_assigned_and_observed_edge_in_every_form(tmp_path, pol, capsys):
    fake = Fake([asset("D1", FULL)], registry=[("R1", "edge-unspecified", "edge-01")])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 1
    f = _ua(out)["R1"]
    assert f["registry_edge"] == "edge-unspecified" and f["observed_edge"] == "edge-01"
    assert "undeclared_asset\tR1\tasset_undeclared\tregistry\tedge-unspecified\tedge-01\n" in so
    md = (out / "census.md").read_text(encoding="utf-8")
    assert "| asset_id | verdict | seen_in | registry_edge | observed_edge |" in md
    assert "| R1 | asset_undeclared | registry | edge-unspecified | edge-01 |" in md


def test_u_an_asset_seen_only_in_telemetry_has_both_edges_empty(tmp_path, pol, capsys):
    fake = Fake([asset("D1", FULL)], telemetry=["T1"])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    f = _ua(out)["T1"]
    assert f["registry_edge"] == "" and f["observed_edge"] == ""
    assert "undeclared_asset\tT1\tasset_undeclared\ttelemetry\t-\t-\n" in so
    assert "| T1 | asset_undeclared | telemetry | - | - |" in (out / "census.md").read_text(encoding="utf-8")


def test_u_no_universe_gives_no_findings_and_the_key_is_present(tmp_path, pol, capsys):
    code, out, _, _ = go(tmp_path, pol, Fake([asset("A1", FULL)]), capsys=capsys)
    assert code == 0
    assert result_json(out)["undeclared_assets"]["findings"] == []


def test_u_a_declared_asset_with_complete_dims_is_no_finding(tmp_path, pol, capsys):
    fake = Fake([asset("D1", FULL)], registry=[("D1", "e")], telemetry=["D1"], cm=["D1"])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 0 and _ua(out) == {} and "asset_undeclared" not in so


def test_u_a_declared_asset_missing_a_dimension_has_its_existing_verdict_only(tmp_path, pol, capsys):
    fake = Fake([asset("D1", None)], registry=[("D1", "e")], telemetry=["D1"])
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 1 and _ua(out) == {}
    assert ("asset_declaration", "D1", "data_rights_holder", "no_value") in listed(so)
    assert "asset_undeclared" not in so


def test_u_a_file_row_asset_with_no_declaration_is_both_file_assets_row_and_undeclared(tmp_path, pol, capsys):
    fake = Fake([], [MAPPER_DEP], registry=[("fa", "e")], files={"/ontology/releasability.yaml": json.dumps(
        {"assets": {"fa": {"originator_nation": "ATL"}}})})
    code, out, so, _ = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 1
    assert ("file_assets_row", "fa", "data_rights_holder", "cannot_state") in listed(so)
    assert _ua(out)["fa"]["verdict"] == "asset_undeclared"


def test_u_an_excepted_id_is_undeclared_accepted_and_exits_0_with_nothing_else_open(tmp_path, pol, capsys):
    fake = Fake([asset("D1", FULL)], registry=[("dis:2:1:1003", "e1")], telemetry=["D1"])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(_exc_list(tmp_path)), capsys=capsys)
    assert code == 0 and err == ""
    assert _ua(out)["dis:2:1:1003"]["verdict"] == "undeclared_accepted"
    assert "undeclared_asset\tdis:2:1:1003\tundeclared_accepted\tregistry\te1\t-\n" in so
    assert "a test reason" not in so + (out / "census.json").read_text(encoding="utf-8")
    assert SIGNER not in so + (out / "census.json").read_text(encoding="utf-8")


def test_u_an_exception_does_not_excuse_another_id_or_another_gap(tmp_path, pol, capsys):
    fake = Fake([asset("D1", None)], registry=[("dis:2:1:1003", "e1"), ("other", "e1")])
    code, out, _, _ = go(tmp_path, pol, fake, "--accepted-list", str(_exc_list(tmp_path)), capsys=capsys)
    assert code == 1 and _ua(out)["other"]["verdict"] == "asset_undeclared"
    fake = Fake([asset("D1", FULL)], registry=[("dis:2:1:1003", "e1"), ("other", "e1")])
    (tmp_path / "b").mkdir()
    code, *_ = go(tmp_path / "b", pol, fake, "--accepted-list", str(_exc_list(tmp_path)), capsys=capsys)
    assert code == 1


def test_u_an_exception_for_a_declared_or_unknown_id_is_exception_unused_and_does_not_fail(tmp_path, pol, capsys):
    lst = _exc_list(tmp_path, [{"asset_id": "D1", "reason": "r"}, {"asset_id": "ghost", "reason": "r"}])
    fake = Fake([asset("D1", FULL)], registry=[("D1", "e")])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(lst), capsys=capsys)
    assert code == 0 and err == ""
    assert "undeclared_asset\tD1\texception_unused\tdeclared\t-\n" in so
    assert "undeclared_asset\tghost\texception_unused\tunknown_here\t-\n" in so
    assert result_json(out)["undeclared_assets"]["exception_unused"] == [
        {"asset_id": "D1", "why": "declared"}, {"asset_id": "ghost", "why": "unknown_here"}]


@pytest.mark.parametrize("make", ["extra_key", "asset_extra_key", "empty_reason", "reason_513", "bad_id",
                                  "long_id", "dup_id", "unsigned", "empty_assets", "no_reason", "not_a_list"])
def test_u_each_malformed_exception_section_is_exit_3_and_writes_nothing(tmp_path, pol, capsys, make):
    a = {"asset_id": "dis:2:1:1003", "reason": "r"}
    kw = {}
    if make == "extra_key":
        kw = {"note": "x"}
    elif make == "asset_extra_key":
        a["note"] = "x"
    elif make == "empty_reason":
        a["reason"] = ""
    elif make == "reason_513":
        a["reason"] = "x" * 513
    elif make == "bad_id":
        a["asset_id"] = "has space"
    elif make == "long_id":
        a["asset_id"] = "a" * 65
    elif make == "unsigned":
        kw = {"signed_by": " "}
    elif make == "no_reason":
        del a["reason"]
    assets = [] if make == "empty_assets" else "x" if make == "not_a_list" else \
        [a, dict(a)] if make == "dup_id" else [a]
    fake = Fake([asset("A1", FULL)], registry=[("dis:2:1:1003", "e")])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list",
                            str(_exc_list(tmp_path, assets, **kw)), capsys=capsys)
    assert code == 3 and "REFUSED" in err and ("accepted_list_malformed" in err or "unsigned" in err)
    assert not out.exists() and so == ""
    assert not any("kubectl" in c or "bash" in c for c in fake.calls)  # before the guard


def test_u_a_512_byte_reason_and_a_64_character_id_are_accepted(tmp_path):
    lst = _exc_list(tmp_path, [{"asset_id": "a" * 64, "reason": "x" * 512}])
    assert cd.load_undeclared_exceptions(str(lst)) == frozenset({"a" * 64})
    lst = _exc_list(tmp_path, [{"asset_id": "b", "reason": "é" * 257}], name="two.json")  # 514 bytes
    with pytest.raises(cd.Refusal):
        cd.load_undeclared_exceptions(str(lst))


def test_u_a_list_without_the_section_has_no_exceptions(tmp_path):
    assert cd.load_undeclared_exceptions(str(_accepted(tmp_path))) == frozenset()


def test_u_the_sha256_changes_when_an_exception_is_added(tmp_path):
    one = cd.load_accepted_list(str(_exc_list(tmp_path)))[1]
    two = cd.load_accepted_list(str(_exc_list(
        tmp_path, [{"asset_id": "dis:2:1:1003", "reason": "a test reason"}, {"asset_id": "x", "reason": "r"}],
        name="two.json")))[1]
    assert one != two != cd.load_accepted_list(str(_accepted(tmp_path)))[1]


def test_u_the_section_is_bound_to_the_policy_ids(tmp_path, pol, capsys):
    lst = _exc_list(tmp_path, ids=[OTHER_ID])
    fake = Fake([asset("A1", FULL)], registry=[("dis:2:1:1003", "e")])
    code, out, so, err = go(tmp_path, pol, fake, "--accepted-list", str(lst), capsys=capsys)
    assert code == 3 and "accepted_list_policy_mismatch" in err and not out.exists()


@pytest.mark.parametrize("table", [t for t, _ in cd.UNIVERSE_TABLES])
def test_u_a_missing_universe_table_is_exit_3_naming_it_and_writes_nothing(tmp_path, pol, capsys, table):
    fake = Fake([asset("A1", FULL)], no_universe_table=table)
    code, out, so, err = go(tmp_path, pol, fake, capsys=capsys)
    assert code == 3 and f"REFUSED: {table}: missing or unreadable" in err
    assert not out.exists() and so == ""


def test_u_a_universe_result_with_no_end_row_is_exit_3(tmp_path, pol, capsys):
    class NoEnd(Fake):
        def _psql(self, sql):
            return _cp("uni\tA\t\t\n") if "'uni'" in sql else super()._psql(sql)
    _refused(tmp_path, pol, NoEnd([asset("A1", FULL)]), capsys, needle="did not end as expected")


@pytest.mark.parametrize("table", [t for t, _ in cd.UNIVERSE_TABLES])
def test_u_the_universe_sql_is_one_select_in_the_read_only_wrapper(tmp_path, pol, capsys, table):
    sql = cd.universe_sql(table)
    assert cd.read_only(sql).startswith(cd.RO_BEGIN) and ";" not in sql
    assert re.match(r"\(SELECT\b", sql) and not re.search(r"\b(INSERT|UPDATE|DELETE|ALTER|DROP|CREATE|COPY)\b", sql)
    with pytest.raises(ValueError):
        cd.universe_sql("asset_declaration")
    fake = Fake([asset("A1", FULL)], registry=[("R", "e")])
    go(tmp_path, pol, fake, capsys=capsys)
    assert len(fake.universe_sql) == 3
    for q in fake.universe_sql:
        assert q.startswith(cd.RO_BEGIN + " ") and q.endswith(" COMMIT;") and q.count("BEGIN") == 1


def test_u_only_ids_table_names_and_the_registry_edge_are_printed(tmp_path, pol, capsys):
    fake = Fake([asset("D1", {"data_rights_holder": ["H1"]})], registry=[("R1", "edge-1")], telemetry=["T1"])
    code, out, so, err = go(tmp_path, pol, fake, capsys=capsys)
    text = so + err + (out / "census.json").read_text(encoding="utf-8") + (out / "census.md").read_text(encoding="utf-8")
    for v in SECRET_VALUES:
        assert v not in text, v


def test_two_held_policies_stop_a_gate_run_too(tmp_path, pol, capsys):
    fake = GateFake(rows=GOOD_ROWS, nb_policy=STORE_ID,
                    held=[(HELD_ID, False, _held_decl()), (HELD_ID2, False, _held_decl(HELD_ID2))])
    _, (code, out, so, err) = _gate(tmp_path, pol, capsys, fake)
    assert code == 3 and not out.exists()
    assert f"held_policies_several: {HELD_ID2},{HELD_ID}" in err
    assert "gate\t" not in so
