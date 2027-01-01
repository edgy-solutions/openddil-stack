#!/usr/bin/env python3
"""The store-side reads of the two-person retest, as one read-only script.

Two invocations, each printing one verdict per check:

    python scripts/retest_reads.py before --helm-dir D --context C -n NS \\
        --asset ID --out BEFORE.json
    python scripts/retest_reads.py after  --helm-dir D --context C -n NS \\
        --asset ID --before BEFORE.json --approver ACCOUNT --out AFTER.json

--asset and --approver have no default: the asset and the account are named at
run time. It only reads. The cluster guard of the chart
(scripts/lib/require-cluster.sh) runs once first; its exit 78 is a halt. Every
store read is `kubectl --context C -n NS exec POD -- psql ...` running ONE
read-only transaction (BEGIN READ ONLY; <one select>; COMMIT;), 120 s timeout.
The held counts come from the chart's own gate, run through the same kubectl.

STORES. Tier T is pod <prefix>T-0 (prefix default openddil-tier-pg-), user
openddil. The hub `hq` is pod <release>-postgres-hq-0, user postgres. The
database is `openddil`. --db and --pod-prefix override.

CHECKS. Each is PASS, FAIL (a stop), INFO (recorded, no verdict) or
UNREAD <why>. A missing column or table is `UNREAD schema: <name>`.

  before
    B-open    (path tiers) no open fault on the asset. Open means an element in
              asset_cm_state.manual_discrepancies ("open episodes only", the
              closed ones move to failure_episodes when they close). The second
              signal is a failure_episodes row whose cleared_at is not after
              its detected_at: failure_episodes is written only when an
              episode closes (cleared_at NOT NULL, 20261113000000), so it has
              no open marker, and such a row should not exist.
    B-base    (hq) the asset's newest egress_delivered_events row. INFO.
    B-held    (each tier) the held count by reason, from the chart's gate
              (`--root-only` for the hub: the gate's default is every store).
              Gate exit 0 or 1 is read; any other exit is UNREAD gate not run;
              a gate script absent from --helm-dir is UNREAD gate absent and
              B-withheld records failure_episodes_withheld by reason instead.
    B-refused (each tier) asset_declaration.label_key starting `refused:`:
              FAIL if the asset's key is refused, INFO with the count of others.
    B-holder  (path tiers) the declaration's holder set:
              asset_declaration.dims -> <holder dim> (default
              data_rights_holder; 20261202000000). INFO if it equals
              --expect-holder (default: empty), else FAIL.
    B-rollup  (region tier) the region_fleet_summary rows of the asset's label
              class. INFO. 20260908010000 (releasability_class) and
              20261214000000 (label_key, label).
  after (reads the before file; refuses a changed file or another asset)
    A-ledger  (hq) exactly one new egress_delivered_events row since the before
              read: outcome delivered, http_status 200, case_id = event_id.
    A-admit   (hq) an intake_records row decided after the before read with
              decision.allowed true and the approver in decision.approvers
              (IntakeDecision.as_json in the egress intake, the list of
              approver subjects) or equal to decision.on_behalf_of.
    A-closed  (path tiers) failure_episodes row of the ledger row's episode_id
              (the episode id is the discrepancy id), closed by the approver
              (cleared_by, written from the closing record's recorded_by), plus
              one `A-closed all` row: same episode id and same close second at
              every path tier.
    A-stamp   (stamp tier, edge-02) the episode row's label body (label, with
              label_key, 20261212000000) is a non-empty object and its holder
              set equals the declaration's.
    A-rollup  (region tier) a region_fleet_summary row of the asset's class
              whose observed_at is not before the close. The schema has no
              closed-episode counter in any rollup table; this is the part of
              "counts the close" the schema can answer, and the status counts
              before and after are printed beside it.
    A-open, A-held, A-refused  B-open, B-held, B-refused again. A-held is FAIL
              when any reason's count differs from the before read.

NOT READ HERE (printed at the end): the other project's record, the people's
screens, and "nothing left running" (the operator's pod read).

EXIT CODES: 0 no check is FAIL, 1 at least one is, 2 bad input (including a
before file whose sha256 does not verify or names another asset), 78 the
cluster guard refused.

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys

EXIT_OK, EXIT_FAIL, EXIT_BAD_INPUT, EXIT_GUARD = 0, 1, 2, 78

HUB = "hq"
DEFAULT_TIERS = "edge-01,edge-02,region-east,hq"
DEFAULT_PATH_TIERS = "edge-02,region-east,hq"
PSQL_TIMEOUT_S = 120
GATE_TIMEOUT_S = 900
GATE_REL = ("scripts", "check-releasability-completeness.sh")
FILE_VERSION = 1

NOT_READ_NOTE = (
    "NOT READ HERE: the other project's record; the people's screens; "
    "nothing left running (the operator's pod read)."
)

_ASSET_RE = re.compile(r"^[A-Za-z0-9:._-]{1,128}$")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9@:._+-]{1,128}$")
_TIER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_TIME_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{1,6})?Z$")


class BadInput(Exception):
    pass


class Guard(Exception):
    pass


class ReadError(Exception):
    """One read that gave no answer. `why` is the text after UNREAD."""

    def __init__(self, why: str):
        super().__init__(why)
        self.why = why


def mask(text: str) -> str:
    return re.sub(r"(postgres(?:ql)?://[^:/@ ]+:)[^@ ]+@", r"\1***@", text)


def lit(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def unread_why(stderr: str) -> str:
    s = stderr or ""
    m = re.search(r'column "([^"]+)" of relation "([^"]+)" does not exist', s)
    if m:
        return f"schema: {m.group(2)}.{m.group(1)}"
    m = re.search(r'(?:column|relation|table) "([^"]+)" does not exist', s)
    if m:
        return f"schema: {m.group(1)}"
    m = re.search(r"column (\S+) does not exist", s)
    if m:
        return f"schema: {m.group(1)}"
    return "psql: " + mask(" ".join(s.split()))[:200]


# --- the guard ----------------------------------------------------------------

def run_guard(helm_dir: pathlib.Path, run=subprocess.run) -> str:
    guard = helm_dir / "scripts" / "lib" / "require-cluster.sh"
    if not guard.is_file():
        raise Guard(f"no cluster guard at {guard}")
    p = run(["bash", "-c", '. "$1"', "_", str(guard)], capture_output=True, text=True)
    sys.stderr.write(p.stderr or "")
    if p.returncode != 0:
        raise Guard(f"the cluster guard refused (exit {p.returncode})")
    m = re.search(r"^cluster: (\S+) \(asserted\)$", p.stdout or "", re.M)
    if not m:
        raise Guard("the guard passed but printed no asserted context")
    return m.group(1)


# --- the stores -----------------------------------------------------------------

class Stores:
    def __init__(self, context, namespace, db, prefix, helm_dir, run=subprocess.run):
        self.context, self.ns, self.db, self.prefix = context, namespace, db, prefix
        self.helm_dir, self.run = helm_dir, run

    def release(self) -> str:
        suffix = "-tier-pg-"
        return self.prefix[: -len(suffix)] if self.prefix.endswith(suffix) else "openddil"

    def pod_user(self, tier: str) -> tuple[str, str]:
        if tier == HUB:
            return f"{self.release()}-postgres-hq-0", "postgres"
        return f"{self.prefix}{tier}-0", "openddil"

    def q(self, tier: str, tag: str, select: str):
        """One read-only transaction holding one SELECT that returns one JSON
        value (or no row). Returns the parsed value, None for no row."""
        pod, user = self.pod_user(tier)
        sql = f"/*{tag}*/ BEGIN READ ONLY; {select} COMMIT;"
        argv = ["kubectl", "--context", self.context, "-n", self.ns, "exec", pod, "--",
                "psql", "-q", "-U", user, "-d", self.db, "-v", "ON_ERROR_STOP=1",
                "-tA", "-c", sql]
        try:
            p = self.run(argv, capture_output=True, text=True, timeout=PSQL_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise ReadError(f"psql: timeout after {PSQL_TIMEOUT_S} s")
        if p.returncode != 0:
            raise ReadError(unread_why(p.stderr))
        lines = [ln for ln in (p.stdout or "").splitlines() if ln.strip()]
        if not lines:
            return None
        try:
            return json.loads(lines[-1])
        except ValueError:
            raise ReadError("psql: answer is not JSON")

    def gate(self, tier: str):
        """The chart's gate for one store. Returns (exit code, text) or
        None when the script is absent."""
        script = self.helm_dir.joinpath(*GATE_REL)
        if not script.is_file():
            return None
        args = ["--root-only"] if tier == HUB else ["--tier", tier]
        env = dict(os.environ)
        env["OPENDDIL_PG_DB"] = self.db
        env["OPENDDIL_RELEASE"] = self.release()
        env["OPENDDIL_PG_POD"] = self.pod_user(HUB)[0]
        try:
            p = self.run(["bash", str(script), *args, "-n", self.ns], capture_output=True,
                         text=True, timeout=GATE_TIMEOUT_S, env=env)
        except subprocess.TimeoutExpired:
            return (-1, "")
        return (p.returncode, (p.stdout or "") + "\n" + (p.stderr or ""))


# --- one check result -----------------------------------------------------------

def res(cid, tier, verdict, value=None, why="", note=""):
    return {"id": cid, "tier": tier, "verdict": verdict, "value": value,
            "why": why, "note": note}


def label(r) -> str:
    return f"{r['id']} {r['tier']}"


def unread(cid, tier, e: ReadError):
    return res(cid, tier, "UNREAD", None, e.why)


def worst(parts):
    """FAIL outranks UNREAD outranks the rest."""
    if any(p == "FAIL" for p in parts):
        return "FAIL"
    if any(p == "UNREAD" for p in parts):
        return "UNREAD"
    return None


def norm_set(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v else []
    if isinstance(v, list):
        return sorted({str(x) for x in v if str(x) != ""})
    return [json.dumps(v, sort_keys=True)]


def holders_of_dims(dims, dim) -> list[str]:
    return norm_set(dims.get(dim)) if isinstance(dims, dict) else []


# --- before checks --------------------------------------------------------------

def read_time(st: Stores) -> str:
    v = st.q(HUB, "now", "SELECT to_json(to_char(now() AT TIME ZONE 'UTC',"
                         "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"'));")
    if not isinstance(v, str) or not _TIME_RE.match(v):
        raise ReadError("hub now() did not answer a time")
    return v


def check_open(st, tier, asset, cid):
    a = lit(asset)
    parts, val, whys = [], {}, []
    try:
        v = st.q(tier, "open-cm",
                 "SELECT json_build_object('row', EXISTS(SELECT 1 FROM asset_cm_state "
                 f"WHERE asset_id = {a}), 'open', (SELECT coalesce(json_agg("
                 "left(e->>'discrepancy_id', 8) || ':' || coalesce(e->>'detected_at_ns', '')), "
                 "'[]'::json) FROM asset_cm_state, jsonb_array_elements("
                 f"coalesce(manual_discrepancies, '[]'::jsonb)) e WHERE asset_id = {a}));")
        v = v or {}
        val["cm_row"], val["open_discrepancies"] = bool(v.get("row")), v.get("open") or []
        parts.append("FAIL" if val["open_discrepancies"] else "PASS")
    except ReadError as e:
        parts.append("UNREAD"); whys.append(e.why)
    try:
        v = st.q(tier, "open-fe",
                 "SELECT json_build_object('unclosed', count(*)) FROM failure_episodes "
                 f"WHERE asset_id = {a} AND cleared_at <= detected_at;")
        val["unclosed_episode_rows"] = int((v or {}).get("unclosed", 0))
        parts.append("FAIL" if val["unclosed_episode_rows"] else "PASS")
    except ReadError as e:
        parts.append("UNREAD"); whys.append(e.why)
    w = worst(parts)
    if w == "FAIL":
        return res(cid, tier, "FAIL", val)
    if w == "UNREAD":
        return res(cid, tier, "UNREAD", val, "; ".join(whys))
    return res(cid, tier, "PASS", val)


def check_base(st, asset):
    try:
        v = st.q(HUB, "base",
                 "SELECT row_to_json(t) FROM (SELECT event_id, case_id, outcome, http_status, "
                 "to_char(first_recorded_at AT TIME ZONE 'UTC', "
                 "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS first_recorded_at "
                 f"FROM egress_delivered_events WHERE asset_id = {lit(asset)} "
                 "ORDER BY first_recorded_at DESC, event_id DESC LIMIT 1) t;")
    except ReadError as e:
        return unread("B-base", HUB, e)
    return res("B-base", HUB, "INFO", v if v else "none")


def parse_gate(text: str):
    by = {}
    for m in re.finditer(r"^[ \t]*held by reason: (.+) (\d+)[ \t]*$", text, re.M):
        by[m.group(1)] = by.get(m.group(1), 0) + int(m.group(2))
    m = re.search(r"^HELD-ROWS: (\d+) OLDEST-HELD-AGE-S: (\S+)", text, re.M)
    if not m:
        return None
    total = int(m.group(1))
    if sum(by.values()) != total:
        return None
    return {"held_total": total, "by_reason": by, "oldest_age_s": m.group(2)}


def check_held(st, tier, cid):
    g = st.gate(tier)
    if g is None:
        return res(cid, tier, "UNREAD", None, "gate absent")
    rc, text = g
    if rc not in (0, 1):
        tail = [ln.strip() for ln in text.splitlines() if ln.strip()][-3:]
        return res(cid, tier, "UNREAD", {"gate_exit": rc, "gate_tail": mask(" | ".join(tail))[:240]},
                   "gate not run")
    parsed = parse_gate(text)
    if parsed is None:
        return res(cid, tier, "UNREAD", {"gate_exit": rc},
                   "gate printed no usable held lines")
    parsed["gate_exit"] = rc
    return res(cid, tier, "INFO", parsed)


def check_withheld(st, tier):
    try:
        v = st.q(tier, "withheld",
                 "SELECT coalesce(json_object_agg(reason, n), '{}'::json) FROM "
                 "(SELECT reason, count(*) AS n FROM failure_episodes_withheld "
                 "GROUP BY reason) s;")
    except ReadError as e:
        return unread("B-withheld", tier, e)
    return res("B-withheld", tier, "INFO", {"by_reason": v or {}})


def check_refused(st, tier, asset, cid):
    a = lit(asset)
    try:
        v = st.q(tier, "refused",
                 "SELECT json_build_object('refused', count(*) FILTER (WHERE label_key LIKE "
                 "'refused:%'), 'declared', count(*) FILTER (WHERE asset_id = " + a + "), "
                 "'asset_key', (SELECT label_key FROM asset_declaration WHERE asset_id = "
                 + a + ")) FROM asset_declaration;")
    except ReadError as e:
        return unread(cid, tier, e)
    v = v or {}
    key = v.get("asset_key")
    mine = isinstance(key, str) and key.startswith("refused:")
    others = int(v.get("refused", 0)) - (1 if mine else 0)
    val = {"asset_declared": bool(v.get("declared")), "asset_key_refused": mine,
           "others_refused": others}
    return res(cid, tier, "FAIL" if mine else "INFO", val)


def read_decl(st, tier, asset, dim):
    """The asset's declaration at a tier: holder set, release list. None if
    no row."""
    v = st.q(tier, "decl",
             "SELECT row_to_json(t) FROM (SELECT originator_nation, releasable_to, "
             f"dims -> '{dim}' AS holder, label_key FROM asset_declaration "
             f"WHERE asset_id = {lit(asset)}) t;")
    if not v:
        return None
    return {"holder": norm_set(v.get("holder")),
            "release": sorted(v.get("releasable_to") or []),
            "nation": v.get("originator_nation"), "label_key": v.get("label_key")}


def check_holder(st, tier, asset, dim, expect):
    try:
        d = read_decl(st, tier, asset, dim)
    except ReadError as e:
        return unread("B-holder", tier, e)
    if d is None:
        return res("B-holder", tier, "UNREAD", None, "no declaration row")
    ok = d["holder"] == expect
    return res("B-holder", tier, "INFO" if ok else "FAIL",
               {"holder": d["holder"], "expected": expect})


def class_rows(rows, decl, dim):
    """The region_fleet_summary rows of the asset's label class."""
    out = []
    for r in rows or []:
        body = r.get("label")
        if isinstance(body, dict):
            dims = body.get("dims") or {}
            nation = dims.get("nation") if isinstance(dims.get("nation"), dict) else {}
            same = (holders_of_dims(dims, dim) == decl["holder"]
                    and sorted(nation.get("release") or []) == decl["release"])
        else:
            same = sorted(r.get("releasable_to") or []) == decl["release"]
        if same:
            out.append(r)
    return out


