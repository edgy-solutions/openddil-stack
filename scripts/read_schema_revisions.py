#!/usr/bin/env python3
"""Compare the migrations a store applied with a tree's atlas.sum.

Atlas records what it applied in the table atlas_schema_revisions in the schema
atlas_schema_revisions (atlas_schema_revisions.atlas_schema_revisions, found by
applying schema/migrations with arigaio/atlas:0.32.0 to postgres:15). One row
per file: version, description, type, applied, total, hash, error.

HOW `hash` RELATES TO atlas.sum. The row's hash is the file's own atlas.sum
value without the "h1:" prefix: for the line
    20260514040446_phase4a_pipeline_tables.sql h1:xGr2...
the row holds version 20260514040446, description phase4a_pipeline_tables and
hash xGr2... (the test in tests/test_read_schema_revisions.py applies every
file and checks all of them). The compare is therefore: the tree's line for
<version>_<description>.sql, minus "h1:", equals the row's hash. It is not the
first (total) line of atlas.sum. atlas.sum's per-file hashes chain (a line covers the
files before it), so one edited file turns itself and every later file HASH-DIFFERS;
the earliest HASH-DIFFERS in version order is the file that was edited.

TYPE. atlas's RevisionType is a bit set (ariga.io/atlas sql/migrate/migrate.go):
baseline 1 (1<<0), execute 2 (1<<1, what a normal apply writes), resolved 4.
A baseline row (type 1) is listed as BASELINE and not compared: it records a
version the store was told to start after, not a file's hash (its hash and
description are empty). The test applies
with --baseline to see a real type-1 row.

VERDICTS per row: MATCH (hash equal and applied = total), HASH-DIFFERS (the
file was edited after this store applied it), PARTIAL (applied < total, or
error not empty; wins over HASH-DIFFERS), NOT-IN-TREE (the tree has no such
file), BASELINE. A tree file with no row is NOT-APPLIED.

TWO MODES
  live     reads the store: helm's cluster guard first (exit 78 on a refusal),
           then one `kubectl exec <pod> -- psql` running a read-only transaction.
           scripts/backfill_label_key.py's run_guard and Kube are reused, not copied.
  offline  --from-tsv FILE reads the same rows from a file saved by a reader.

EXIT CODES: 0 all MATCH (and BASELINE), 1 any other verdict, 2 bad input,
78 the cluster guard refused.

Standard library only.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import pathlib
import subprocess
import sys

EXIT_OK, EXIT_DIFFERS, EXIT_BAD, EXIT_GUARD = 0, 1, 2, 78
BASELINE_TYPE = 1
COLUMNS = ("version", "description", "type", "applied", "total", "hash", "error")

# Three -c commands in one psql session: psql prints only the last result of a
# single multi-statement -c, and that would be COMMIT.
TXN = ("START TRANSACTION READ ONLY",
       """SELECT version, description, type, applied, total, hash,
       replace(replace(coalesce(error, ''), E'\\t', ' '), E'\\n', ' ')
  FROM atlas_schema_revisions.atlas_schema_revisions
 ORDER BY version""",
       "COMMIT")

EPILOG = """To save the rows by hand (read-only), run in the store's pod:

  psql -q -U openddil -d openddil -v ON_ERROR_STOP=1 -tA -F $'\\t' \\
    -c "%s" \\
    -c "%s" \\
    -c "%s" > REVISIONS.tsv

