#!/usr/bin/env python3
"""Make the store's label policies match one policy index.

The index is the file the PEP and the ingest stamp mount. This script makes the
store's label_policy row and its label_policy_held rows (migration
20261203000000_label_policy_held.sql) agree with it, and sets the one active
row. It never decides for a person: where the files and the store disagree in a
way it cannot name as an addition, it refuses.

Per policy in the index: no held row, declare it; identical content, nothing;
the same id with vocabulary values added, a new row under the same id (earlier
rows stay, and the file's declared_at must be later than the newest row's).
label_policy gets the nation-only id when it has no row and is never changed
after. The newest row of the index's active id ends as the only active row.
An activation also restamps every asset_declaration row in the same transaction
(a no-op UPDATE; the store's trigger relabels it under the new active policy and
the correlations follow), then every asset_registry row (migration 20261214000000:
a row with no declaration is restamped too), and prints restamped<TAB>N<TAB>declaration
rows and restamped<TAB>M<TAB>asset_registry rows. No label body or dimension value is printed.
Policies the store holds that the index does not name are left alone.

TWO INVOCATIONS, NEVER ONE
    python scripts/declare_label_policies.py --dry-run --index FILE --helm-dir ../openddil-helm -n NS --pod POD
        reads only. Prints one line per action, then plan_digest<TAB>SHA256.
    python scripts/declare_label_policies.py --write --expect DIGEST --index FILE --helm-dir ../openddil-helm -n NS --pod POD
        writes, in one transaction. DIGEST is the digest the dry-run printed
        and a person confirmed; it is recomputed at that moment and a
        difference refuses. After the write it reads back and plans again:
        everything must be unchanged and no activation pending.
Exactly one of --dry-run and --write is required; --expect is required with
--write and refused with --dry-run. The default is never to write.

Declare the policy at every tier, and read the gate, before any activation:
this script activates what the index names, so it is run on a tier only once
the others hold the policy.

OUTPUT carries policy ids, dimension names, reason names and counts only,
never a vocabulary value or any free text from a file or a row.

REFUSALS (exit 3, nothing written, all found are printed):
  policy_id_reused          a held id whose file changes a dimension, a type,
                            an owner, widen_roles, has_author,
                            policy_identifier, exports_4774, review_period or
                            supersedes, or whose declared_at is not later, or
                            a hierarchical dimension whose existing values
                            change order
  vocabulary_value_removed  a held vocabulary value the file no longer has
  supersedes_unknown        supersedes names an id neither held nor in the index
  no_body_id_changed        label_policy holds another id than the index's
                            nation-only one (every lk1 key names it)
  migration_not_applied     label_policy_held is absent
  and a policy file or the index that does not load.

EXIT CODES: 0 done or nothing to do, 2 bad arguments, 3 refused, 78 the
cluster guard refused.

THE CLUSTER GUARD runs before any kubectl call, as in backfill_label_key.py,
after the index has loaded (a local read). Its exit 78 is a halt. Every kubectl
call is pinned to the context it asserted. Never run by a migration or a helm
hook.

Standard library only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import pathlib
import re
import subprocess
import sys
from typing import NamedTuple

_HERE = pathlib.Path(__file__).resolve().parent
_spec = importlib.util.spec_from_file_location("backfill_label_key_shared", _HERE / "backfill_label_key.py")
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)
_spec2 = importlib.util.spec_from_file_location("label_policy_files_shared", _HERE / "label_policy_files.py")
lpf = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(lpf)

Refusal, Kube = bf.Refusal, bf.Kube
lit, run_guard = bf.lit, bf.run_guard
EXIT_OK, EXIT_REFUSED, EXIT_GUARD = bf.EXIT_OK, bf.EXIT_REFUSED, bf.EXIT_GUARD
PolicyFileError, load_policy_set = lpf.PolicyFileError, lpf.load_policy_set

RESTAMP_GUC = "declare_label_policies.restamped"
RESTAMP_REGISTRY_GUC = "declare_label_policies.restamped_registry"
COPY_REASON = "copied from label_policy.declaration by migration 20261203000000"
HIERARCHICAL = "hierarchical"
_AT_RE = re.compile(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?Z")
_TS_SQL = "to_char({c} AT TIME ZONE 'UTC', 'YYYY-MM-DD\"T\"HH24:MI:SS.US\"Z\"')"

EXISTS_SQL = ("SELECT to_regclass('public.label_policy_held') IS NOT NULL, "
              "to_regclass('public.label_policy') IS NOT NULL")
READ_SQL = (
    "SELECT json_build_object("
    "'held', (SELECT coalesce(json_agg(json_build_object("
    "'policy_id', policy_id, 'declared_at', " + _TS_SQL.format(c="declared_at") + ", "
    "'declaration', declaration, 'policy_identifier', policy_identifier, "
    "'exports_4774', exports_4774, 'review_period', review_period, "
    "'supersedes', supersedes, 'declared_by', declared_by, 'reason', reason, "
    "'active', active) ORDER BY policy_id COLLATE \"C\", declared_at), '[]'::json) "
    "FROM label_policy_held), "
    "'policy', (SELECT coalesce(json_agg(json_build_object("
    "'policy_id', policy_id, 'declared_by', declared_by, "
    "'declared_at', " + _TS_SQL.format(c="declared_at") + ")), '[]'::json) "
    "FROM label_policy))"
)


# --------------------------------------------------------------------------
# Pure: times, the store as read, the plan
# --------------------------------------------------------------------------

def parse_at(s: str) -> dt.datetime:
    m = _AT_RE.fullmatch(s)
    if not m:
        raise ValueError("not a UTC date-time")
    frac = ((m.group(2) or "") + "000000")[:6]
    return dt.datetime.strptime(m.group(1) + "." + frac, "%Y-%m-%dT%H:%M:%S.%f")


def fmt_at(t: dt.datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def norm_at(s: str) -> str:
    return fmt_at(parse_at(s))


class Store(NamedTuple):
    held: list      # dicts, ordered by (policy_id, declared_at)
    policy: list    # label_policy rows: dicts of policy_id, declared_by, declared_at


def parse_store(text: str) -> Store:
    try:
        doc = json.loads(text.strip())
        held = [dict(r) for r in doc["held"]]
        policy = [dict(r) for r in doc["policy"]]
        for r in held:
            r["declared_at"] = norm_at(r["declared_at"])
            r["declaration"]["dimensions"]
        for r in policy:
            r["declared_at"] = norm_at(r["declared_at"])
    except (ValueError, KeyError, TypeError):
        raise Refusal("could not read the label policy rows") from None
    held.sort(key=lambda r: (r["policy_id"], r["declared_at"]))
    return Store(held, policy)


def file_declaration(p) -> dict:
    return {"policy_id": p.policy_id,
            "dimensions": [{"name": d.name, "type": d.type, "vocabulary": list(d.vocabulary),
                            "has_author": d.has_author, "owner": d.owner,
                            "widen_roles": sorted(p.widen_roles[d.name])}
                           for d in p.declaration.dimensions]}


def _compare(p, cur: dict) -> tuple[list, int, bool]:
    """(refusals as (reason, detail), values added, differs in the copy-row sense)."""
    copy = cur["reason"] == COPY_REASON
    new = file_declaration(p)
    old_dims = {d.get("name"): d for d in cur["declaration"].get("dimensions", [])}
    new_dims = {d["name"]: d for d in new["dimensions"]}
    removed: list[str] = []
    reused: list[str] = []
    added = 0
    for n in sorted(set(old_dims) | set(new_dims)):
        if n not in old_dims:
            reused.append(f"dimension_added:{n}")
            continue
        if n not in new_dims:
            reused.append(f"dimension_removed:{n}")
            continue
        o, d = old_dims[n], new_dims[n]
        if o.get("type") != d["type"]:
            reused.append(f"type:{n}")
        if o.get("has_author") != d["has_author"]:
            reused.append(f"has_author:{n}")
        if not copy and o.get("owner") != d["owner"]:
            reused.append(f"owner:{n}")
        if not copy and o.get("widen_roles") != d["widen_roles"]:
            reused.append(f"widen_roles:{n}")
        ov, nv = list(o.get("vocabulary", [])), d["vocabulary"]
        gone = set(ov) - set(nv)
        if gone:
            removed.append(f"{n}={len(gone)}")
        added += len(set(nv) - set(ov))
        if d["type"] == HIERARCHICAL and not gone and [v for v in nv if v in set(ov)] != ov:
            reused.append(f"level_order:{n}")
    if not copy:
        for col in ("policy_identifier", "exports_4774", "review_period", "supersedes"):
            if cur.get(col) != getattr(p, col):
                reused.append(col)
    refusals = []
    if removed:
        refusals.append(("vocabulary_value_removed", ",".join(removed)))
    if reused:
        refusals.append(("policy_id_reused", ",".join(reused)))
    return refusals, added, copy


class Plan(NamedTuple):
    actions: list     # (verb, policy_id, detail...) tuples
    refusals: list    # (policy_id, reason, detail)
    inserts: list     # held rows to insert, as dicts
    policy_insert: "dict | None"
    activate: "tuple | None"   # (policy_id, declared_at)
    not_in_index: list

    @property
    def idle(self) -> bool:
        return not (self.inserts or self.policy_insert or self.activate or self.refusals)


def make_plan(ps, store: Store) -> Plan:
    actions, refusals, inserts = [], [], []
    held_ids = {r["policy_id"] for r in store.held}
    newest: dict[str, dict] = {}
    for r in store.held:
        newest[r["policy_id"]] = r  # sorted ascending: the last is the newest
    final_newest: dict[str, str] = {k: v["declared_at"] for k, v in newest.items()}
    for pid, p in ps.policies.items():
        at = norm_at(p.declared_at)
        row = {"policy_id": pid, "declared_at": at, "declaration": file_declaration(p),
               "policy_identifier": p.policy_identifier, "exports_4774": p.exports_4774,
               "review_period": p.review_period, "supersedes": p.supersedes,
               "declared_by": p.declared_by, "reason": p.reason}
        if p.supersedes is not None and p.supersedes not in held_ids and p.supersedes not in ps.policies:
            refusals.append((pid, "supersedes_unknown", ""))
        cur = newest.get(pid)
        if cur is None:
            actions.append(("declare", pid, f"dimensions={len(p.declaration.dimensions)}"))
            inserts.append(row)
            final_newest[pid] = at
            continue
        found, added, copy = _compare(p, cur)
        if not found and added == 0 and not copy:
            actions.append(("unchanged", pid))
            continue
        if not found and at <= cur["declared_at"]:
            found = [("policy_id_reused", "declared_at_not_later")]
        for reason, detail in found:
            refusals.append((pid, reason, detail))
        if found:
            continue
        actions.append(("redeclare", pid, f"added={added}"))
        inserts.append(row)
        final_newest[pid] = at
    # label_policy
    nb = ps.policies[ps.no_body]
    policy_insert = None
    if not store.policy:
        policy_insert = {"policy_id": ps.no_body, "declared_by": nb.declared_by,
                         "declared_at": norm_at(nb.declared_at)}
        actions.append(("insert_label_policy", ps.no_body))
    elif store.policy[0]["policy_id"] == ps.no_body:
        actions.append(("label_policy_unchanged", ps.no_body))
    else:
        refusals.append((ps.no_body, "no_body_id_changed", ""))
    # the active flag
    activate = None
    want = (ps.active, final_newest.get(ps.active))
    if want[1] is not None:
        now_active = [(r["policy_id"], r["declared_at"]) for r in store.held if r["active"]]
        replaced = any(i["policy_id"] == ps.active for i in inserts)
        if replaced or now_active != [want]:
            activate = want
            actions.append(("activate", ps.active))
    others = sorted(held_ids - set(ps.policies))
    return Plan(actions, sorted(refusals), inserts, policy_insert, activate, others)


def render(plan: Plan) -> list[str]:
    lines = ["\t".join(a) for a in plan.actions]
    lines += ["\t".join(["refused", pid, reason] + ([d] if d else [])) for pid, reason, d in plan.refusals]
    lines += [f"held, not in the index\t{pid}" for pid in plan.not_in_index]
    return lines


def plan_digest(plan: Plan, ps, store: Store) -> str:
    doc = {
        "actions": [list(a) for a in plan.actions],
        "refusals": [list(r) for r in plan.refusals],
        "files": {k: ps.sha256[k] for k in sorted(ps.sha256)},
        "held": [[r["policy_id"], r["declared_at"], bool(r["active"]), r["declaration"]] for r in store.held],
        "policy": [[r["policy_id"], r["declared_at"]] for r in store.policy],
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


# --------------------------------------------------------------------------
# SQL
# --------------------------------------------------------------------------

def _nl(v) -> str:
    return "NULL" if v is None else lit(v)


def _held_state(store: Store) -> str:
    return ",".join(f"{r['policy_id']}|{r['declared_at']}|{'true' if r['active'] else 'false'}"
                    for r in store.held)


def write_inner_sql(plan: Plan, store: Store) -> str:
    """Everything after BEGIN and before COMMIT: the lock, the re-check of what
    the plan read, the inserts and the activation. No BEGIN, COMMIT or SET."""
    ts = _TS_SQL.format(c="declared_at")
    out = [
        "LOCK TABLE label_policy, label_policy_held IN SHARE ROW EXCLUSIVE MODE;",
        "DO $chk$ BEGIN "
        "IF (SELECT coalesce(string_agg(policy_id || '|' || " + ts + " || '|' || active::text, ',' "
        "ORDER BY policy_id COLLATE \"C\", declared_at), '') FROM label_policy_held) "
        f"IS DISTINCT FROM {lit(_held_state(store))} THEN "
        "RAISE EXCEPTION 'label_policy_held changed since the plan was read'; END IF; "
        "IF (SELECT coalesce(string_agg(policy_id, ','), '') FROM label_policy) "
        f"IS DISTINCT FROM {lit(','.join(r['policy_id'] for r in store.policy))} THEN "
        "RAISE EXCEPTION 'label_policy changed since the plan was read'; END IF; "
        "END $chk$;",
    ]
    for r in plan.inserts:
        out.append(
            "INSERT INTO label_policy_held (policy_id, declared_at, declaration, policy_identifier, "
            "exports_4774, review_period, supersedes, declared_by, reason, active) VALUES ("
            f"{lit(r['policy_id'])}, {lit(r['declared_at'])}::timestamptz, "
            f"{lit(json.dumps(r['declaration'], sort_keys=True))}::jsonb, {_nl(r['policy_identifier'])}, "
            f"{'true' if r['exports_4774'] else 'false'}, {_nl(r['review_period'])}, {_nl(r['supersedes'])}, "
            f"{lit(r['declared_by'])}, {lit(r['reason'])}, false);")
    if plan.policy_insert:
        r = plan.policy_insert
        out.append("INSERT INTO label_policy (policy_id, declared_by, declared_at, declaration) VALUES ("
                   f"{lit(r['policy_id'])}, {lit(r['declared_by'])}, {lit(r['declared_at'])}::timestamptz, NULL);")
    if plan.activate:
        pid, at = plan.activate
        out += ["UPDATE label_policy_held SET active = false WHERE active;",
                f"UPDATE label_policy_held SET active = true WHERE policy_id = {lit(pid)} "
                f"AND declared_at = {lit(at)}::timestamptz;",
                "DO $act$ BEGIN IF (SELECT count(*) FROM label_policy_held WHERE active) <> 1 THEN "
                "RAISE EXCEPTION 'activation did not leave exactly one active row'; END IF; END $act$;",
                # Restamp every stored declaration under the policy just made
                # active, in this transaction (migration 20261213000000: the
                # trigger reads the active row, and correlations follow through
                # its AFTER trigger). The count is kept in a session setting so
                # write_sql can print it after COMMIT, whatever the psql version.
                "WITH u AS (UPDATE asset_declaration SET updated_at = updated_at RETURNING 1) "
                "SELECT set_config('" + RESTAMP_GUC + "', count(*)::text, false) FROM u;",
                # Then every registry row (migration 20261214000000), after the
                # declarations: the follow trigger reaches only rows whose
                # declaration's label changed, and a row with no declaration
                # must be restamped too.
                "WITH u AS (UPDATE asset_registry SET asset_id = asset_id RETURNING 1) "
                "SELECT set_config('" + RESTAMP_REGISTRY_GUC + "', count(*)::text, false) FROM u;"]
    return "\n".join(out)


def write_sql(plan: Plan, store: Store) -> str:
    """One statement string for one psql -c (ON_ERROR_STOP is set by Kube): a
    multi-statement simple query stops at its first error, the open transaction
    is never committed and the session ends."""
    sql = ("BEGIN; SET LOCAL lock_timeout = '5s'; SET LOCAL statement_timeout = '120s';\n"
           + write_inner_sql(plan, store) + "\nCOMMIT;")
    if plan.activate:
        sql += ("\nSELECT 'restamped' || chr(9) || coalesce(current_setting('" + RESTAMP_GUC
                + "', true), 'unknown');"
                "\nSELECT 'restamped_registry' || chr(9) || coalesce(current_setting('" + RESTAMP_REGISTRY_GUC
                + "', true), 'unknown');")
    return sql


# --------------------------------------------------------------------------
# Cluster steps
# --------------------------------------------------------------------------

def read_store(kube: Kube) -> Store:
    parts = kube.psql(EXISTS_SQL).strip().split("\t")
    if parts[:2] != ["t", "t"]:
        raise Refusal("migration_not_applied: label_policy_held is absent "
                      "(migration 20261203000000)")
    return parse_store(kube.psql(READ_SQL))


def step(kube: Kube, ps, write: bool, expect: "str | None", out=None, err=None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    store = read_store(kube)
    plan = make_plan(ps, store)
    digest = plan_digest(plan, ps, store)
    for line in render(plan):
        out.write(line + "\n")
    if plan.idle:
        out.write("nothing to do\n")
    out.write(f"plan_digest\t{digest}\n")
    if plan.refusals:
        err.write(f"REFUSED: {len(plan.refusals)} refusal(s) above; nothing written\n")
        return EXIT_REFUSED
    if not write:
        return EXIT_OK
    if expect != digest:
        err.write("REFUSED: --expect does not equal the plan digest recomputed now; nothing written\n")
        return EXIT_REFUSED
    if plan.idle:
        return EXIT_OK
    wrote = kube.psql(write_sql(plan, store))
    if plan.activate:
        m = re.search(r"^restamped\t(\d+)$", wrote, re.M)
        out.write("restamped\t" + (m.group(1) if m else "not reported") + "\tdeclaration rows\n")
        m = re.search(r"^restamped_registry\t(\d+)$", wrote, re.M)
        out.write("restamped\t" + (m.group(1) if m else "not reported") + "\tasset_registry rows\n")
    after = read_store(kube)
    again = make_plan(ps, after)
    if again.refusals or any(a[0] not in ("unchanged", "label_policy_unchanged") for a in again.actions) \
            or again.inserts or again.policy_insert or again.activate:
        err.write("REFUSED: after the write the store does not match the index "
                  "(a re-plan is not all unchanged); look before anything else\n")
        for line in render(again):
            err.write(line + "\n")
        return EXIT_REFUSED
    out.write("written\tverified all unchanged\n")
    return EXIT_OK


def main(argv: "list[str] | None" = None, run=subprocess.run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="read-only: print the plan and its digest")
    mode.add_argument("--write", action="store_true", help="apply the plan; needs --expect")
    ap.add_argument("--expect", help="the plan_digest the dry-run printed (with --write)")
    ap.add_argument("--index", required=True, help="the policy index file the PEP mounts")
    ap.add_argument("--helm-dir", required=True)
    ap.add_argument("--context", help="must equal the context the guard asserts")
    ap.add_argument("-n", "--namespace", required=True)
    ap.add_argument("--pod", required=True, help="the store pod to exec psql in")
    ap.add_argument("--db", default="openddil")
    ap.add_argument("--user", default="openddil")
    args = ap.parse_args(argv)
    if args.write and args.expect is None:
        ap.error("--write requires --expect DIGEST")
    if args.dry_run and args.expect is not None:
        ap.error("--expect is refused with --dry-run")
    if args.expect is not None and not re.fullmatch(r"[0-9a-f]{64}", args.expect):
        ap.error("--expect must be a 64-digit lowercase hex digest")
    try:
        ps = load_policy_set(args.index)
    except PolicyFileError as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        ctx = run_guard(pathlib.Path(args.helm_dir), run=run)
        if args.context and args.context != ctx:
            raise Refusal(f"--context {args.context} is not the asserted context {ctx}")
        kube = Kube(ctx, args.namespace, args.pod, args.db, args.user, run=run)
        return step(kube, ps, args.write, args.expect)
    except Refusal as r:
        print(f"REFUSED: {r.reason}", file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