def read_rollup(st, tier, asset, dim):
    d = read_decl(st, tier, asset, dim)
    if d is None:
        raise ReadError("no declaration row")
    rows = st.q(tier, "rollup",
                "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (SELECT "
                "releasability_class, releasable_to, label, nominal, degraded, critical, "
                "non_operational, asset_count, to_char(observed_at AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS observed_at "
                "FROM region_fleet_summary) t;")
    out = []
    for r in class_rows(rows, d, dim):
        out.append({k: r.get(k) for k in ("releasability_class", "nominal", "degraded",
                                          "critical", "non_operational", "asset_count",
                                          "observed_at")})
    return out


def check_rollup_before(st, tier, asset, dim):
    try:
        rows = read_rollup(st, tier, asset, dim)
    except ReadError as e:
        return unread("B-rollup", tier, e)
    return res("B-rollup", tier, "INFO", rows if rows else "none")


def before_checks(st, a) -> list:
    out = []
    for t in a.path_tiers:
        out.append(check_open(st, t, a.asset, "B-open"))
    out.append(check_base(st, a.asset))
    gate_absent = False
    for t in a.tiers:
        r = check_held(st, t, "B-held")
        out.append(r)
        if r["verdict"] == "UNREAD" and r["why"] == "gate absent":
            out.append(check_withheld(st, t))
            gate_absent = True
    for t in a.tiers:
        out.append(check_refused(st, t, a.asset, "B-refused"))
    for t in a.path_tiers:
        out.append(check_holder(st, t, a.asset, a.holder_dim, a.expect_holder))
    out.append(check_rollup_before(st, a.rollup_tier, a.asset, a.holder_dim))
    return out


