#!/usr/bin/env python3
"""List the declarations that state no value for a dimension the policy declares.

For one pending policy file: which declarations, in use at this tier, state no
value for a dimension that the policy declares (every dimension except nation)?
Activation would withhold the records they cover (ADR-0055 section 1).
DRAFT-SPEC-label-dims-site-and-census, Part A.

    python scripts/census_label_dims.py --policy FILE --helm-dir ../openddil-helm \\
        -n NS --pod POD [--site-dims-read] [--accepted-list FILE] --out DIR
        [--gate --stamp-deployment NAME[/C] --pep-deployment NAME[/C]]

SOURCES (each can label a record; only the first two can state a dimension)
    asset_declaration            id: asset_id. States a dimension in dims.
    site_declaration             active kind site or rule, when the table exists.
                                 id: declaration_id. Judged by its dims only
                                 with --site-dims-read (Part B rolled and HELD at
                                 this tier); without it every dimension is
                                 cannot_state. An exemption and a withdrawn
                                 record are not listed. One that covers only
                                 logistics or spares records is
                                 dims_not_carried with the flag.
    file assets row, file default   /ontology/releasability.yaml in the pods that
                                 mount it. cannot_state; a row is covered_by_declaration
                                 for a dimension its asset's own declaration states.
    sidecar rule or override     DIS_NATION_RULES in the ingest Deployment. An
                                 exempt override is not listed. cannot_state, except
                                 the one geofence rule the accepted list signs
                                 (sidecar_rule_accepted, on its signed edges).
    logistics sim defaults       edge defaults, site nation and sites. cannot_state; a
                                 site row labels only spares records, so with
                                 parts_availability accepted it is dims_not_carried_accepted.
The four legacy sources are read as migrate_site_declarations.py plan reads
them (openddil-contracts scripts/migrate_site_declarations.py at fb8777a,
branch lib/openddil-labels-policy): an env var that is not inline is refused.
A source the Deployments do not hold prints "not at this tier", decided from
the Deployments present and never from a failed read.

VERDICTS, one line per declaration and dimension that is not stated:
    stated             dims has the key and the policy's own check accepts it.
                       [] is a stated value.
    no_value           dims is NULL, or the key is absent or empty.
    out_of_vocabulary  a value the policy does not list.
    malformed          the wrong shape for the dimension's type.
    cannot_state       the source has no way to state a dimension.
    covered_by_declaration
                       a file assets row whose asset_declaration (same id) states
                       the dimension. Still listed; not an open gap.
    undeclared_key     dims holds a key the policy does not declare.
    declared_awaiting_activation
                       a key the policy does not declare, whose value the one policy held at
                       this tier but not active (newest label_policy_held row of that id)
                       states. There is at most one held policy: more than one is a refusal
                       (held_policies_several, exit 3). Still listed. A waiting key is an open
                       gap (exit 1) unless --before-activation says the adopted policy is held
                       but not yet active here; the summary line awaiting names the phase.
    dims_not_carried   a site declaration that covers only logistics or spares
                       records, which carry no dimension: nation alone decides
                       them. It is listed, not skipped, and it counts for exit 1, unless the accepted list covers it.
    dims_not_carried_accepted
                       the same, when every table the declaration's records reach
                       (logistics: asset_logistics_status, asset_fielding; spares:
                       parts_availability) is on --accepted-list. Still listed.
    sidecar_rule_accepted
                       a running sidecar rule equal, on name, nation, the four
                       geofence bounds and its edge, to the accepted list's signed
                       rule. Still listed; not an open gap.
    accepted_rule_not_running
                       the signed rule has no matching running rule on a signed edge
                       (id EDGE/rule/NAME, owner and date empty). An open gap. Only
                       when the sidecar source is read at this tier; else census.json
                       notes accepted_sidecar_rule_not_checked_here is 1.
Each line is source, id, dimension, verdict, owner, date (TAB-separated). No
nation, holder or vocabulary value is printed or written, and no raw dims.

READ ONLY, AND SHOWN TO BE. Every store read is one psql call whose SQL is
BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY; ... COMMIT; so the
server refuses a write. All census rows come from one such transaction. The row
count of each table read is taken in its own such transaction before and after
and printed; a difference is reported, not failed. kubectl is built by one
function that allows only get (deployments, pods) and exec (psql, or cat of a
file). Secrets are never read. The only writes are census.json and census.md
under --out, at the end, by temp file and rename.

ACCEPTED LIST (C-1, D1). --accepted-list FILE is the project owner's signed list, per
table: {"accepted_nation_only": {"signed_by", "signed_at", "tables": [...]},
"policy_ids": [...]}. "policy_ids" is required: the policy ids the list was signed under, a
non-empty array of unique urn:oid: strings. A list without it is a refusal
(accepted_list_policy_ids_missing). The list may also have a second section
"accepted_region_unlabelled" of the same shape, whose tables may only be
region_fleet_summary, region_top_factors and region_wear_trends (a bad region section
refuses the whole list). A third optional section "accepted_sidecar_rule" signs one
named geofence rule: {"signed_by", "signed_at", "rule": {"name", "nation", "south",
"north", "west", "east", "edges"}}. It excuses only a running sidecar rule equal to it
on a listed edge; a nation and bounds are never printed or written, only the name and edges. Only
asset_logistics_status, asset_fielding and parts_availability may be on it. It is
loaded after the policy file and before the cluster guard; a list that is
unreadable, malformed, unsigned, or names an unknown table or any other labelled
table is a refusal, and the whole list is checked before any of it is used. The
signer is checked and never printed or written; the sha256, tables and policy ids are printed
(summary accepted_list) and written to census.json and census.md. It excuses
dims_not_carried only. The census refuses (exit 3, accepted_list_policy_mismatch) when the
policy file's id is not among the list's ids, before the cluster guard; and, after the store
read and before anything is printed or written, when the set {policy file id, the store's
no-body id if it has a label_policy row} differs from the list's set (a store without that
row makes the set just the policy file's id). A new dimension means a new policy id, so a
new signature; --gate refuses this way before the gate runs (exit 3, not 4).

UNDECLARED ASSETS. The census also asks which assets the store knows that have no
asset_declaration row. U(store) is the ids in asset_registry, telemetry_latest_state and
asset_cm_state, each read in its own read-only transaction; a table that is missing or
cannot be read is a refusal naming it (exit 3), never "no assets". Each id in U and not in
asset_declaration is a finding {asset_id, verdict asset_undeclared, seen_in (registry,
telemetry, cm), registry_edge, observed_edge}; only ids, table names and the registry's edge ids
(assigned and observed) are printed
and written (output table undeclared_assets, with counts by seen_in). A releasability file
row is not a declaration here. A finding is an open gap (exit 1) unless the optional fourth
section "accepted_undeclared_assets": {"signed_by", "signed_at", "assets": [{"asset_id",
"reason"}]} names its id (then undeclared_accepted). Exactly those keys; asset_id matches
^[A-Za-z0-9:._-]{1,64}$ and is not repeated; reason is non-empty, at most 512 bytes; anything
else is accepted_list_malformed (exit 3, nothing written). The section is inside the file, so
the printed sha256 covers it, and it is bound to the list's policy ids like the others. An
excepted id that is declared, or that this store does not know, is printed as
exception_unused and never fails. There is no expiry date. A declared asset that states no
dimension keeps its existing verdict only.

GATE (D2, design 5.6 and 6.7). --gate, with --accepted-list, --stamp-deployment
NAME[/CONTAINER] and --pep-deployment NAME[/CONTAINER] (each repeatable), compares
the no-body policy id of the store (the label_policy row), of every Running pod of
each stamp deployment and of every Running pod of each PEP deployment. Each pod's
id is read from the no_body file of the index named by the container's inline
OPENDDIL_LABEL_POLICY_SET (an absolute path); the index and each file it names
are read, by cat through the same kubectl function, and each is parsed, not only
no_body (an index or file that cannot be read or parsed is gate_unreadable, exit 3,
where before only the no_body file was read), and the gate also prints each pod's active id (the policy id
of the index's active file) and held ids (the ids of every file in its files), beside
the store's (from label_policy_held, newest row per policy id; "absent" with no table,
or no active row), with active_id_agree and held_ids_agree lines: yes, no or "does not apply (reason)" (no
label_policy_held table; no active row, or more than one ("the store has <n> active rows"); no label_policy row; or the store's no-body policy
is not a label_policy_held row). Those
lines are reads for a person, to show a mismatch between a store written and mounts not
yet rolled; they do not change the result. The gate passes when the
store has a label_policy row and every no-body id is equal to it; otherwise the result is
no_body_id_mismatch (also when the store has no label_policy row). A file of the index
that cannot be read or parsed is gate_unreadable, naming the file, never its body. It also reads, in
one read-only call, which of the three region tables (region_fleet_summary,
region_top_factors, region_wear_trends) have both label_key and label columns; each
without them must be on the accepted list's region section, else the result is
region_table_unlabelled (a nation-only policy skips this read). A gate that
cannot read what it compares is a refusal (gate_unreadable), nothing written. It
prints the sha256 of the accepted list it read (of the whole file, so the region section
is inside it); the per-table no-body counts
print beside it, as always. Only policy ids, names and counts are printed.

BEFORE ACTIVATION. Before activation at a tier: run the census with --gate,
--accepted-list, --stamp-deployment and --pep-deployment. Compare the SHA-256 the
census prints for the accepted list with the hash of the list the project owner
signed (the file includes its policy ids). Activation at that tier waits until they are equal and the census exits 0.

NO-BODY COUNTS (C-3, design 6.7). Always, read only: label_policy present or absent,
and for each labelled table (17 of migration 20261121000000 plus failure_episodes)
its state, rows, rows with label IS NULL (no_body) and rows whose label policy is
the store's (body_under_store_id). Counts only; no nation, holder, key or body
value is read. They never change the exit code.

EXIT CODES: 0 every declaration is stated for every dimension or dims_not_carried_accepted; 1 some are not
(the list names each), or the store knows an asset with no declaration that the accepted list does not name; 3 refused, naming the source (the policy file, an
unreadable source, asset_declaration.dims absent, --site-dims-read with no
site_declaration.dims, a bad gate argument, a gate read that failed, asset_registry,
telemetry_latest_state or asset_cm_state missing or unreadable, an accepted_undeclared_assets section that is malformed), and no file is
written; 4 the gate refused: no_body_id_mismatch (the files are written), or region_table_unlabelled (also written); 78 the
cluster guard refused.
A source that cannot be read is a refusal, never an empty list. Order: parse
arguments, load the policy file, the cluster guard, then reads.

Standard library only (PyYAML is used for a releasability file that is not JSON).
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import importlib.util
import json
import os
import pathlib
import posixpath
import re
import subprocess
import sys

_HERE = pathlib.Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bf = _load("backfill_label_key_shared", "backfill_label_key.py")
lpf = _load("label_policy_files_shared", "label_policy_files.py")
from openddil_labels import admission, lk2  # noqa: E402  (lpf put scripts/vendor on sys.path)
from openddil_labels.model import Declaration, normalise_name  # noqa: E402

Refusal, run_guard = bf.Refusal, bf.run_guard
EXIT_OK, EXIT_REFUSED, EXIT_GUARD = bf.EXIT_OK, bf.EXIT_REFUSED, bf.EXIT_GUARD
EXIT_SOME = 1
EXIT_GATE = 4

STATED, NO_VALUE, OUT_OF_VOCAB = "stated", "no_value", "out_of_vocabulary"
MALFORMED, CANNOT_STATE, UNDECLARED = "malformed", "cannot_state", "undeclared_key"
AWAITING = "declared_awaiting_activation"
NOT_CARRIED = "dims_not_carried"
NOT_CARRIED_ACCEPTED = "dims_not_carried_accepted"
COVERED = "covered_by_declaration"
RULE_ACCEPTED = "sidecar_rule_accepted"
RULE_NOT_RUNNING = "accepted_rule_not_running"
VERDICTS = (STATED, NO_VALUE, OUT_OF_VOCAB, MALFORMED, CANNOT_STATE, UNDECLARED, AWAITING, NOT_CARRIED,
            NOT_CARRIED_ACCEPTED, COVERED, RULE_ACCEPTED, RULE_NOT_RUNNING)
RECORDS = frozenset({"entity", "logistics", "spares"})  # site_declaration.records
# Which tables a site declaration's record types reach. This is the census's own
# mapping (lane 03, 4 December) and is not yet in a design.
RECORD_TABLES = {"logistics": ("asset_logistics_status", "asset_fielding"),
                 "spares": ("parts_availability",)}

# The labelled tables: the 17 of migration 20261121000000, plus failure_episodes.
LABELLED_TABLES = (
    "inventory_items", "asset_cm_state", "asset_logistics_status", "telemetry_latest_state",
    "tactical_events", "asset_telemetry_windows", "parts_availability", "asset_capability_state",
    "asset_element_telemetry", "asset_element_state", "intake_records", "effector_launch",
    "effector_resupply", "munition_track", "asset_declaration", "asset_correlation",
    "asset_fielding", "failure_episodes")
# Only these three tables may be on the accepted list (project owner, D1).
# Ruled 4 December: region tables without a label are a named exception for this slice,
# not accepted for activation; each carries a rollup label or is signed onto the list.
REGION_TABLES = ("region_fleet_summary", "region_top_factors", "region_wear_trends")
GATE_REGION = "region_table_unlabelled"
ACCEPT_ALLOWED = ("asset_logistics_status", "asset_fielding", "parts_availability")

SOURCES = ("asset_declaration", "site_declaration", "file_assets_row",
           "file_default", "sidecar", "sim_defaults")
READ, NOT_HERE, NO_TABLE = "read", "not at this tier", "absent table"

# The asset universe of a store: table -> seen_in name. Constant names, never input.
UNIVERSE_TABLES = (("asset_registry", "registry"), ("telemetry_latest_state", "telemetry"),
                   ("asset_cm_state", "cm"))
ASSET_UNDECLARED, UNDECLARED_ACCEPTED, EXCEPTION_UNUSED = "asset_undeclared", "undeclared_accepted", "exception_unused"
ASSET_ID_RE = re.compile(r"[A-Za-z0-9:._-]{1,64}")  # the gateway's _ASSET_ID_RE
REASON_MAX_BYTES = 512

# --------------------------------------------------------------------------
# kubectl: one function builds every argv
# --------------------------------------------------------------------------

ALLOWED_VERBS = ("get", "exec")
GET_RESOURCES = ("deployments", "pods")
RO_BEGIN = "BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;"
RO_END = "COMMIT;"
PSQL_FLAGS = ["-q", "-U", None, "-d", None, "-v", "ON_ERROR_STOP=1", "-tA", "-F", "\t"]
REMOTE_TIMEOUT = ["timeout", "120"]  # every in-pod command runs under it
SECRET_PATHS = ("/var/run/secrets", "/run/secrets", "/etc/secrets")


def wrap_read_only(inner: str) -> str:
    """The transaction text around one statement. Not a judge of the statement."""
    return f"{RO_BEGIN} {inner.rstrip().rstrip(';')}; {RO_END}"


def read_only(select: str) -> str:
    """wrap_read_only for a single SELECT, and nothing else."""
    s = select.strip().rstrip(";")
    if not re.match(r"\(*\s*SELECT\b", s, re.I) or ";" in s:
        raise Refusal("a store read must be one SELECT statement")
    return wrap_read_only(s)


def kubectl_argv(base: list[str], verb: str, rest: list[str]) -> list[str]:
    """Every kubectl argv this script runs. Only get and exec; get only reads
    deployments or pods as json; exec only runs psql in one read-only
    transaction, or cat of one file that is not a secrets path."""
    if verb not in ALLOWED_VERBS:
        raise Refusal(f"kubectl {verb} is not allowed: only {', '.join(ALLOWED_VERBS)}")
    if verb == "get":
        if len(rest) != 3 or rest[0] not in GET_RESOURCES or rest[1:] != ["-o", "json"]:
            raise Refusal("kubectl get reads only deployments or pods, as json")
        return base + ["get"] + rest
    if "--" not in rest:
        raise Refusal("kubectl exec needs a command after --")
    i = rest.index("--")
    head, cmd = rest[:i], rest[i + 1:]
    if not (len(head) == 1 or (len(head) == 3 and head[1] == "-c")):
        raise Refusal("kubectl exec takes a pod and optionally -c container")
    if not cmd:
        raise Refusal("kubectl exec needs a command after --")
    if cmd[0] == "psql":
        flags = cmd[1:-2]
        if (len(cmd) != 13 or cmd[-2] != "-c"
                or [f for f, g in zip(flags, PSQL_FLAGS) if g is not None and f != g]
                or len(flags) != len(PSQL_FLAGS)):
            raise Refusal("kubectl exec psql has an unexpected argument list")
        sql = cmd[-1]
        if not (sql.startswith(RO_BEGIN + " ") and sql.endswith(" " + RO_END)):
            raise Refusal("psql runs only inside the read-only transaction")
        return base + ["exec"] + head + ["--"] + REMOTE_TIMEOUT + cmd
    if cmd[0] == "cat":
        if len(cmd) != 2 or not cmd[1].startswith("/") or ".." in cmd[1].split("/") \
                or any(cmd[1].startswith(p) for p in SECRET_PATHS):
            raise Refusal("kubectl exec cat reads one file path, never a secrets path")
        return base + ["exec"] + head + ["--"] + REMOTE_TIMEOUT + cmd
    raise Refusal("kubectl exec runs only psql or cat")


class ReadKube(bf.Kube):
    """backfill_label_key.Kube with every argv built by kubectl_argv."""

    def argv(self, sql: str, timeouts: bool = False) -> list[str]:
        flags = [self.user if f is None and i == 2 else self.db if f is None else f
                 for i, f in enumerate(PSQL_FLAGS)]
        return kubectl_argv(self.base, "exec",
                            [self.pod, "--", "psql"] + flags + ["-c", sql])

    def _run(self, verb: str, rest: list[str], what: str) -> str:
        p = self.run(kubectl_argv(self.base, verb, rest), capture_output=True, text=True)
        if p.returncode != 0:
            raise Refusal(f"{what}: {p.stderr.strip()[:300]}")
        return p.stdout

    def get_json(self, resource: str) -> dict:
        out = self._run("get", [resource, "-o", "json"], f"kubectl get {resource}")
        try:
            doc = json.loads(out)
        except ValueError:
            raise Refusal(f"kubectl get {resource}: not JSON")
        if not isinstance(doc, dict):
            raise Refusal(f"kubectl get {resource}: not an object")
        return doc

    def cat(self, pod: str, container: str, path: str) -> str:
        return self._run("exec", [pod, "-c", container, "--", "cat", path],
                         f"cat {path} in {pod}")


# --------------------------------------------------------------------------
# Store reads: SQL text and parsing
# --------------------------------------------------------------------------

TABLES = ("asset_declaration", "site_declaration")
END8 = "SELECT 'end', '', '', '', '', '', '', ''"
SHAPE_SQL = (
    "SELECT 'tbl', t, (to_regclass('public.' || t) IS NOT NULL)::text "
    "FROM unnest(ARRAY['asset_declaration', 'site_declaration']) AS t "
    "UNION ALL SELECT 'col', table_name::text, column_name::text "
    "FROM information_schema.columns WHERE table_schema = 'public' "
    "AND table_name IN ('asset_declaration', 'site_declaration') "
    "UNION ALL SELECT 'end', '', ''"
)


def count_sql(table: str) -> str:
    if table not in TABLES:
        raise ValueError(table)
    return (f"SELECT 'count', count(*)::text, '' FROM {table} "
            "UNION ALL SELECT 'end', '', ''")


def census_sql(site_table: bool, site_dims: bool) -> str:
    """Every census row, one statement. Columns: tag, id, kind, status, owner,
    date, dims (text, empty for NULL), records (comma-joined). Site dims and
    records are selected only when asked."""
    parts = ["(SELECT 'asset', asset_id, '', '', coalesce(declared_by, ''), "
             "coalesce(declared_at::text, ''), coalesce(dims::text, ''), '' "
             "FROM asset_declaration ORDER BY asset_id)"]
    if site_table:
        dims = ("coalesce(dims::text, ''), coalesce(array_to_string(records, ','), '')"
                if site_dims else "'', ''")
        parts.append("(SELECT 'site', declaration_id, kind, status, coalesce(declared_by, ''), "
                     f"coalesce(declared_at::text, ''), {dims} "
                     "FROM site_declaration ORDER BY declaration_id)")
    parts.append(END8)
    return " UNION ALL ".join(parts)


def parse_rows(out: str, width: int, what: str) -> list[list[str]]:
    """Rows of a read, without its end row. No end row, a row of the wrong
    width, or two end rows is a refusal: an empty result is never assumed."""
    lines = out.replace("\r", "").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    rows, ends = [], 0
    for n, line in enumerate(lines, 1):
        f = line.split("\t")
        if len(f) != width:
            raise Refusal(f"{what}: result line {n} has {len(f)} fields, not {width}")
        if f[0] == "end":
            ends += 1
        else:
            rows.append(f)
    if ends != 1:
        raise Refusal(f"{what}: the result did not end as expected")
    return rows


def store_read(kube: ReadKube, select: str, width: int, what: str) -> list[list[str]]:
    return parse_rows(kube.psql(read_only(select)), width, what)


def read_shape(kube: ReadKube, site_dims_read: bool) -> dict:
    rows = store_read(kube, SHAPE_SQL, 3, "store shape")
    tbl = {a: b == "true" for t, a, b in rows if t == "tbl"}  # boolean::text is true/false, not t/f
    cols: dict[str, set] = {}
    for t, a, b in rows:
        if t == "col":
            cols.setdefault(a, set()).add(b)
    if set(tbl) != set(TABLES):
        raise Refusal("store shape: the table list did not come back")
    if not tbl["asset_declaration"]:
        raise Refusal("asset_declaration: no such table")
    need = {"asset_declaration": {"asset_id", "declared_by", "declared_at"},
            "site_declaration": {"declaration_id", "kind", "status", "declared_by", "declared_at"}}
    if site_dims_read:
        need["site_declaration"].add("records")
    for t in TABLES:
        if tbl[t] and need[t] - cols.get(t, set()):
            raise Refusal(f"{t}: missing column(s) " + ", ".join(sorted(need[t] - cols.get(t, set()))))
    if "dims" not in cols.get("asset_declaration", set()):
        raise Refusal("asset_declaration.dims is absent (migration 20261202000000 is not applied)")
    if site_dims_read and "dims" not in cols.get("site_declaration", set()):
        raise Refusal("--site-dims-read, but site_declaration.dims is absent "
                      "(no site_declaration table, or no dims column)")
    return {"site_table": tbl["site_declaration"],
            "site_dims_column": "dims" in cols.get("site_declaration", set())}


def universe_sql(table: str) -> str:
    """One SELECT for the distinct asset ids of one universe table. Columns: tag, id,
    registry edge id, registry observed edge id (registry only). Table names come from UNIVERSE_TABLES only."""
    if table not in dict(UNIVERSE_TABLES):
        raise ValueError(table)
    edge, observed = (("coalesce(edge_id::text, '')", "coalesce(observed_edge_id::text, '')")
                      if table == "asset_registry" else ("''", "''"))
    return (f"(SELECT 'uni', asset_id::text, {edge}, {observed} FROM {table} ORDER BY asset_id) "
            "UNION ALL SELECT 'end', '', '', ''")


def read_universe(kube: ReadKube) -> dict:
    """{asset_id: {"seen_in": [...], "registry_edge": str, "observed_edge": str}} over the three tables.
    A table that is missing or unreadable is a refusal that names it."""
    seen: dict[str, dict] = {}
    for table, name in UNIVERSE_TABLES:
        try:
            rows = store_read(kube, universe_sql(table), 4, table)
        except Refusal as r:
            raise Refusal(f"{table}: missing or unreadable ({clean(r.reason, 200)})")
        for tag, aid, edge, observed in rows:
            if tag != "uni" or not aid:
                raise Refusal(f"{table}: unexpected result")
            e = seen.setdefault(aid, {"seen_in": [], "registry_edge": "", "observed_edge": ""})
            if name not in e["seen_in"]:
                e["seen_in"].append(name)
            if name == "registry":
                e["registry_edge"] = edge
                e["observed_edge"] = observed
    return seen


def judge_undeclared(universe: dict, declared_ids: set, excepted: frozenset) -> dict:
    """Findings for U minus Declared, the accepted ones, and the unused exceptions."""
    findings = []
    for aid in sorted(set(universe) - declared_ids):
        u = universe[aid]
        findings.append({"asset_id": aid, "verdict": UNDECLARED_ACCEPTED if aid in excepted else ASSET_UNDECLARED,
                         "seen_in": [n for _t, n in UNIVERSE_TABLES if n in u["seen_in"]],
                         "registry_edge": u["registry_edge"],
                         "observed_edge": u["observed_edge"]})
    unused = [{"asset_id": a, "why": "declared" if a in declared_ids else "unknown_here"}
              for a in sorted(excepted) if a in declared_ids or a not in universe]
    return {"findings": findings, "exception_unused": unused,
            "counts_by_seen_in": {n: sum(1 for f in findings if n in f["seen_in"])
                                  for _t, n in UNIVERSE_TABLES},
            "counts_by_verdict": {v: sum(1 for f in findings if f["verdict"] == v)
                                  for v in (ASSET_UNDECLARED, UNDECLARED_ACCEPTED)}}


def read_counts(kube: ReadKube, tables: list[str]) -> dict:
    out = {}
    for t in tables:
        rows = store_read(kube, count_sql(t), 3, f"{t} row count")
        if len(rows) != 1 or not rows[0][1].isdigit():
            raise Refusal(f"{t} row count: unexpected result")
        out[t] = int(rows[0][1])
    return out


def _in_list(names) -> str:
    return ", ".join(f"'{n}'" for n in names)  # constant table names only, never input


def no_body_shape_sql() -> str:
    """Read 1 of 2: which labelled tables exist, which have a label column, and
    whether label_policy exists. Names come from LABELLED_TABLES only."""
    return (
        "SELECT 'nb_tbl', t, (to_regclass('public.' || t) IS NOT NULL)::text, '', '' "
        f"FROM unnest(ARRAY[{_in_list(LABELLED_TABLES)}]) AS t "
        "UNION ALL SELECT 'nb_col', table_name::text, column_name::text, '', '' "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        f"AND column_name = 'label' AND table_name IN ({_in_list(LABELLED_TABLES)}) "
        "UNION ALL SELECT 'nb_pol_tbl', '', (to_regclass('public.label_policy') IS NOT NULL)::text, '', '' "
        "UNION ALL SELECT 'end', '', '', '', ''")


def no_body_counts_sql(existing: list[str], with_label: set, policy_table: bool) -> str:
    """Read 2 of 2: counts only, for the tables read 1 found. Selects no nation,
    holder, key or body value."""
    parts = []
    for t in existing:
        if t not in LABELLED_TABLES:
            raise ValueError(t)
        if t in with_label:
            body = ("count(*) FILTER (WHERE label->>'policy' = "
                    "(SELECT policy_id FROM label_policy LIMIT 1))::text") if policy_table else "''"
            parts.append(f"(SELECT 'nb_cnt', '{t}', count(*)::text, "
                         f"count(*) FILTER (WHERE label IS NULL)::text, {body} FROM {t})")
        else:
            parts.append(f"(SELECT 'nb_cnt', '{t}', count(*)::text, '', '' FROM {t})")
    if policy_table:
        parts.append("(SELECT 'nb_pol', policy_id::text, '', '', '' FROM label_policy)")
    parts.append("SELECT 'end', '', '', '', ''")
    return " UNION ALL ".join(parts)


HELD_EXISTS_SQL = ("SELECT 'held_tbl', (to_regclass('public.label_policy_held') IS NOT NULL)::text, '', '' "
                   "UNION ALL SELECT 'end', '', '', ''")
HELD_SQL = ("SELECT 'held', policy_id::text, active::text, declaration::text FROM "
            "(SELECT DISTINCT ON (policy_id) policy_id, active, declaration FROM label_policy_held "
            "ORDER BY policy_id, declared_at DESC) h "
            "UNION ALL SELECT 'end', '', '', ''")


def read_held(kube: ReadKube, own_id: str) -> tuple[list[str], tuple, list | None]:
    """(ids, declarations, rows) of the policy held here and not active: the newest
    label_policy_held row per policy id, leaving out the active one and the
    policy file's own id. No table, no policies. `rows` is every newest row as
    (policy id, active), or None when the table is absent; the gate reads it. Every
    newest row's declaration is parsed, the active row's too, so an unreadable active
    declaration is also held_declaration_unreadable (exit 3); the refusal names the id
    and never the body. More than one such held id is a refusal (held_policies_several,
    exit 3) that names them: the census decides under one held policy."""
    rows = store_read(kube, HELD_EXISTS_SQL, 4, "label_policy_held shape")
    if [r[0] for r in rows] != ["held_tbl"] or rows[0][1] not in ("true", "false"):
        raise Refusal("label_policy_held shape: unexpected result")
    if rows[0][1] == "false":
        return [], (), None
    found = []
    every = []
    for tag, pid, active, text in store_read(kube, HELD_SQL, 4, "label_policy_held"):
        if tag != "held" or active not in ("true", "false"):
            raise Refusal("label_policy_held: unexpected result")
        try:
            decl = lk2.declaration_from_data(json.loads(text))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Refusal(f"{clean(pid, 64)}: held_declaration_unreadable")
        every.append((pid, active == "true"))
        if active == "false" and pid != own_id:
            found.append((pid.encode("utf-8"), pid, decl))
    found.sort(key=lambda x: x[0])
    if len(found) > 1:
        raise Refusal("held_policies_several: " + ",".join(sorted(clean(f[1], 64) for f in found))
                      + ": the census decides under one held policy; name which one is adopted")
    return [f[1] for f in found], tuple(f[2] for f in found), every


def read_no_body(kube: ReadKube) -> dict:
    rows = store_read(kube, no_body_shape_sql(), 5, "no-body shape")
    exists = {a: b == "true" for t, a, b, _c, _d in rows if t == "nb_tbl"}
    if set(exists) != set(LABELLED_TABLES):
        raise Refusal("no-body shape: the table list did not come back")
    with_label = {a for t, a, _b, _c, _d in rows if t == "nb_col"}
    policy_table = any(t == "nb_pol_tbl" and b == "true" for t, _a, b, _c, _d in rows)
    existing = [t for t in LABELLED_TABLES if exists[t]]
    got = (store_read(kube, no_body_counts_sql(existing, with_label, policy_table), 5, "no-body counts")
           if existing or policy_table else [])
    pol_ids = [a for t, a, _b, _c, _d in got if t == "nb_pol"]
    if len(pol_ids) > 1:
        raise Refusal("label_policy: more than one row")
    pid = pol_ids[0] if pol_ids else None
    cnt = {a: (b, c, d) for t, a, b, c, d in got if t == "nb_cnt"}
    if set(cnt) != set(existing):
        raise Refusal("no-body counts: the table list did not come back")

    def num(s: str) -> int:
        if not s.isdigit():
            raise Refusal("no-body counts: unexpected result")
        return int(s)

    tables = {}
    for t in LABELLED_TABLES:
        if not exists[t]:
            tables[t] = {"state": "table_absent", "rows": None, "no_body": None,
                         "body_under_store_id": None}
        elif t not in with_label:
            tables[t] = {"state": "label_column_absent", "rows": num(cnt[t][0]), "no_body": None,
                         "body_under_store_id": None}
        else:
            tables[t] = {"state": "counted", "rows": num(cnt[t][0]), "no_body": num(cnt[t][1]),
                         "body_under_store_id": num(cnt[t][2]) if pid is not None else None}
    return {"label_policy": "present" if pid is not None else "absent",
            "label_policy_id": pid, "tables": tables}


def _dims_of(text: str, what: str):
    if text == "":
        return None
    try:
        return json.loads(text)
    except ValueError:
        raise Refusal(f"{what}: dims is not JSON")


def store_declarations(rows: list[list[str]]) -> tuple[list[dict], dict]:
    """(declarations to judge, {excluded kind: n}) from census rows."""
    decls, excluded = [], {"exemption": 0, "withdrawn": 0}
    for tag, id_, kind, status, owner, date, dims, records in rows:
        if tag == "asset":
            decls.append({"source": "asset_declaration", "id": id_, "owner": owner, "date": date,
                          "can_state": True, "dims": _dims_of(dims, "asset_declaration " + id_)})
        elif tag == "site":
            if kind not in ("site", "rule", "exemption") or status not in ("active", "withdrawn"):
                raise Refusal("site_declaration: a kind or status outside the design")
            if status == "withdrawn":
                excluded["withdrawn"] += 1
            elif kind == "exemption":
                excluded["exemption"] += 1
            else:
                recs = set(records.split(",")) if records else set()
                if recs - RECORDS:
                    raise Refusal("site_declaration: a record type outside the design")
                decls.append({"source": "site_declaration", "id": id_, "owner": owner, "date": date,
                              "can_state": None, "records": recs,
                              "dims": _dims_of(dims, "site_declaration " + id_)})
        else:
            raise Refusal("census: an unexpected row tag")
    return decls, excluded


# --------------------------------------------------------------------------
# The four legacy sources (as migrate_site_declarations.py plan reads them)
# --------------------------------------------------------------------------

WATCHED_ENV = ("DIS_NATION_RULES", "LOGISTICS_SIM_SITE_NATION",
               "LOGISTICS_SIM_RELEASABILITY_EDGE_DEFAULTS",
               "LOGISTICS_SIM_RELEASABILITY_PATH", "LOGISTICS_SIM_CONFIG_PATH")


def env_of(container: dict) -> dict:
    out = {}
    for e in container.get("env") or []:
        if "value" in e:
            out[e["name"]] = e["value"]
        elif "valueFrom" in e:
            out[e["name"]] = {"valueFrom": e["valueFrom"]}
    return out


def sources_from_deployments(deps: dict) -> dict:
    """kubectl get deployments -o json -> what each workload holds. Differs from
    migrate's sources_from_pods in reading Deployments (the spec's rule for
    'not at this tier'), so a scaled-down Deployment still counts as present."""
    ingest: dict[str, str] = {}
    sims, onto, edges = [], [], set()
    for dep in deps.get("items") or []:
        name = dep["metadata"]["name"]
        for c in (((dep.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []:
            env = env_of(c)
            for k in WATCHED_ENV:
                if isinstance(env.get(k), dict):
                    raise Refusal(f"{name}/{c['name']}: {k} is not inline "
                                  f"({sorted(env[k]['valueFrom'])[0]}); read it "
                                  "and restate it inline before the census")
            edge = env.get("OPENDDIL_EDGE_ID")
            if isinstance(edge, str) and edge:
                edges.add(edge)
            if "DIS_NATION_RULES" in env:
                if not isinstance(edge, str) or not edge:
                    raise Refusal(f"{name}/{c['name']}: DIS_NATION_RULES with no OPENDDIL_EDGE_ID")
                prev = ingest.get(edge)
                if prev is not None and prev != env["DIS_NATION_RULES"]:
                    raise Refusal(f"edge {edge}: two different DIS_NATION_RULES "
                                  f"(second at {name}/{c['name']})")
                ingest[edge] = env["DIS_NATION_RULES"]
            if "LOGISTICS_SIM_CONFIG_PATH" in env:
                sims.append({"deployment": name, "container": c["name"], "env": env})
            if any(m.get("mountPath") == "/ontology" for m in c.get("volumeMounts") or []):
                onto.append((name, c["name"]))
    return {"ingest": ingest, "sim": sims, "ontology": onto, "edges": sorted(edges)}


def running_pods(pods: dict, deployment: str) -> list[str]:
    """Running pods owned (through a ReplicaSet) by the Deployment."""
    out = []
    for p in pods.get("items") or []:
        if (p.get("status") or {}).get("phase") != "Running":
            continue
        for o in (p.get("metadata") or {}).get("ownerReferences") or []:
            if o.get("kind") == "ReplicaSet" and o.get("name", "").rsplit("-", 1)[0] == deployment:
                out.append(p["metadata"]["name"])
                break
    return sorted(out)


def parse_doc(text: str, what: str) -> dict:
    """A YAML (or JSON) document that must be a mapping. JSON is read as JSON;
    anything else needs PyYAML."""
    try:
        doc = json.loads(text)
    except ValueError:
        try:
            import yaml
        except ImportError:
            raise Refusal(f"{what}: not JSON, and PyYAML is not installed to read it")
        try:
            doc = yaml.safe_load(text)
        except Exception:
            raise Refusal(f"{what}: does not parse")
    if doc is None:
        return {}
    if not isinstance(doc, dict):
        raise Refusal(f"{what}: not a mapping")
    return doc


def sim_defaults(env: dict, sim_cfg: dict, rel_doc: dict) -> dict:
    """migrate_site_declarations.sim_defaults, followed unchanged."""
    edge_defaults: dict[str, str] = {}
    raw = env.get("LOGISTICS_SIM_RELEASABILITY_EDGE_DEFAULTS")
    if raw is not None:
        for pair in filter(None, (p.strip() for p in raw.split(","))):
            edge, _, nation = pair.partition("=")
            if not edge.strip() or not nation.strip():
                raise Refusal("LOGISTICS_SIM_RELEASABILITY_EDGE_DEFAULTS: a pair does not parse")
            edge_defaults[edge.strip()] = nation.strip()
    else:
        edge_defaults = {str(k): str(v) for k, v in
                         (sim_cfg.get("releasability_edge_defaults") or {}).items()}
    site_nation = env.get("LOGISTICS_SIM_SITE_NATION", str(sim_cfg.get("site_nation") or ""))
    sites = {str(s): str((row or {}).get("nation") or "") for s, row in
             (((sim_cfg.get("parts_availability") or {}).get("sites")) or {}).items()}
    return {"edge_defaults": edge_defaults,
            "document_default": rel_doc.get("default_originator_nation"),
            "site_nation": site_nation or "", "sites": sites}


def _legacy(source: str, id_: str, owner: str = "", date: str = "") -> dict:
    return {"source": source, "id": id_, "owner": owner, "date": date,
            "can_state": False, "dims": None}


def file_declarations(rel_doc: dict) -> tuple[list[dict], list[dict]]:
    """(file assets rows, file default) as declarations that cannot state."""
    assets = rel_doc.get("assets") or {}
    if not isinstance(assets, dict):
        raise Refusal("releasability file: assets is not a mapping")
    rows = []
    for urn, row in sorted(assets.items(), key=lambda kv: str(kv[0])):
        if row is not None and not isinstance(row, dict):
            raise Refusal("releasability file: an assets row is not a mapping")
        row = row or {}
        rows.append(_legacy("file_assets_row", str(urn), str(row.get("declared_by") or ""),
                            str(row.get("declared_at") or "")))
    default = [_legacy("file_default", "file-default")] if rel_doc.get("default_originator_nation") else []
    return rows, default


def sidecar_declarations(ingest: dict) -> tuple[list[dict], int]:
    """(rules and overrides, exempt overrides left out). A rule declaration also
    carries its edge and the raw rule, for the accepted-rule match."""
    out, exempt = [], 0
    for edge in sorted(ingest):
        try:
            doc = json.loads(ingest[edge] or "{}")
        except ValueError:
            raise Refusal(f"edge {edge}: DIS_NATION_RULES is not JSON")
        if not isinstance(doc, dict):
            raise Refusal(f"edge {edge}: DIS_NATION_RULES is not an object")
        overrides, rules = doc.get("overrides") or {}, doc.get("rules") or []
        if not isinstance(overrides, dict) or not isinstance(rules, list):
            raise Refusal(f"edge {edge}: DIS_NATION_RULES has the wrong shape")
        for urn, nation in sorted(overrides.items()):
            if nation == "exempt":
                exempt += 1
            else:
                out.append(_legacy("sidecar", f"{edge}/override/{urn}"))
        for i, rule in enumerate(rules):
            out.append({**_legacy("sidecar", f"{edge}/rule/{i}"), "edge": edge, "rule": rule})
    return out, exempt


def sim_declarations(sim: dict, edges: list[str]) -> tuple[list[dict], int]:
    """The defaults in use, in migrate's precedence for each running edge, and
    each site with a nation. (declarations, edge defaults for no running edge)."""
    out = []
    for edge in edges:
        if edge in sim["edge_defaults"] or sim["document_default"] or sim["site_nation"]:
            out.append(_legacy("sim_defaults", f"edge:{edge}"))
    unused = len(set(sim["edge_defaults"]) - set(edges))
    for site, nation in sorted(sim["sites"].items()):
        if nation:
            out.append({**_legacy("sim_defaults", f"site:{site}"), "reaches": RECORD_TABLES["spares"]})
    return out, unused


def read_legacy(kube: ReadKube) -> dict:
    """The four legacy sources: {source: (state, [declarations])} plus notes."""
    found = sources_from_deployments(kube.get_json("deployments"))
    pods = kube.get_json("pods")
    state = {s: (NOT_HERE, []) for s in ("file_assets_row", "file_default", "sidecar", "sim_defaults")}
    notes = {"exempt_overrides_left_out": 0, "sim_edge_defaults_for_no_running_edge": 0}

    rel_doc: dict = {}
    if found["ontology"]:
        texts = set()
        for dep, container in found["ontology"]:
            names = running_pods(pods, dep)
            if not names:
                raise Refusal(f"/ontology/releasability.yaml: no Running pod of {dep} to read it from")
            for pod in names:
                texts.add(kube.cat(pod, container, "/ontology/releasability.yaml"))
        if len(texts) != 1:
            raise Refusal(f"/ontology/releasability.yaml differs across {len(texts)} pods; "
                          "one deployment, one file")
        rel_doc = parse_doc(texts.pop(), "/ontology/releasability.yaml")
        rows, default = file_declarations(rel_doc)
        state["file_assets_row"] = (READ, rows)
        state["file_default"] = (READ, default)

    if found["ingest"]:
        decls, notes["exempt_overrides_left_out"] = sidecar_declarations(found["ingest"])
        state["sidecar"] = (READ, decls)

    if found["sim"]:
        if len({json.dumps(s["env"], sort_keys=True) for s in found["sim"]}) > 1:
            raise Refusal("two logistics sims with different env")
        s = found["sim"][0]
        names = running_pods(pods, s["deployment"])
        if not names:
            raise Refusal(f"logistics sim: no Running pod of {s['deployment']} to read its files from")
        pod = names[0]
        cfg = parse_doc(kube.cat(pod, s["container"], s["env"]["LOGISTICS_SIM_CONFIG_PATH"]),
                        "logistics sim config")
        rel_path = s["env"].get("LOGISTICS_SIM_RELEASABILITY_PATH",
                                cfg.get("releasability_path", "/ontology/releasability.yaml"))
        sim_rel = parse_doc(kube.cat(pod, s["container"], rel_path), "logistics sim releasability file")
        try:
            sim = sim_defaults(s["env"], cfg, sim_rel)
            decls, notes["sim_edge_defaults_for_no_running_edge"] = sim_declarations(sim, found["edges"])
        except (AttributeError, TypeError, ValueError):
            raise Refusal("logistics sim defaults: do not parse")
        state["sim_defaults"] = (READ, decls)
    return {"state": state, "notes": notes}


# --------------------------------------------------------------------------
# Judging (the policy library's own value check)
# --------------------------------------------------------------------------

def checked_dimensions(policy) -> list:
    return [d for d in policy.declaration.dimensions if d.name != "nation"]


def judge_dimension(dim, dims) -> str:
    """The verdict for one dimension of one dims value (None, or parsed JSON)."""
    if dims is None:
        return NO_VALUE
    if not isinstance(dims, dict):
        return MALFORMED
    keys = []
    for k in dims:
        try:
            if isinstance(k, str) and normalise_name(k) == dim.name:
                keys.append(k)
        except ValueError:
            pass
    if not keys:
        return NO_VALUE
    if len(keys) > 1:
        return MALFORMED
    if dims[keys[0]] is None:
        return NO_VALUE
    one = Declaration("census-one", (dim,))
    res = admission.validate({keys[0]: dims[keys[0]]}, one)
    if isinstance(res, admission.Valid):
        return STATED
    if res.reason == admission.VALUE_OUT_OF_VOCABULARY:
        return OUT_OF_VOCAB
    if res.reason in (admission.DIMENSION_MISSING, admission.HIERARCHICAL_EMPTY):
        return NO_VALUE
    return MALFORMED


def undeclared_keys(policy, dims) -> list[str]:
    if not isinstance(dims, dict):
        return []
    out = []
    for k in dims:
        try:
            n = normalise_name(k) if isinstance(k, str) else None
        except ValueError:
            n = None
        if n is None or n == "nation" or policy.declaration.get(n) is None:
            out.append(k if isinstance(k, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", k)
                       else "<invalid-name>")
    return sorted(set(out))


def _check_signed(by: str, at: str, bad: Refusal) -> None:
    """Signer and date present, date YYYY-MM-DD."""
    if not by.strip() or not at.strip():
        raise Refusal("accepted_list_unsigned: signed_by or signed_at is empty")
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", at):
            raise ValueError(at)
        datetime.date.fromisoformat(at)
    except ValueError:
        raise bad


def _is_num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool)


BOUNDS = ("south", "west", "north", "east")
RULE_KEYS = {"name", "nation", "edges", *BOUNDS}


def _section_rule(body, bad: Refusal) -> dict:
    """The sidecar rule section: shape, then signer and date. Returns the rule."""
    if not isinstance(body, dict) or set(body) != {"signed_by", "signed_at", "rule"}:
        raise bad
    by, at, rule = body["signed_by"], body["signed_at"], body["rule"]
    if not (isinstance(by, str) and isinstance(at, str) and isinstance(rule, dict) and set(rule) == RULE_KEYS):
        raise bad
    name, nation, edges = rule["name"], rule["nation"], rule["edges"]
    if not (isinstance(name, str) and name.strip()
            and isinstance(nation, str) and re.fullmatch(r"[A-Z]{3}", nation)
            and all(_is_num(rule[b]) for b in BOUNDS)
            and isinstance(edges, list) and edges
            and all(isinstance(e, str) and e for e in edges) and len(set(edges)) == len(edges)):
        raise bad
    _check_signed(by, at, bad)
    return rule


def _section_tables(body, bad: Refusal) -> list:
    """The checks one section of the accepted list shares: shape, non-empty unique
    strings, signer and date present, date YYYY-MM-DD. Returns the tables."""
    if not isinstance(body, dict) or set(body) != {"signed_by", "signed_at", "tables"}:
        raise bad
    by, at, tables = body["signed_by"], body["signed_at"], body["tables"]
    if not (isinstance(by, str) and isinstance(at, str) and isinstance(tables, list)
            and tables and all(isinstance(t, str) for t in tables) and len(set(tables)) == len(tables)):
        raise bad
    _check_signed(by, at, bad)
    return tables


def _section_assets(body, bad: Refusal) -> frozenset:
    """The undeclared-asset exceptions: exactly signed_by, signed_at and assets, each
    asset exactly asset_id and reason. Returns the ids; a reason is never kept."""
    if not isinstance(body, dict) or set(body) != {"signed_by", "signed_at", "assets"}:
        raise bad
    by, at, assets = body["signed_by"], body["signed_at"], body["assets"]
    if not (isinstance(by, str) and isinstance(at, str) and isinstance(assets, list) and assets):
        raise bad
    ids = []
    for a in assets:
        if not (isinstance(a, dict) and set(a) == {"asset_id", "reason"}):
            raise bad
        aid, reason = a["asset_id"], a["reason"]
        if not (isinstance(aid, str) and ASSET_ID_RE.fullmatch(aid)
                and isinstance(reason, str) and reason.strip()
                and len(reason.encode("utf-8")) <= REASON_MAX_BYTES):
            raise bad
        ids.append(aid)
    if len(set(ids)) != len(ids):
        raise bad
    _check_signed(by, at, bad)
    return frozenset(ids)


POLICY_ID_RE = re.compile(r"urn:oid:[0-9]+(\.[0-9]+)*")


def _load_sections(path: str) -> tuple[frozenset, frozenset, str, dict | None, frozenset, frozenset]:
    try:
        raw = pathlib.Path(path).read_bytes()
        doc = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError):
        raise Refusal("accepted_list_unreadable: the accepted list is missing or not JSON")
    bad = Refusal("accepted_list_malformed: expected only "
                  '{"accepted_nation_only": {"signed_by", "signed_at", "tables"}, '
                  '"policy_ids": [...]} or that and '
                  '"accepted_region_unlabelled" of the same shape, or either with '
                  '"accepted_sidecar_rule": {"signed_by", "signed_at", "rule": {"name", "nation", '
                  '"south", "north", "west", "east", "edges"}}, or '
                  '"accepted_undeclared_assets": {"signed_by", "signed_at", "assets": [{"asset_id", "reason"}]}')
    if not isinstance(doc, dict) or "accepted_nation_only" not in doc or \
            not set(doc) <= {"accepted_nation_only", "policy_ids", "accepted_region_unlabelled",
                             "accepted_sidecar_rule", "accepted_undeclared_assets"}:
        raise bad
    if "policy_ids" not in doc:
        raise Refusal("accepted_list_policy_ids_missing: the list names no policy ids; "
                      "it must be signed again with them")
    ids = doc["policy_ids"]
    if not (isinstance(ids, list) and ids and all(isinstance(i, str) and POLICY_ID_RE.fullmatch(i) for i in ids)
            and len(set(ids)) == len(ids)):
        raise bad
    tables = _section_tables(doc["accepted_nation_only"], bad)
    region = _section_tables(doc["accepted_region_unlabelled"], bad) if "accepted_region_unlabelled" in doc else []
    rule = _section_rule(doc["accepted_sidecar_rule"], bad) if "accepted_sidecar_rule" in doc else None
    excepted = (_section_assets(doc["accepted_undeclared_assets"], bad)
                if "accepted_undeclared_assets" in doc else frozenset())
    for t in tables:
        if t not in LABELLED_TABLES:
            raise Refusal(f"accepted_list_unknown_table: {clean(t, 64)} is not a labelled table")
    for t in tables:
        if t not in ACCEPT_ALLOWED:
            raise Refusal(f"accepted_list_forbidden_table: {t} may not be on the accepted list "
                          f"(only {', '.join(ACCEPT_ALLOWED)})")
    for t in region:
        if t not in REGION_TABLES:
            raise Refusal(f"accepted_list_forbidden_table: {clean(t, 64)} may not be on the region section "
                          f"(only {', '.join(REGION_TABLES)})")
    return frozenset(tables), frozenset(region), hashlib.sha256(raw).hexdigest(), rule, frozenset(ids), excepted


def load_accepted_list(path: str) -> tuple[frozenset, str]:
    """(tables, file sha256) of the project owner's signed list (C-1). The signer
    is checked and never returned, printed or written. The optional region
    and sidecar rule sections are checked too, so a bad one refuses the whole list."""
    tables, _, sha, _, _, _ = _load_sections(path)
    return tables, sha


def load_region_section(path: str) -> frozenset:
    """The region section's tables, empty when the file has none. Every check of
    load_accepted_list runs first. The signer is never returned."""
    return _load_sections(path)[1]


def load_policy_ids(path: str) -> frozenset:
    """The policy ids the list was signed under. Every check of load_accepted_list
    runs first. The signer is never returned."""
    return _load_sections(path)[4]


def load_sidecar_rule(path: str) -> dict | None:
    """The signed sidecar rule (name, nation, the four bounds, edges), None when
    the list has no such section. Every check of load_accepted_list runs first.
    The signer is never returned."""
    return _load_sections(path)[3]


def load_undeclared_exceptions(path: str) -> frozenset:
    """The asset ids the list excepts from the undeclared-assets check, empty when the
    list has no such section. Every check of load_accepted_list runs first. The signer
    and the reasons are never returned."""
    return _load_sections(path)[5]


def rule_matches(raw, edge: str, rule: dict) -> bool:
    """A running sidecar rule is the signed one: exactly name, nation and a geofence
    match with the four numeric bounds, each equal, on a signed edge."""
    if not (isinstance(raw, dict) and set(raw) == {"name", "nation", "match"}):
        return False
    m = raw["match"]
    if not (isinstance(m, dict) and set(m) == {"geofence"}):
        return False
    g = m["geofence"]
    if not (isinstance(g, dict) and set(g) == set(BOUNDS) and all(_is_num(g[b]) for b in BOUNDS)):
        return False
    return (raw["name"] == rule["name"] and raw["nation"] == rule["nation"]
            and all(float(g[b]) == float(rule[b]) for b in BOUNDS) and edge in rule["edges"])


def not_running_rule(decls: list[dict], policy, rule: dict) -> list[dict]:
    """One accepted_rule_not_running judgment per checked dimension for each signed
    edge (sorted) that has no matching running rule declaration."""
    out = []
    for edge in sorted(rule["edges"]):
        if any(d["source"] == "sidecar" and d.get("edge") == edge and "rule" in d
               and rule_matches(d["rule"], edge, rule) for d in decls):
            continue
        out += [{"source": "sidecar", "id": f"{edge}/rule/{rule['name']}", "owner": "", "date": "",
                 "dimension": dim.name, "verdict": RULE_NOT_RUNNING} for dim in checked_dimensions(policy)]
    return out


def _held_verdict(key: str, dims, held: tuple) -> str:
    """AWAITING when the held policy (at most one; more is a refusal in read_held) declares this
    key and states its value; else UNDECLARED. A waiting key is a gap unless the run is
    --before-activation."""
    if key == "<invalid-name>":
        return UNDECLARED
    try:
        name = normalise_name(key)
    except ValueError:
        return UNDECLARED
    for h in held:
        dim = h.get(name)
        if dim is not None:
            return AWAITING if judge_dimension(dim, dims) == STATED else UNDECLARED
    return UNDECLARED


def judge(decls: list[dict], policy, site_dims_read: bool, accepted: frozenset | None = None,
          rule: dict | None = None, held: tuple = ()) -> list[dict]:
    """One judgment per declaration and dimension (plus one per undeclared key).
    With an accepted list, a dims_not_carried whose declaration reaches only
    listed tables is dims_not_carried_accepted. A declaration that cannot state
    and has "reaches" (a sim site row) is the same when all its tables are listed.
    A file assets row is covered_by_declaration, per dimension, when the
    asset_declaration with the same id states it. A sidecar rule equal to the
    signed `rule` is sidecar_rule_accepted; any other sidecar declaration is not.
    A key the policy does not declare, that a `held` declaration (held here, not
    active) declares and whose value states it, is declared_awaiting_activation."""
    dims_list = checked_dimensions(policy)
    out = []
    stated_by = {d["id"]: {x.name for x in dims_list if judge_dimension(x, d["dims"]) == STATED}
                 for d in decls if d["source"] == "asset_declaration"}
    for d in decls:
        can = d["can_state"]
        if can is None:
            can = site_dims_read
        # Only an entity record carries a dimension (spec Part C1).
        judged_site = d["can_state"] is None and can
        if judged_site and not d["records"]:
            raise Refusal("site_declaration: a site or rule with no record type")
        not_carried = judged_site and "entity" not in d["records"]
        nc = NOT_CARRIED
        if not_carried and accepted is not None:
            reached = {t for r in d["records"] for t in RECORD_TABLES.get(r, ())}
            if reached and reached <= accepted:
                nc = NOT_CARRIED_ACCEPTED
        rule_ok = (rule is not None and d["source"] == "sidecar" and "rule" in d
                   and rule_matches(d["rule"], d["edge"], rule))
        reaches = d.get("reaches") or ()
        reach_ok = (not can and accepted is not None and bool(reaches)
                    and all(t in accepted for t in reaches))
        base = {"source": d["source"], "id": d["id"], "owner": d["owner"], "date": d["date"]}
        for dim in dims_list:
            if rule_ok:
                v = RULE_ACCEPTED
            elif not_carried:
                v = nc
            elif can:
                v = judge_dimension(dim, d["dims"])
            elif d["source"] == "file_assets_row" and dim.name in stated_by.get(d["id"], ()):
                v = COVERED
            else:
                v = NOT_CARRIED_ACCEPTED if reach_ok else CANNOT_STATE
            out.append({**base, "dimension": dim.name, "verdict": v})
        if can:
            for k in undeclared_keys(policy, d["dims"]):
                out.append({**base, "dimension": k, "verdict": _held_verdict(k, d["dims"], held)})
    return out


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

def clean(s, limit: int = 120) -> str:
    s = re.sub(r"[\x00-\x1f\x7f]", " ", str(s)).strip()
    return (s[:limit] or "-")


def line_of(j: dict) -> str:
    return "\t".join(clean(j[k]) for k in ("source", "id", "dimension", "verdict", "owner", "date"))


def build_result(policy, sha: str, site_dims_read: bool, store: dict, judgments: list[dict],
                 declared: dict, before: dict, after: dict, notes: dict,
                 accepted: tuple | None = None, no_body: dict | None = None,
                 rule: dict | None = None, policy_ids: frozenset | None = None) -> dict:
    sources = {}
    for s in SOURCES:
        st = store["state"][s]
        js = [j for j in judgments if j["source"] == s]
        verdicts = {v: sum(1 for j in js if j["verdict"] == v) for v in VERDICTS}
        sources[s] = {"state": st, "declarations": declared.get(s, 0),
                      "verdicts": {k: n for k, n in sorted(verdicts.items()) if n}}
    by_verdict = {v: sum(1 for j in judgments if j["verdict"] == v) for v in VERDICTS}
    not_stated = sorted((j for j in judgments if j["verdict"] != STATED),
                        key=lambda j: (j["source"], j["id"], j["dimension"], j["verdict"]))
    return {
        "policy_id": policy.policy_id, "policy_sha256": sha,
        "site_dims_read": site_dims_read,
        "dimensions_checked": [d.name for d in checked_dimensions(policy)],
        "sources": sources,
        "counts_by_verdict": {k: n for k, n in sorted(by_verdict.items()) if n},
        "not_stated": [{k: j[k] for k in ("source", "id", "dimension", "verdict", "owner", "date")}
                       for j in not_stated],
        "row_counts": {"before": before, "after": after,
                       "changed": sorted(t for t in before if before[t] != after.get(t))},
        "notes": notes,
        "accepted_list": (None if accepted is None else
                          {"sha256": accepted[1], "tables": sorted(accepted[0]),
                           **({"sidecar_rule": {"name": rule["name"], "edges": sorted(rule["edges"])}}
                              if rule else {})}),
        "no_body": no_body,
        **({"accepted_list_policy_ids": sorted(policy_ids)} if accepted is not None and policy_ids else {}),
    }


def result_md(r: dict) -> str:
    lines = ["# Label dimension census", "",
             f"Policy `{r['policy_id']}`, file sha256 `{r['policy_sha256']}`. "
             f"Site declarations judged by their dims: {'yes' if r['site_dims_read'] else 'no'}.",
             f"Dimensions checked: {', '.join(r['dimensions_checked']) or 'none (nation only)'}.", "",
             "## Counts", "", "| source | state | declarations | verdicts |", "|---|---|---|---|"]
    for s, v in r["sources"].items():
        verdicts = ", ".join(f"{k} {n}" for k, n in v["verdicts"].items()) or "-"
        lines.append(f"| {s} | {v['state']} | {v['declarations']} | {verdicts} |")
    al = r.get("accepted_list")
    lines += ["", "Accepted list (signed, C-1): " + (
        f"file sha256 `{al['sha256']}`, tables {', '.join(al['tables'])}"
        + (f", policy ids {', '.join(r['accepted_list_policy_ids'])}." if r.get("accepted_list_policy_ids") else ".") if al else "none given.")]
    lines += ["", "Row counts before and after: " + (
        "changed for " + ", ".join(r["row_counts"]["changed"]) if r["row_counts"]["changed"] else "unchanged"),
        "", "## Not stated", ""]
    if not r["not_stated"]:
        lines.append("None.")
    else:
        lines += ["| source | id | dimension | verdict | owner | date |", "|---|---|---|---|---|---|"]
        lines += ["| " + " | ".join(clean(j[k]).replace("|", "/") for k in
                                    ("source", "id", "dimension", "verdict", "owner", "date")) + " |"
                  for j in r["not_stated"]]
    ua = r.get("undeclared_assets")
    if ua:
        lines += ["", "## Undeclared assets", "",
                  "Seen in: " + ", ".join(f"{n} {c}" for n, c in ua["counts_by_seen_in"].items()) + ".", ""]
        if ua["findings"]:
            lines += ["| asset_id | verdict | seen_in | registry_edge | observed_edge |", "|---|---|---|---|---|"]
            lines += ["| " + " | ".join([clean(f["asset_id"], 64).replace("|", "/"), f["verdict"],
                                         ",".join(f["seen_in"]),
                                         clean(f["registry_edge"], 64).replace("|", "/"),
                                         clean(f["observed_edge"], 64).replace("|", "/")]) + " |"
                      for f in ua["findings"]]
        else:
            lines.append("None.")
        if ua["exception_unused"]:
            lines += ["", "Exceptions not used: " + ", ".join(
                f"{clean(x['asset_id'], 64).replace('|', '/')} ({x['why']})" for x in ua["exception_unused"]) + "."]
    nb = r.get("no_body")
    if nb:
        lines += ["", "## Rows with no body, per labelled table", "",
                  f"label_policy: {nb['label_policy']}.", "",
                  "| table | state | rows | no_body | body_under_store_id |", "|---|---|---|---|---|"]
        for t, v in nb["tables"].items():
            lines.append(f"| {t} | {v['state']} | " + " | ".join(
                "-" if v[k] is None else str(v[k]) for k in ("rows", "no_body", "body_under_store_id")) + " |")
    g = r.get("gate")
    if g:
        lines += ["", "## Gate", "", f"Result: {g['result']}. Store no-body id: {g['store'] or 'absent'}. "
                  f"Accepted list sha256 `{g['accepted_list_sha256']}`. Context {g['context']}, "
                  f"namespace {g['namespace']}.", "",
                  "| role | deployment | container | pod | no_body_id |", "|---|---|---|---|---|"]
        lines += [f"| {x['role']} | {x['deployment']} | {x['container']} | {x['pod']} | {x['no_body_id']} |"
                  for x in g["reads"]]
        rg = g.get("region")
        if rg is not None:
            lines += ["", f"Region tables: {g['region_result']}.", ""]
            if not rg["checked"]:
                lines.append("Region check skipped: nation-only policy.")
            else:
                lines += ["| table | status |", "|---|---|"] + [f"| {t} | {v} |" for t, v in rg["tables"].items()]
    return "\n".join(lines) + "\n"


def write_files(out_dir: pathlib.Path, result: dict) -> None:
    """Both files, at the very end: temp files, then renames."""
    out_dir.mkdir(parents=True, exist_ok=True)
    texts = {"census.json": json.dumps(result, indent=2, sort_keys=True) + "\n",
             "census.md": result_md(result)}
    tmps = {}
    try:
        for name, text in texts.items():
            tmp = out_dir / (name + ".tmp")
            with open(tmp, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            tmps[name] = tmp
        for name, tmp in tmps.items():
            os.replace(tmp, out_dir / name)
    finally:
        for tmp in tmps.values():
            if tmp.exists():
                tmp.unlink()


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------

def run_census(kube: ReadKube, policy, sha: str, site_dims_read: bool, out=None,
               accepted: tuple | None = None, rule: dict | None = None,
               policy_ids: frozenset | None = None,
               excepted: frozenset = frozenset(), before_activation: bool = False) -> tuple[dict, int]:
    """Read, judge and print. A key still waiting (AWAITING) is an open gap unless
    `before_activation`. `rule` is the accepted list's signed sidecar rule;
    `policy_ids` its signed policy ids (None: no list, no check); `excepted` the
    asset ids its undeclared-assets section names."""
    out = out or sys.stdout
    shape = read_shape(kube, site_dims_read)
    tables = ["asset_declaration"] + (["site_declaration"] if shape["site_table"] else [])
    before = read_counts(kube, tables)
    rows = store_read(kube, census_sql(shape["site_table"], site_dims_read and shape["site_dims_column"]),
                      8, "census")
    decls, excluded = store_declarations(rows)
    universe = read_universe(kube)
    no_body = read_no_body(kube)
    held_ids, held, held_rows = read_held(kube, policy.policy_id)
    legacy = read_legacy(kube)
    after = read_counts(kube, tables)
    if policy_ids is not None:
        here = {policy.policy_id} | ({no_body["label_policy_id"]} if no_body["label_policy_id"] else set())
        if set(policy_ids) != here:
            raise Refusal(f"accepted_list_policy_mismatch: list={','.join(sorted(policy_ids))} "
                          f"here={','.join(sorted(here))}")

    state = {"asset_declaration": READ, "site_declaration": READ if shape["site_table"] else NO_TABLE}
    state.update({s: v[0] for s, v in legacy["state"].items()})
    for _s, (_st, ds) in legacy["state"].items():
        decls += ds
    declared: dict[str, int] = {}
    for d in decls:
        declared[d["source"]] = declared.get(d["source"], 0) + 1
    judgments = judge(decls, policy, site_dims_read, accepted[0] if accepted else None, rule, held)
    notes = {**legacy["notes"], "site_declarations_left_out": excluded}
    if rule:
        here = state["sidecar"] == READ
        if here:
            judgments += not_running_rule(decls, policy, rule)
        notes["accepted_sidecar_rule_not_checked_here"] = 0 if here else 1
    result = build_result(policy, sha, site_dims_read, {"state": state}, judgments, declared,
                          before, after, notes, accepted, no_body, rule, policy_ids)

    result["held_awaiting_policy_ids"] = sorted(held_ids)
    result["_held_rows"] = held_rows  # for the gate; main() removes it before anything is written
    ua = judge_undeclared(universe, {d["id"] for d in decls if d["source"] == "asset_declaration"}, excepted)
    result["undeclared_assets"] = ua

    if not result["dimensions_checked"]:
        out.write("the policy declares no dimension besides nation: nothing to check but undeclared keys\n")
    for j in result["not_stated"]:
        out.write(line_of(j) + "\n")
    for f in ua["findings"]:
        out.write("\t".join(["undeclared_asset", clean(f["asset_id"], 64), f["verdict"],
                             ",".join(f["seen_in"]), clean(f["registry_edge"], 64),
                             clean(f["observed_edge"], 64)]) + "\n")
    for x in ua["exception_unused"]:
        out.write(f"undeclared_asset\t{clean(x['asset_id'], 64)}\t{EXCEPTION_UNUSED}\t{x['why']}\t-\n")
    out.write("summary\tundeclared_assets\t" + "\t".join(
        f"{n}={c}" for n, c in ua["counts_by_seen_in"].items()) + "\t"
        + f"open={ua['counts_by_verdict'][ASSET_UNDECLARED]}\taccepted={ua['counts_by_verdict'][UNDECLARED_ACCEPTED]}\n")
    for s, v in result["sources"].items():
        out.write(f"summary\t{s}\t{v['state']}\tdeclarations={v['declarations']}\n")
    for t in sorted(before):
        out.write(f"summary\trows\t{t}\tbefore={before[t]}\tafter={after[t]}\n")
    for t in result["row_counts"]["changed"]:
        out.write(f"row count changed during the read: {t} {before[t]} -> {after[t]}\n")
    for t, v in no_body["tables"].items():
        dash = lambda x: "-" if x is None else x  # noqa: E731
        out.write(f"summary\tno_body\t{t}\t{v['state']}\trows={dash(v['rows'])}\t"
                  f"no_body={dash(v['no_body'])}\tbody_under_store_id={dash(v['body_under_store_id'])}\n")
    out.write(f"summary\tno_body\tlabel_policy\t{no_body['label_policy']}\n")
    closed = (NOT_CARRIED_ACCEPTED, COVERED, RULE_ACCEPTED) + ((AWAITING,) if before_activation else ())
    open_gaps = [j for j in result["not_stated"] if j["verdict"] not in closed]
    waiting = sum(1 for j in result["not_stated"] if j["verdict"] == AWAITING)
    result["phase"] = "before_activation" if before_activation else "after_activation"
    result["awaiting_count"] = waiting
    out.write(f"summary\tawaiting\t{waiting}\tphase={result['phase']}\n")
    if waiting and not before_activation:
        out.write(f"still waiting after activation: {waiting} key(s); held policy ids: "
                  f"{','.join(clean(i, 64) for i in sorted(held_ids))}\n")
    return result, (EXIT_SOME if open_gaps or ua["counts_by_verdict"][ASSET_UNDECLARED] else EXIT_OK)


# --------------------------------------------------------------------------
# The activation gate (D2)
# --------------------------------------------------------------------------

POLICY_SET_ENV = "OPENDDIL_LABEL_POLICY_SET"
GATE_PASS, GATE_MISMATCH = "pass", "no_body_id_mismatch"


def split_deployment(spec: str) -> tuple[str, str | None]:
    name, _, container = spec.partition("/")
    return name, (container or None)


def _gate_container(deps: dict, name: str, container: str | None) -> tuple[str, str]:
    """(container name, inline index path) of one named deployment."""
    found = [d for d in deps.get("items") or [] if (d.get("metadata") or {}).get("name") == name]
    if not found:
        raise Refusal("the deployment does not exist")
    cs = (((found[0].get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
    if container is not None:
        chosen = [c for c in cs if c.get("name") == container]
        if not chosen:
            raise Refusal("the named container does not exist")
    else:
        chosen = [c for c in cs if POLICY_SET_ENV in env_of(c)]
        if len(chosen) != 1:
            raise Refusal(f"{len(chosen)} containers set {POLICY_SET_ENV}; name one with NAME/CONTAINER")
    c = chosen[0]
    value = env_of(c).get(POLICY_SET_ENV)
    if value is None:
        raise Refusal(f"the container does not set {POLICY_SET_ENV}")
    if not isinstance(value, str):
        raise Refusal(f"{POLICY_SET_ENV} is not inline (valueFrom)")
    if not value.startswith("/") or ".." in value.split("/"):
        raise Refusal(f"{POLICY_SET_ENV} is not an absolute path without '..'")
    return c["name"], value


def _gate_json(text: str, reason: str):
    try:
        return json.loads(text, object_pairs_hook=lpf._no_duplicate_keys)
    except ValueError:
        raise Refusal(reason)


def gate_index(index_text: str) -> dict:
    """The index of a policy set, under load_policy_set's rules and reasons."""
    data = _gate_json(index_text, "policy_set_malformed")
    idx = data.get("policy_set") if isinstance(data, dict) and len(data) == 1 else None
    if not isinstance(idx, dict) or set(idx) != {"active", "no_body", "files"}:
        raise Refusal("policy_set_malformed")
    files = idx["files"]
    if (not isinstance(files, list) or not files or not all(lpf._plain_name(f) for f in files)
            or len(set(files)) != len(files)):
        raise Refusal("policy_set_files_malformed")
    for role in ("active", "no_body"):
        if not isinstance(idx[role], str) or idx[role] not in files:
            raise Refusal(f"policy_set_{role}_not_in_files")
    return idx