then: read_schema_revisions.py --from-tsv REVISIONS.tsv --sum schema/migrations/atlas.sum
Columns, tab-separated: %s. A first line starting "version<TAB>" is skipped.""" % (
    TXN[0], " ".join(TXN[1].split()), TXN[2], ", ".join(COLUMNS))


class BadInput(Exception):
    pass


def parse_sum(text: str) -> tuple[str, dict[str, str]]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines or not lines[0].startswith("h1:") or " " in lines[0].strip():
        raise BadInput("atlas.sum: the first line is not a total hash (h1:...)")
    files: dict[str, str] = {}
    for ln in lines[1:]:
        parts = ln.split()
        if len(parts) != 2 or not parts[1].startswith("h1:") or not parts[0].endswith(".sql"):
            raise BadInput(f"atlas.sum: bad line {ln[:80]!r}")
        files[parts[0]] = parts[1][3:]
    return lines[0].strip()[3:], files


def parse_rows(text: str) -> list[dict]:
    rows = []
    for n, ln in enumerate(text.split("\n"), 1):
        ln = ln.rstrip("\r")
        if not ln.strip() or (n == 1 and ln.startswith("version\t")):
            continue
        f = ln.split("\t")
        if len(f) != len(COLUMNS):
            raise BadInput(f"revisions line {n}: {len(f)} columns, want {len(COLUMNS)}")
        r = dict(zip(COLUMNS, f))
        for k in ("type", "applied", "total"):
            try:
                r[k] = int(r[k])
            except ValueError:
                raise BadInput(f"revisions line {n}: {k} is not an integer")
        # atlas writes a baseline row with an empty hash (seen by the test against a store)
        if not r["version"] or (not r["hash"] and r["type"] != BASELINE_TYPE):
            raise BadInput(f"revisions line {n}: empty version or hash")
        rows.append(r)
    return rows


def compare(rows: list[dict], files: dict[str, str]) -> list[dict]:
    out, seen = [], set()
    for r in sorted(rows, key=lambda x: x["version"]):
        name = f"{r['version']}_{r['description']}.sql"
        seen.add(name)
        want = files.get(name)
        if r["type"] == BASELINE_TYPE:
            v = "BASELINE"
        elif want is None:
            v = "NOT-IN-TREE"
        elif r["applied"] < r["total"] or r["error"]:
            v = "PARTIAL"
        elif r["hash"] != want:
            v = "HASH-DIFFERS"
        else:
            v = "MATCH"
        out.append({"file": name, "verdict": v, "type": r["type"], "applied": r["applied"],
                    "total": r["total"], "error": r["error"], "store_hash": r["hash"],
                    "tree_hash": want or ""})
    for name in sorted(files):
        if name not in seen:
            out.append({"file": name, "verdict": "NOT-APPLIED", "type": None, "applied": None,
                        "total": None, "error": "", "store_hash": "", "tree_hash": files[name]})
    out.sort(key=lambda x: x["file"])
    return out


def summarize(results: list[dict]) -> tuple[dict, str]:
    counts: dict[str, int] = {}
    for r in results:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    bad = {k: v for k, v in counts.items() if k not in ("MATCH", "BASELINE")}
    if not bad:
        return counts, f"SCHEMA-REVISIONS: MATCH ({counts.get('MATCH', 0)} files)"
    return counts, "SCHEMA-REVISIONS: DIFFERS (%d: %s)" % (
        sum(bad.values()), ", ".join(f"{k}={bad[k]}" for k in sorted(bad)))


def _load_backfill():
    p = pathlib.Path(__file__).with_name("backfill_label_key.py")
    spec = importlib.util.spec_from_file_location("backfill_label_key_shared", p)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def read_live(args, run) -> tuple[str, str]:
    bf = _load_backfill()
    try:
        ctx = bf.run_guard(pathlib.Path(args.helm_dir), run=run)
    except SystemExit as e:
        if e.code == EXIT_GUARD:
            raise
        raise BadInput("the cluster guard failed (not a refusal of the context)")
    except bf.Refusal as r:
        raise BadInput(r.reason)
    if args.context != ctx:
        raise BadInput(f"--context {args.context} is not the asserted context {ctx}")
    kube = bf.Kube(ctx, args.namespace, args.pod, args.db, args.user, run=run)
    try:
        argv = kube.argv(TXN[1], False)[:-2]  # the shared psql prefix, without its -c
        for c in TXN:
            argv += ["-c", c]
        p = run(argv, capture_output=True, text=True)
    except bf.Refusal as r:
        raise BadInput(r.reason)
    if p.returncode != 0:
        raise BadInput(f"psql in {args.pod}: {p.stderr.strip()[:500]}")
    out = p.stdout
    return out, f"store: context={ctx} pod={args.pod} db={args.db}"


def main(argv=None, run=subprocess.run, out=None) -> int:
    out = out or sys.stdout
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0], epilog=EPILOG,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sum", required=True, help="the tree's schema/migrations/atlas.sum")
    ap.add_argument("--json", help="write the result here")
    ap.add_argument("--from-tsv", help="offline: rows saved by a reader")
    ap.add_argument("--helm-dir")
    ap.add_argument("--context")
    ap.add_argument("-n", "--namespace")
    ap.add_argument("--pod")
    ap.add_argument("--db", default="openddil")
    ap.add_argument("--user", default="openddil")
    args = ap.parse_args(argv)
    try:
        if args.from_tsv:
            if any([args.helm_dir, args.context, args.namespace, args.pod]):
                raise BadInput("--from-tsv does not take the live options")
        elif not all([args.helm_dir, args.context, args.namespace, args.pod]):
            raise BadInput("live mode needs --helm-dir --context -n --pod; or use --from-tsv")
        try:
            sum_bytes = pathlib.Path(args.sum).read_bytes()
            total, files = parse_sum(sum_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError) as e:
            raise BadInput(f"cannot read {args.sum}: {e}")
        if args.from_tsv:
            try:
                text = pathlib.Path(args.from_tsv).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as e:
                raise BadInput(f"cannot read {args.from_tsv}: {e}")
            where = f"store: tsv={args.from_tsv}"
        else:
            text, where = read_live(args, run)
        rows = parse_rows(text)
    except BadInput as e:
        print(f"BAD INPUT: {e}", file=sys.stderr)
        return EXIT_BAD
    except SystemExit as e:  # the guard's 78
        return int(e.code)
    results = compare(rows, files)
    counts, verdict = summarize(results)
    w = out.write
    w(where + "\n")
    w(f"atlas.sum total: h1:{total}\n")
    for r in results:
        extra = ""
        if r["verdict"] in ("HASH-DIFFERS", "PARTIAL", "NOT-IN-TREE"):
            extra = f"  store={r['store_hash']} tree={r['tree_hash'] or '-'}"
        if r["verdict"] == "PARTIAL":
            extra += f"  applied={r['applied']}/{r['total']} error={r['error'] or '-'}"
        w(f"{r['verdict']}\t{r['file']}{extra}\n")
    w("counts: " + ", ".join(f"{k}={counts[k]}" for k in sorted(counts)) + "\n")
    w(verdict + "\n")
    if args.json:
        doc = {"sum_sha256": hashlib.sha256(sum_bytes).hexdigest(), "sum_total": "h1:" + total,
               "rows": results, "counts": counts, "verdict": verdict}
        pathlib.Path(args.json).write_text(json.dumps(doc, indent=2, sort_keys=True) + "\n",
                                           encoding="utf-8")
    return EXIT_OK if verdict.startswith("SCHEMA-REVISIONS: MATCH") else EXIT_DIFFERS


if __name__ == "__main__":
    sys.exit(main())