# --- after checks ---------------------------------------------------------------

def find(results, cid, tier):
    for r in results:
        if r["id"] == cid and r["tier"] == tier:
            return r
    return None


def check_ledger(st, asset, since):
    try:
        rows = st.q(HUB, "ledger",
                    "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (SELECT "
                    "event_id, case_id, outcome, http_status, episode_id FROM "
                    f"egress_delivered_events WHERE asset_id = {lit(asset)} AND "
                    f"first_recorded_at > {lit(since)}::timestamptz "
                    "ORDER BY first_recorded_at, event_id) t;")
    except ReadError as e:
        return unread("A-ledger", HUB, e), None
    rows = rows or []
    if len(rows) != 1:
        return res("A-ledger", HUB, "FAIL", {"new_rows": len(rows)},
                   note=f"{len(rows)} new ledger rows, expected exactly 1"), None
    r = rows[0]
    bad = []
    if r.get("outcome") != "delivered":
        bad.append(f"outcome {r.get('outcome')}")
    if r.get("http_status") != 200:
        bad.append(f"http_status {r.get('http_status')}")
    if not r.get("case_id") or r.get("case_id") != r.get("event_id"):
        bad.append("case_id is not the event id")
    val = {"event_id": r.get("event_id"), "case_id": r.get("case_id"),
           "outcome": r.get("outcome"), "http_status": r.get("http_status"),
           "episode_id": r.get("episode_id")}
    return res("A-ledger", HUB, "FAIL" if bad else "PASS", val, note="; ".join(bad)), r