def gate_no_body_name(index_text: str) -> str:
    """The no_body file name of an index."""
    return gate_index(index_text)["no_body"]


def gate_file_id(text: str) -> str:
    """The policy id of any file of an index; no nation-only check."""
    data = _gate_json(text, "policy_set_file_malformed")
    try:
        return lpf.policy_from_data(data).policy_id
    except lpf.PolicyError:
        raise Refusal("policy_set_file_invalid")


def gate_no_body_id(text: str) -> str:
    """The policy id of a no_body file, which must declare nation and nothing else."""
    data = _gate_json(text, "policy_set_no_body_malformed")
    try:
        policy = lpf.policy_from_data(data)
    except lpf.PolicyError as exc:
        raise Refusal("policy_set_no_body_invalid: " + "; ".join(
            f"{p.member}: {p.reason}" for p in exc.problems))
    if [d.name for d in policy.declaration.dimensions] != ["nation"]:
        raise Refusal("policy_set_no_body_not_nation_only")
    return policy.policy_id


def run_gate(kube: ReadKube, store_id: str | None, accepted_sha: str, stamps: list[str],
             peps: list[str], context: str, namespace: str, out=None, held_rows=None) -> dict:
    """Read the no-body id, the active id and the held-id set of every Running pod of
    each stamp and PEP deployment and compare the no-body id with the store's. The
    active id and held ids are printed for a person; they do not change the result. The
    gate reads and parses every file of each pod's index: a file that cannot be read or
    parsed is gate_unreadable (exit 3), where before only the no_body file was read. The
    two agree lines are yes, no or "does not apply (reason)" (None in the result, with a
    reason key); they never change the pass or mismatch result.
    A read that fails is a Refusal; a mismatch is the returned result. `held_rows`
    is read_held's third value."""
    out = out or sys.stdout
    deps = kube.get_json("deployments")
    pods = kube.get_json("pods")
    reads = []
    for role, specs in (("stamp", stamps), ("pep", peps)):
        for spec in specs:
            name, want = split_deployment(spec)
            try:
                container, index = _gate_container(deps, name, want)
                names = running_pods(pods, name)
                if not names:
                    raise Refusal("no Running pod")
                for pod in names:
                    idx = gate_index(kube.cat(pod, container, index))
                    nb_path = posixpath.join(posixpath.dirname(index), idx["no_body"])
                    ids = {idx["no_body"]: gate_no_body_id(kube.cat(pod, container, nb_path))}
                    for f in idx["files"]:
                        if f in ids:
                            continue
                        try:
                            ids[f] = gate_file_id(kube.cat(pod, container, posixpath.join(posixpath.dirname(index), f)))
                        except Refusal as r:
                            raise Refusal(f"file {clean(f, 64)}: {r.reason}")
                    reads.append({"role": role, "deployment": name, "container": container, "pod": pod,
                                  "no_body_id": ids[idx["no_body"]], "active_id": ids[idx["active"]],
                                  "held_ids": sorted(set(ids.values()))})
            except Refusal as r:
                raise Refusal(f"gate_unreadable: {role} {clean(name, 64)}: {r.reason}")
    ok = store_id is not None and all(r["no_body_id"] == store_id for r in reads)
    s_active = s_held = None
    if held_rows is not None:
        actives = [p for p, a in held_rows if a]
        s_active = clean(actives[0], 120) if len(actives) == 1 else None
        s_held = sorted({clean(p, 120) for p, _a in held_rows})
    active_reason = held_reason = None
    if held_rows is None:
        active_reason = held_reason = "no label_policy_held table"
    else:
        if s_active is None:
            # more than one active row cannot happen where the schema's partial unique index
            # label_policy_held_one_active exists; it can on a store without that index
            n_active = sum(1 for _p, a in held_rows if a)
            active_reason = f"the store has {n_active} active rows" if n_active > 1 else "the store has no active row"
        if store_id is None:
            held_reason = "the store has no label_policy row"
        elif clean(store_id, 120) not in s_held:
            held_reason = f"the store's no-body policy {clean(store_id, 120)} is not a label_policy_held row"
    reads = [{**r, "no_body_id": clean(r["no_body_id"], 120), "active_id": clean(r["active_id"], 120),
              "held_ids": sorted(clean(i, 120) for i in r["held_ids"])} for r in reads]
    gate = {"result": GATE_PASS if ok else GATE_MISMATCH,
            "store": None if store_id is None else clean(store_id, 120),
            "store_active_id": s_active, "store_held_ids": s_held,
            "reads": reads,
            "active_id_agree": None if active_reason else all(r["active_id"] == s_active for r in reads),
            "active_id_agree_reason": active_reason,
            "held_ids_agree": None if held_reason else all(r["held_ids"] == s_held for r in reads),
            "held_ids_agree_reason": held_reason,
            "accepted_list_sha256": accepted_sha, "context": context, "namespace": namespace}
    def yn(v, reason):
        return f"does not apply ({reason})" if v is None else "yes" if v else "no"
    out.write(f"gate\tno_body_id\tstore\t{gate['store'] or 'absent'}\n")
    for r in reads:
        out.write(f"gate\tno_body_id\t{r['role']}\t{r['deployment']}/{r['container']}\t{r['pod']}\t"
                  f"{r['no_body_id']}\n")
    out.write(f"gate\tactive_id\tstore\t{s_active or 'absent'}\n")
    for r in reads:
        out.write(f"gate\tactive_id\t{r['role']}\t{r['deployment']}/{r['container']}\t{r['pod']}\t"
                  f"{r['active_id']}\n")
    out.write(f"gate\theld_ids\tstore\t{','.join(s_held) if s_held is not None else 'absent'}\n")
    for r in reads:
        out.write(f"gate\theld_ids\t{r['role']}\t{r['deployment']}/{r['container']}\t{r['pod']}\t"
                  f"{','.join(r['held_ids'])}\n")
    out.write(f"gate\tactive_id_agree\t{yn(gate['active_id_agree'], active_reason)}\n")
    out.write(f"gate\theld_ids_agree\t{yn(gate['held_ids_agree'], held_reason)}\n")
    out.write(f"gate\taccepted_list_sha256\t{accepted_sha}\n")
    out.write(f"gate\tresult\t{gate['result']}\n")
    return gate


