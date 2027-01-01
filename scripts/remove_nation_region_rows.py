#!/usr/bin/env python3
"""Remove the nation-mode rows left in the three region rollup tables.

Migration 20261214000000_region_registry_label.sql adds label_key, label and
label_declared_under to region_fleet_summary, region_top_factors and
region_wear_trends. Their primary key is (region_id, releasability_class). In
label mode (a held policy is active) the projector writes the class's lk2 key
("lk2:...") into releasability_class, so a region's rows come out under new
keys. The rows written earlier in nation mode (a class such as "ATL,BDR", or
"") stay, and nothing removes them. In label mode they are stale.

A NATION-MODE ROW is one for which

    label_key IS NULL AND label IS NULL AND releasability_class NOT LIKE 'lk2:%'

and whose region_id has at least one label-mode row (releasability_class LIKE
'lk2:%') in any of the three tables (NATION_ROW below, used by both modes and
the kept count). A row with any label_key, including 'refused:...', is never
touched, and neither is a row whose class is an lk2 key.

A region's nation rows go only once that region has an lk2 row in any of the
three tables. A region the projector has not yet written an lk2 row for is
still on nation classes in practice, so its nation rows are its live rows and
would vanish until the next sweep. Such rows are kept, and both modes print, per
table and region, "<table>\\tregion=<id>\\tkept_no_label_rows=<n>" for them
(after the table lines in the dry mode, after the deleted lines in the delete
mode); keeping a lagging region is not a refusal and the exit status stays 0.
Run the script again once that region has lk2 rows.

The dry counts and the delete are separate reads. A dry count read earlier can
differ from the delete's own RETURNING counts if the projector writes in
between; the delete's counts are the figure for what was removed.

TWO INVOCATIONS, NEVER ONE
    python scripts/remove_nation_region_rows.py          --helm-dir ../openddil-helm -n NS --pod POD
        the default. Reads only. Prints "<table>\\t<n>" (rows it would delete)
        and "<table>\\tkept=<n>" (label-mode rows it would keep) per table, and
        "total\\t<n>". Runs no DELETE, UPDATE or INSERT.
    python scripts/remove_nation_region_rows.py --delete --helm-dir ../openddil-helm -n NS --pod POD
        deletes. Without --delete nothing is written. The three DELETEs run as
        one statement, so in one transaction, with lock_timeout and
        statement_timeout set (5s lock, 120s statement, both inside the 150s that
        bounds each kubectl call). Every other call sets a 30s statement_timeout.
        Every kubectl call is stopped after 150s. It prints "<table>\\tdeleted=<n>" and
        "total\\tdeleted=<n>", taken from the DELETEs' own RETURNING rows, not
        from a separate count. A second run deletes 0.

REFUSALS (exit 3, nothing written). --delete refuses when
  (a) any of the three tables lacks label_key or region_id (20261214000000 is
      not applied);
  (b) no row of label_policy_held has active = true. With no held policy the
      projector still writes nation-mode rows, so they are live data.
Neither refusal is retried. The dry mode refuses on (a) only.

WHAT IT COSTS. Each deleted row is an Electric shape delete: every shape over
these tables sees one message per row. Run it once, after the policy is active
and the projector writes lk2 classes, and read the dry output first.

EXIT CODES: 0 done, 3 refused, 4 outcome unknown (a kubectl call timed out: read
the tables before a re-run), 78 the cluster guard refused.

THE CLUSTER GUARD runs first: the chart's scripts/lib/require-cluster.sh, as in
scripts/backfill_label_key.py. Its exit 78 is a halt. Every kubectl call is then
pinned to the context it asserted. --context, when given, must equal that
asserted context or the run is refused.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import subprocess
import sys

EXIT_OK = 0
EXIT_REFUSED = 3
EXIT_UNKNOWN = 4
EXIT_GUARD = 78

TABLES: tuple[str, ...] = ("region_fleet_summary", "region_top_factors", "region_wear_trends")

# The old nation-mode test, on the row alone.
NATION_CLASS = "label_key IS NULL AND label IS NULL AND releasability_class NOT LIKE 'lk2:%'"

# Regions with a label-mode row in any of the three tables.
LABEL_REGIONS = "SELECT region_id FROM " + " UNION SELECT region_id FROM ".join(
    f'"{t}" WHERE releasability_class LIKE \'lk2:%\'' for t in TABLES)

# One definition of a nation-mode row to remove, used by the dry count, the kept
# count and the DELETE: nation-class, and its region has label-mode rows.
NATION_ROW = f"{NATION_CLASS} AND region_id IN ({LABEL_REGIONS})"

STMT_TIMEOUT = "30s"
KUBECTL_TIMEOUT_S = 150

POLICY_SQL = "SELECT count(*) FROM label_policy_held WHERE active"
DELETED_TAG = "deleted"


class Unknown(Exception):
    """A kubectl call timed out: what it did in the pod is not known."""

    def __init__(self, what: str):
        super().__init__(what)
        self.what = what


class Refusal(Exception):
    """A refusal. Halts the run; `state` names what was and was not done."""

    def __init__(self, reason: str, state: dict | None = None):
        super().__init__(reason)
        self.reason = reason
        self.state = state or {}


# --------------------------------------------------------------------------
# Pure: SQL text
# --------------------------------------------------------------------------

def ident(name: str) -> str:
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", name):
        raise ValueError(f"not a plain identifier: {name!r}")
    return '"' + name + '"'


def lit(value) -> str:
    s = str(value)
    if "\x00" in s:
        raise ValueError("NUL in a value")
    return "'" + s.replace("'", "''") + "'"


def columns_sql() -> str:
    names = ", ".join(lit(t) for t in TABLES)
    return ("SELECT table_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND column_name IN ('label_key', 'region_id') "
            f"AND table_name IN ({names}) GROUP BY table_name HAVING count(*) = 2 ORDER BY 1")


def count_sql(table: str) -> str:
    """Rows the delete would remove."""
    return f"SELECT count(*) FROM {ident(table)} WHERE {NATION_ROW}"


def kept_sql(table: str) -> str:
    """Rows the delete would keep."""
    return f"SELECT count(*) FROM {ident(table)} WHERE NOT ({NATION_ROW})"


def lagging_sql(table: str) -> str:
    """Nation-class rows kept because their region has no label-mode row."""
    return (f"SELECT region_id, count(*) FROM {ident(table)} WHERE {NATION_CLASS} "
            f"AND NOT (region_id IN ({LABEL_REGIONS})) GROUP BY region_id ORDER BY region_id")


def delete_sql(tables: tuple[str, ...] = TABLES) -> str:
    """The deletes, as ONE statement: each table's DELETE is a data-modifying
    CTE and all run in one transaction. It returns one row, the tag 'deleted'
    then the rows each DELETE removed, in table order."""
    ctes = ", ".join(
        f"d{i} AS (DELETE FROM {ident(t)} WHERE {NATION_ROW} RETURNING 1)"
        for i, t in enumerate(tables))
    counts = ", ".join(f"(SELECT count(*) FROM d{i})" for i in range(len(tables)))
    return f"WITH {ctes} SELECT {lit(DELETED_TAG)}, {counts}"


def parse_deleted(out: str, width: int = len(TABLES)) -> list[int]:
    for line in out.splitlines():
        parts = line.rstrip("\r").split("\t")
        if parts[0] == DELETED_TAG:
            if len(parts) != width + 1:
                break
            try:
                return [int(p) for p in parts[1:]]
            except ValueError:
                break
    raise Refusal(f"unexpected delete result: {out.strip()[:200]!r}")


# --------------------------------------------------------------------------
# Cluster (the guard, then kubectl exec psql)
# --------------------------------------------------------------------------

def run_guard(helm_dir: pathlib.Path, run=subprocess.run) -> str:
    guard = helm_dir / "scripts" / "lib" / "require-cluster.sh"
    if not guard.is_file():
        raise Refusal(f"no cluster guard at {guard}")
    p = run(["bash", "-c", '. "$1"', "_", str(guard)], capture_output=True, text=True)
    sys.stderr.write(p.stderr)
    if p.returncode != 0:
        sys.exit(EXIT_GUARD if p.returncode == EXIT_GUARD else EXIT_REFUSED)
    m = re.search(r"^cluster: (\S+) \(asserted\)$", p.stdout, re.M)
    if not m:
        raise Refusal("the guard passed but printed no asserted context")
    return m.group(1)


class Kube:
    def __init__(self, context: str, namespace: str, pod: str, db: str,
                 user: str = "openddil", run=subprocess.run):
        self.base = ["kubectl", "--context", context, "-n", namespace]
        self.pod, self.db, self.user, self.run = pod, db, user, run

    def argv(self, sql: str, timeouts: bool) -> list[str]:
        a = self.base + ["exec", self.pod, "--", "psql", "-q", "-U", self.user,
                         "-d", self.db, "-v", "ON_ERROR_STOP=1", "-tA", "-F", "\t"]
        if timeouts:
            a += ["-c", "SET lock_timeout = '5s'", "-c", "SET statement_timeout = '120s'"]
        else:
            a += ["-c", f"SET statement_timeout = '{STMT_TIMEOUT}'"]
        return a + ["-c", sql]

    def psql(self, sql: str, timeouts: bool = False) -> str:
        try:
            p = self.run(self.argv(sql, timeouts), capture_output=True, text=True,
                         timeout=KUBECTL_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise Unknown("the delete" if timeouts else "a read") from None
        if p.returncode != 0:
            raise Refusal(f"psql in {self.pod}: {p.stderr.strip()[:500]}")
        return p.stdout


def write_lagging(kube: Kube, out) -> None:
    for t in TABLES:
        for line in kube.psql(lagging_sql(t)).splitlines():
            parts = line.rstrip("\r").split("\t")
            if len(parts) != 2:
                continue
            out.write(f"{t}\tregion={parts[0]}\tkept_no_label_rows={parts[1]}\n")


def check_ready(kube: Kube, need_policy: bool) -> None:
    have = set(kube.psql(columns_sql()).split())
    missing = [t for t in TABLES if t not in have]
    if missing:
        raise Refusal("label_key or region_id is missing on: " + ", ".join(missing)
                      + " (the migration 20261214000000 is not applied)")
    if need_policy:
        try:
            n = int(kube.psql(POLICY_SQL).strip())
        except ValueError:
            raise Refusal("could not read label_policy_held")
        if n == 0:
            raise Refusal("no held label policy is active: the projector still writes"
                          " nation-mode rows, so they are live data")


def step_dry(kube: Kube, out=None) -> int:
    out = out or sys.stdout
    check_ready(kube, need_policy=False)
    total = 0
    for t in TABLES:
        n = int(kube.psql(count_sql(t)).strip())
        k = int(kube.psql(kept_sql(t)).strip())
        total += n
        out.write(f"{t}\t{n}\n{t}\tkept={k}\n")
    out.write(f"total\t{total}\n")
    write_lagging(kube, out)
    return EXIT_OK


def step_delete(kube: Kube, out=None) -> int:
    out = out or sys.stdout
    check_ready(kube, need_policy=True)
    counts = parse_deleted(kube.psql(delete_sql(), timeouts=True))
    for t, n in zip(TABLES, counts):
        out.write(f"{t}\tdeleted={n}\n")
    out.write(f"total\tdeleted={sum(counts)}\n")
    write_lagging(kube, out)
    return EXIT_OK


def main(argv: list[str] | None = None, run=subprocess.run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--delete", action="store_true",
                    help="delete the rows; without it nothing is written")
    ap.add_argument("--helm-dir", required=True)
    ap.add_argument("--context", help="must equal the context the guard asserts")
    ap.add_argument("-n", "--namespace", required=True)
    ap.add_argument("--pod", required=True, help="the store pod to exec psql in")
    ap.add_argument("--db", default="openddil")
    ap.add_argument("--user", default="openddil")
    args = ap.parse_args(argv)
    try:
        ctx = run_guard(pathlib.Path(args.helm_dir), run=run)
        if args.context and args.context != ctx:
            raise Refusal(f"--context {args.context} is not the asserted context {ctx}")
        kube = Kube(ctx, args.namespace, args.pod, args.db, args.user, run=run)
        return step_delete(kube) if args.delete else step_dry(kube)
    except Refusal as r:
        print(f"REFUSED: {r.reason}", file=sys.stderr)
        if r.state:
            print(json.dumps(r.state, indent=2, sort_keys=True), file=sys.stderr)
        return EXIT_REFUSED
    except Unknown as u:
        print(f"OUTCOME UNKNOWN: kubectl exec did not finish within {KUBECTL_TIMEOUT_S}s "
              f"during {u.what}. The kubectl client was stopped; the psql session in the "
              "pod may still be running, and the delete may or may not have committed. "
              "Read the tables with the dry mode (no --delete) before a re-run.",
              file=sys.stderr)
        return EXIT_UNKNOWN


if __name__ == "__main__":
    sys.exit(main())