def check_admit(st, since, approver):
    try:
        rows = st.q(HUB, "admit",
                    "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json) FROM (SELECT kind, "
                    "key, decision -> 'allowed' AS allowed, decision -> 'approvers' AS approvers, "
                    "decision ->> 'on_behalf_of' AS on_behalf_of FROM intake_records WHERE "
                    f"decided_at > {lit(since)}::timestamptz ORDER BY decided_at) t;")
    except ReadError as e:
        return unread("A-admit", HUB, e)
    rows = rows or []
    allowed = [r for r in rows if r.get("allowed") is True]
    hit = [r for r in allowed
           if approver in (r.get("approvers") or []) or r.get("on_behalf_of") == approver]
    val = {"decided_since": len(rows), "allowed": len(allowed), "by_approver": len(hit)}
    if hit:
        return res("A-admit", HUB, "PASS", val)
    return res("A-admit", HUB, "FAIL", val,
               note="no allowed record decided since the before read names the approver")


def read_episode(st, tier, asset, episode_id):
    return st.q(tier, "episode",
                "SELECT row_to_json(t) FROM (SELECT episode_id, label_key, label, cleared_by, "
                "to_char(cleared_at AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"') AS "
                "cleared_s, to_char(cleared_at AT TIME ZONE 'UTC', "
                "'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"') AS cleared_at FROM failure_episodes "
                f"WHERE asset_id = {lit(asset)} AND episode_id = {lit(episode_id)} "
                "ORDER BY detected_at DESC LIMIT 1) t;")