def region_shape_sql() -> str:
    """Which region tables have a label_key or label column. Names from REGION_TABLES only."""
    return ("SELECT 'rg_col', table_name::text, column_name::text FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name IN ('label_key', 'label') "
            f"AND table_name IN ({_in_list(REGION_TABLES)}) "
            "UNION ALL SELECT 'end', '', ''")


def run_region_gate(kube: ReadKube, policy, listed: frozenset, out=None) -> dict:
    """Each region table must carry label_key and label, or be on the signed
    region list. A nation-only policy reads nothing. A failed read is a Refusal."""
    out = out or sys.stdout
    if not checked_dimensions(policy):
        out.write("gate\tregion\tskipped\tnation_only_policy\n")
        return {"checked": False, "tables": {}}
    try:
        rows = store_read(kube, region_shape_sql(), 3, "region tables")
    except Refusal as r:
        raise Refusal(f"gate_unreadable: store region tables: {r.reason}")
    cols = {t: {r[2] for r in rows if r[0] == "rg_col" and r[1] == t} for t in REGION_TABLES}
    tables = {t: "label_column" if cols[t] >= {"label_key", "label"} else
              "listed" if t in listed else "unlabelled" for t in REGION_TABLES}
    for t, status in tables.items():
        out.write(f"gate\tregion\t{t}\t{status}\n")
    return {"checked": True, "tables": tables}