def check_closed(st, a, episode_id):
    out, rows = [], {}
    for t in a.path_tiers:
        if not episode_id:
            out.append(res("A-closed", t, "FAIL", None,
                           note="the ledger row carries no episode id"))
            continue
        try:
            r = read_episode(st, t, a.asset, episode_id)
        except ReadError as e:
            out.append(unread("A-closed", t, e))
            continue
        if not r:
            out.append(res("A-closed", t, "FAIL", {"episode_id": episode_id},
                           note="no closed episode row"))
            continue
        rows[t] = r
        by = r.get("cleared_by")
        ok = by == a.approver
        out.append(res("A-closed", t, "PASS" if ok else "FAIL",
                       {"episode_id": r.get("episode_id"), "cleared_at": r.get("cleared_s"),
                        "cleared_by": by},
                       note="" if ok else "closed by another account"))
    seen = {(r.get("episode_id"), r.get("cleared_s")) for r in rows.values()}
    agree = len(seen) <= 1
    out.append(res("A-closed", "all", "PASS" if agree else "FAIL",
                   {t: [r.get("episode_id"), r.get("cleared_s")] for t, r in rows.items()},
                   note="" if agree else "the tiers disagree on the episode id or close second"))
    return out, rows


def check_stamp(st, a, rows):
    t = a.stamp_tier
    r = rows.get(t)
    if r is None:
        return res("A-stamp", t, "FAIL", None, note="no closed episode row to read a label from")
    body = r.get("label")
    key = r.get("label_key") or ""
    if not isinstance(body, dict) or not body or key.startswith("refused:"):
        return res("A-stamp", t, "FAIL", {"label_key": key},
                   note="the episode row carries no label body")
    try:
        d = read_decl(st, t, a.asset, a.holder_dim)
    except ReadError as e:
        return unread("A-stamp", t, e)
    if d is None:
        return res("A-stamp", t, "UNREAD", None, "no declaration row")
    got = holders_of_dims(body.get("dims"), a.holder_dim)
    ok = got == d["holder"]
    return res("A-stamp", t, "PASS" if ok else "FAIL",
               {"episode_holder": got, "declaration_holder": d["holder"]},
               note="" if ok else "the body's holder set differs from the declaration's")


def check_rollup_after(st, a, before, rows):
    t = a.rollup_tier
    try:
        now_rows = read_rollup(st, t, a.asset, a.holder_dim)
    except ReadError as e:
        return unread("A-rollup", t, e)
    b = find(before["checks"], "B-rollup", t)
    was = b["value"] if b and isinstance(b.get("value"), list) else None
    val = {"before": was if was is not None else "none", "after": now_rows or "none"}
    if not now_rows:
        return res("A-rollup", t, "FAIL", val, note="no rollup row for the asset's label class")
    closed = (rows.get(t) or {}).get("cleared_at") or before["read_at"]
    seen = [r.get("observed_at") for r in now_rows if r.get("observed_at")]
    fresh = [o for o in seen if o >= closed]
    if not fresh:
        return res("A-rollup", t, "FAIL", val,
                   note=f"the class row was last observed before the close ({closed})")
    return res("A-rollup", t, "PASS", val)


def compare_held(b, n, tier):
    if b is None or n is None:
        return res("A-held", tier, "UNREAD", None, "no before or after held read")
    if b["verdict"] != "INFO" or n["verdict"] != "INFO":
        return res("A-held", tier, "UNREAD", None,
                   f"before: {b['verdict']} {b['why']}; after: {n['verdict']} {n['why']}".strip())
    bb, nn = b["value"]["by_reason"], n["value"]["by_reason"]
    moved = [f"{r}: {bb.get(r, 0)} -> {nn.get(r, 0)}"
             for r in sorted(set(bb) | set(nn)) if bb.get(r, 0) != nn.get(r, 0)]
    val = {"before": bb, "after": nn}
    if moved:
        return res("A-held", tier, "FAIL", val, note="; ".join(moved))
    return res("A-held", tier, "PASS", val)