def region_unlabelled(gate: dict) -> list:
    return [t for t, v in gate["region"]["tables"].items() if v == "unlabelled"]


def gate_refusal_line(gate: dict) -> str:
    ids = lambda role: ",".join(sorted({r["no_body_id"] for r in gate["reads"] if r["role"] == role}))  # noqa: E731
    return (f"REFUSED: {GATE_MISMATCH}: {gate['context']}/{gate['namespace']} "
            f"store={gate['store'] or 'absent'} stamp={ids('stamp')} pep={ids('pep')}")


def main(argv: list[str] | None = None, run=subprocess.run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--policy", required=True, help="the pending policy file")
    ap.add_argument("--helm-dir", required=True)
    ap.add_argument("--context", help="must equal the context the guard asserts")
    ap.add_argument("-n", "--namespace", required=True)
    ap.add_argument("--pod", required=True, help="the store pod to exec psql in")
    ap.add_argument("--db", default="openddil")
    ap.add_argument("--user", default="openddil")
    ap.add_argument("--site-dims-read", action="store_true",
                    help="Part B is rolled and HELD at this tier: judge site declarations by their dims")
    ap.add_argument("--accepted-list", help="the project owner's signed list of tables that may be "
                    "nation-only (C-1); only dims_not_carried on those tables is accepted")
    ap.add_argument("--before-activation", action="store_true",
                    help="the adopted policy is held but not yet active here: a key a held policy "
                    "declares is waiting, not a gap")
    ap.add_argument("--gate", action="store_true",
                    help="refuse (exit 4) when the no-body ids of the store, the stamp and the PEP differ")
    ap.add_argument("--stamp-deployment", action="append", metavar="NAME[/CONTAINER]",
                    help="a stamp deployment whose pods the gate reads (repeatable)")
    ap.add_argument("--pep-deployment", action="append", metavar="NAME[/CONTAINER]",
                    help="a PEP deployment whose pods the gate reads (repeatable)")
    ap.add_argument("--out", required=True, help="directory for census.json and census.md")
    args = ap.parse_args(argv)
    try:
        if args.gate:
            for flag, reason in ((args.accepted_list, "gate_needs_accepted_list"),
                                 (args.stamp_deployment, "gate_needs_stamp_deployment"),
                                 (args.pep_deployment, "gate_needs_pep_deployment")):
                if not flag:
                    raise Refusal(f"{reason}: --gate needs --accepted-list, --stamp-deployment "
                                  "and --pep-deployment")
        elif args.stamp_deployment or args.pep_deployment:
            raise Refusal("gate_flags_without_gate: --stamp-deployment and --pep-deployment "
                          "are read only with --gate")
        try:
            policy, sha = lpf.load_policy_file(args.policy)
        except lpf.PolicyFileError as exc:
            raise Refusal(f"policy file: {exc}")
        accepted = load_accepted_list(args.accepted_list) if args.accepted_list else None
        list_ids = load_policy_ids(args.accepted_list) if args.accepted_list else None
        if list_ids is not None and policy.policy_id not in list_ids:
            raise Refusal("accepted_list_policy_mismatch: the policy file's id is not one the "
                          "list was signed under")
        ctx = run_guard(pathlib.Path(args.helm_dir), run=run)
        if args.context and args.context != ctx:
            raise Refusal(f"--context {args.context} is not the asserted context {ctx}")
        kube = ReadKube(ctx, args.namespace, args.pod, args.db, args.user, run=run)
        rule = load_sidecar_rule(args.accepted_list) if args.accepted_list else None
        excepted = load_undeclared_exceptions(args.accepted_list) if args.accepted_list else frozenset()
        result, code = run_census(kube, policy, sha, args.site_dims_read, accepted=accepted, rule=rule,
                                  policy_ids=list_ids, excepted=excepted,
                                  before_activation=args.before_activation)
        if accepted is not None:
            sys.stdout.write(f"summary\taccepted_list\tsha256={accepted[1]}\t"
                             f"tables={','.join(sorted(accepted[0]))}\t"
                             f"policy_ids={','.join(sorted(list_ids))}\n")
        held_rows = result.pop("_held_rows", None)
        gate = None
        if args.gate:
            # The region check runs first, so the no-body result stays the last gate line.
            region = run_region_gate(kube, policy, load_region_section(args.accepted_list))
            region_result = GATE_REGION if any(v == "unlabelled" for v in region["tables"].values()) \
                else GATE_PASS
            sys.stdout.write(f"gate\tregion_result\t{region_result}\n")
            gate = run_gate(kube, result["no_body"]["label_policy_id"], accepted[1],
                            args.stamp_deployment, args.pep_deployment, ctx, args.namespace,
                            held_rows=held_rows)
            gate["region"], gate["region_result"] = region, region_result
            result["gate"] = gate
        write_files(pathlib.Path(args.out), result)
        if gate is not None:
            if gate["result"] != GATE_PASS:
                print(gate_refusal_line(gate), file=sys.stderr)
            if gate["region_result"] != GATE_PASS:
                print(f"REFUSED: {GATE_REGION}: {gate['context']}/{gate['namespace']} "
                      f"tables={','.join(region_unlabelled(gate))}", file=sys.stderr)
            if gate["result"] != GATE_PASS or gate["region_result"] != GATE_PASS:
                return EXIT_GATE
        return code
    except Refusal as r:
        print(f"REFUSED: {r.reason}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