def compare_withheld(b, n, tier):
    bb, nn = b["value"]["by_reason"], n["value"]["by_reason"]
    moved = [f"{r}: {bb.get(r, 0)} -> {nn.get(r, 0)}"
             for r in sorted(set(bb) | set(nn)) if bb.get(r, 0) != nn.get(r, 0)]
    if moved:
        return res("A-held", tier, "FAIL", {"before": bb, "after": nn},
                   note="gate absent; withheld counts moved: " + "; ".join(moved))
    return res("A-held", tier, "UNREAD", {"before": bb, "after": nn}, "gate absent")


def after_checks(st, a, before) -> list:
    out = []
    since = before["read_at"]
    led, row = check_ledger(st, a.asset, since)
    out.append(led)
    out.append(check_admit(st, since, a.approver))
    episode = (row or {}).get("episode_id")
    closed, rows = check_closed(st, a, episode)
    out += closed
    out.append(check_stamp(st, a, rows))
    out.append(check_rollup_after(st, a, before, rows))
    for t in a.path_tiers:
        out.append(check_open(st, t, a.asset, "A-open"))
    for t in a.tiers:
        nh = check_held(st, t, "B-held")
        bh = find(before["checks"], "B-held", t)
        if nh["verdict"] == "UNREAD" and nh["why"] == "gate absent":
            bw, nw = find(before["checks"], "B-withheld", t), check_withheld(st, t)
            if bw and bw["verdict"] == "INFO" and nw["verdict"] == "INFO":
                out.append(compare_withheld(bw, nw, t))
                continue
        out.append(compare_held(bh, nh, t))
    for t in a.tiers:
        out.append(check_refused(st, t, a.asset, "A-refused"))
    return out


# --- the files --------------------------------------------------------------------

def sha_of(doc: dict) -> str:
    body = {k: v for k, v in doc.items() if k != "sha256"}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":"))
                          .encode()).hexdigest()


def write_doc(path, doc):
    doc["sha256"] = sha_of(doc)
    pathlib.Path(path).write_text(json.dumps(doc, sort_keys=True, indent=1) + "\n")


def load_before(path, a) -> dict:
    try:
        doc = json.loads(pathlib.Path(path).read_text())
    except (OSError, ValueError) as e:
        raise BadInput(f"cannot read the before file: {e}")
    if not isinstance(doc, dict) or doc.get("sha256") != sha_of(doc):
        raise BadInput("the before file's sha256 does not verify")
    if doc.get("kind") != "retest-before" or doc.get("version") != FILE_VERSION:
        raise BadInput("not a before file of this version")
    if doc.get("asset") != a.asset:
        raise BadInput(f"the before file is for asset {doc.get('asset')}, not {a.asset}")
    if doc.get("tiers") != a.tiers or doc.get("path_tiers") != a.path_tiers:
        raise BadInput("the tiers differ from the before file's")
    if not _TIME_RE.match(str(doc.get("read_at"))):
        raise BadInput("the before file has no valid read time")
    return doc


def show(results, out):
    for r in results:
        v = r["verdict"]
        detail = r["why"] if v == "UNREAD" else ""
        if v == "UNREAD":
            head = f"UNREAD {detail}"
        else:
            head = v
        val = "" if r["value"] is None else json.dumps(r["value"], sort_keys=True)
        if len(val) > 240:
            val = val[:237] + "..."
        note = f"  [{r['note']}]" if r["note"] else ""
        print(f"{label(r):<26} {head}  {val}{note}".rstrip(), file=out)


def finish(tag, results, out) -> int:
    fails = [label(r) for r in results if r["verdict"] == "FAIL"]
    unread_ids = [label(r) for r in results if r["verdict"] == "UNREAD"]
    if unread_ids:
        print(f"UNREAD (no verdict): {', '.join(unread_ids)}", file=out)
    if fails:
        word = "STOP" if tag == "BEFORE" else "FAIL"
        print(f"RETEST-{tag}: {word} ({', '.join(fails)})", file=out)
    else:
        print(f"RETEST-{tag}: PASS", file=out)
    print(NOT_READ_NOTE, file=out)
    return EXIT_FAIL if fails else EXIT_OK


# --- main ---------------------------------------------------------------------------

def csv(s: str, what: str) -> list[str]:
    items = [x.strip() for x in s.split(",") if x.strip()]
    if not items or any(not _TIER_RE.match(x) for x in items):
        raise BadInput(f"{what}: a comma list of tier names")
    return items


def parser():
    p = argparse.ArgumentParser(prog="retest_reads.py", description=__doc__.split("\n")[0])
    sub = p.add_subparsers(dest="mode", required=True)
    for name in ("before", "after"):
        s = sub.add_parser(name)
        s.add_argument("--helm-dir", required=True)
        s.add_argument("--context", required=True)
        s.add_argument("-n", "--namespace", required=True)
        s.add_argument("--asset", required=True)
        s.add_argument("--out", required=True)
        s.add_argument("--db", default="openddil")
        s.add_argument("--pod-prefix", default="openddil-tier-pg-")
        s.add_argument("--tiers", default=DEFAULT_TIERS)
        s.add_argument("--path-tiers", default=DEFAULT_PATH_TIERS)
        s.add_argument("--holder-dim", default="data_rights_holder")
        s.add_argument("--stamp-tier", default="edge-02")
        s.add_argument("--rollup-tier", default="region-east")
        if name == "before":
            s.add_argument("--expect-holder", default="",
                           help="comma list; empty means the empty holder set")
        else:
            s.add_argument("--before", required=True)
            s.add_argument("--approver", required=True)
    return p


def validate(a):
    if not _ASSET_RE.match(a.asset):
        raise BadInput("--asset: letters, digits and : . _ - only")
    if not _IDENT_RE.match(a.holder_dim):
        raise BadInput("--holder-dim: a column-style name")
    if not re.match(r"^[A-Za-z0-9_.-]{1,63}$", a.db):
        raise BadInput("--db: a plain database name")
    if not re.match(r"^[a-z0-9-]+-$", a.pod_prefix):
        raise BadInput("--pod-prefix: lower-case words ending in '-'")
    a.tiers, a.path_tiers = csv(a.tiers, "--tiers"), csv(a.path_tiers, "--path-tiers")
    if HUB not in a.tiers:
        raise BadInput(f"--tiers must include the hub '{HUB}'")
    for t in a.path_tiers + [a.stamp_tier, a.rollup_tier]:
        if t not in a.tiers:
            raise BadInput(f"tier {t} is not in --tiers")
    if a.mode == "before":
        a.expect_holder = sorted({x.strip() for x in a.expect_holder.split(",") if x.strip()})
    else:
        if not _ACCOUNT_RE.match(a.approver):
            raise BadInput("--approver: an account name")


def main(argv=None, run=subprocess.run, out=None) -> int:
    out = out or sys.stdout
    try:
        a = parser().parse_args(argv)
    except SystemExit as e:
        return EXIT_BAD_INPUT if e.code else EXIT_OK
    try:
        validate(a)
        helm_dir = pathlib.Path(a.helm_dir)
        before = load_before(a.before, a) if a.mode == "after" else None
        try:
            asserted = run_guard(helm_dir, run)
        except Guard as e:
            print(f"retest_reads: {e}", file=sys.stderr)
            return EXIT_GUARD
        if a.context != asserted:
            print(f"retest_reads: --context {a.context} is not the asserted context "
                  f"{asserted}", file=sys.stderr)
            return EXIT_GUARD
        st = Stores(a.context, a.namespace, a.db, a.pod_prefix, helm_dir, run)
        read_at = read_time(st)
        if a.mode == "before":
            results = before_checks(st, a)
            doc = {"kind": "retest-before", "version": FILE_VERSION, "asset": a.asset,
                   "tiers": a.tiers, "path_tiers": a.path_tiers, "read_at": read_at,
                   "expect_holder": a.expect_holder, "checks": results}
            tag = "BEFORE"
        else:
            results = after_checks(st, a, before)
            doc = {"kind": "retest-after", "version": FILE_VERSION, "asset": a.asset,
                   "tiers": a.tiers, "path_tiers": a.path_tiers, "read_at": read_at,
                   "approver": a.approver, "before_sha256": before["sha256"],
                   "checks": results}
            tag = "AFTER"
    except BadInput as e:
        print(f"retest_reads: {e}", file=sys.stderr)
        return EXIT_BAD_INPUT
    except ReadError as e:
        print(f"retest_reads: hub time unread: {e.why}", file=sys.stderr)
        return EXIT_BAD_INPUT
    show(results, out)
    write_doc(a.out, doc)
    return finish(tag, results, out)


if __name__ == "__main__":
    sys.exit(main())
