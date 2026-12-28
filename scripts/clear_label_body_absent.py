#!/usr/bin/env python3
"""Clear the rows that label_key_stamp refused as label_body_absent.

A row whose label_key is 'refused:label_body_absent' arrived with no label body
while the tier's policy declared a second dimension (migration
20261202000000_label_body_verify.sql). After a policy change those rows are
cleared by one named step: this script sets label_key to NULL on them and on no
other row, and the BEFORE UPDATE trigger then keys each one from its two nation
columns:

    UPDATE <t> SET label_key = NULL
     WHERE label_key = 'refused:label_body_absent'

in batches of 5,000 rows by primary key (keyset), one commit per batch, the
batch count logged to stderr. It is never part of a migration and never runs in
a helm hook.

TWO INVOCATIONS, NEVER ONE
    python scripts/clear_label_body_absent.py --dry-run --helm-dir ../openddil-helm -n NS --pod POD
        reads only. Prints, per table, one line per row a write would clear
        (row<TAB>table<TAB>primary key as a JSON array; only the key columns
        are read), then that table's table<TAB>count line, and last
        total<TAB>n. Writes nothing. A table whose row lines and count differ
        (rows changed between the two reads) is named on stderr.
    python scripts/clear_label_body_absent.py --write --expect N --helm-dir ../openddil-helm -n NS --pod POD
        writes. N is the total the dry-run printed and a person confirmed.
        Exactly one of --dry-run and --write is required; --expect is required
        with --write and refused with --dry-run. The default is never to write.

A row cleared under a nation-only policy is keyed by its two nation columns
alone: its other dimensions are not recovered. A person confirms the list of
rows before the write.

WHAT IT COSTS. Every cleared row is an update, so every Electric shape over
those tables sees a shape update for it. That is why this is a named step with
its own prediction.

REFUSALS (exit 3, nothing written, none retried). The write refuses when:
  * one of the 17 tables lacks label_key (the migration is not applied).
    Only the 17 are checked: a table this script does not clear (one the
    backfill also stamps, such as failure_episodes) never refuses it;
  * label_policy has no row; or the table label_policy_held is absent and the
    declaration is not NULL and declares more than one dimension. The trigger
    would refuse each row again and count it again, so a clear would change
    nothing and raise label_refusal. Where label_policy_held exists the trigger
    reads no declaration and a body-less row is always keyed from its nation
    pair, so only a missing label_policy row refuses. The dry-run still runs
    and prints one line saying that a write would be refused;
  * the recount of the 17 tables does not total N.
After the write it recounts and exits 3 when the rows written are not N or the
count after is not 0. A failed batch names which tables are done and which were
not attempted.

EXIT CODES: 0 done, 3 refused, 78 the cluster guard refused.

THE CLUSTER GUARD runs first in both modes, as in backfill_label_key.py. Its
exit 78 is a halt. Every kubectl call is pinned to the context it asserted.

Standard library only.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import pathlib
import subprocess
import sys

_BACKFILL = pathlib.Path(__file__).resolve().parent / "backfill_label_key.py"
_spec = importlib.util.spec_from_file_location("backfill_label_key_shared", _BACKFILL)
bf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bf)

Refusal, Kube = bf.Refusal, bf.Kube
TABLES, BATCH_SIZE = bf.TABLES, bf.BATCH_SIZE
ident, lit, columns_sql, parse_batch = bf.ident, bf.lit, bf.columns_sql, bf.parse_batch
run_guard = bf.run_guard
EXIT_OK, EXIT_REFUSED, EXIT_GUARD = bf.EXIT_OK, bf.EXIT_REFUSED, bf.EXIT_GUARD

SENTINEL = "refused:label_body_absent"
PREDICATE = f"label_key = {lit(SENTINEL)}"

# How many rows label_policy has, the most dimensions any declaration lists
# (0 for a NULL declaration), read the way label_key_stamp reads them, and
# whether label_policy_held exists (true: a body-less row is always keyed from
# the nation pair and no declaration is read).
POLICY_SQL = (
    "SELECT count(*), coalesce(max(CASE WHEN declaration IS NOT NULL "
    "AND jsonb_typeof(declaration -> 'dimensions') = 'array' "
    "THEN jsonb_array_length(declaration -> 'dimensions') ELSE 0 END), 0), "
    "to_regclass('public.label_policy_held') IS NOT NULL "
    "FROM label_policy"
)


def count_sql(table: str) -> str:
    return f"SELECT count(*) FROM {ident(table)} WHERE {PREDICATE}"


def clear_batch_sql(table: str, pk: tuple[str, ...], after: list | None,
                    size: int = BATCH_SIZE) -> str:
    """One batch: the next `size` refused rows after the key `after`, in
    primary-key order, with label_key set to NULL. Same return columns as
    backfill_label_key.batch_sql: rows cleared, rows in the window, and the
    window's last key as a JSON array (NULL when the window is empty)."""
    if after is not None and len(after) != len(pk):
        raise ValueError("resume key does not match the primary key")
    t = ident(table)
    cols = ", ".join(ident(c) for c in pk)
    keyset = ""
    if after is not None:
        keyset = f" AND ({cols}) > ({', '.join(lit(v) for v in after)})"
    join = " AND ".join(f"x.{ident(c)} = b.{ident(c)}" for c in pk)
    ret = ", ".join(f"x.{ident(c)}" for c in pk)
    last = ", ".join(f"b.{ident(c)}" for c in pk)
    desc = ", ".join(f"b.{ident(c)} DESC" for c in pk)
    return (
        f"WITH b AS (SELECT {cols} FROM {t} "
        f"WHERE {PREDICATE}{keyset} ORDER BY {cols} LIMIT {int(size)}), "
        f"u AS (UPDATE {t} AS x SET label_key = NULL "
        f"FROM b WHERE {join} AND x.{PREDICATE} RETURNING {ret}) "
        "SELECT (SELECT count(*) FROM u), (SELECT count(*) FROM b), "
        f"(SELECT json_build_array({last}) FROM b ORDER BY {desc} LIMIT 1)"
    )


def list_batch_sql(table: str, pk: tuple[str, ...], after: list | None,
                   size: int = BATCH_SIZE) -> str:
    """The dry run's window: the next `size` refused rows after the key `after`,
    in primary-key order, one primary key per row as a JSON array. Read-only:
    only the key columns, no UPDATE, no lock clause. Same predicate and keyset
    comparison as clear_batch_sql."""
    if after is not None and len(after) != len(pk):
        raise ValueError("resume key does not match the primary key")
    cols = ", ".join(ident(c) for c in pk)
    keyset = ""
    if after is not None:
        keyset = f" AND ({cols}) > ({', '.join(lit(v) for v in after)})"
    return (f"SELECT json_build_array({cols}) FROM {ident(table)} "
            f"WHERE {PREDICATE}{keyset} ORDER BY {cols} LIMIT {int(size)}")


def list_refused(kube: Kube, table: str, pk: tuple[str, ...],
                 size: int = BATCH_SIZE) -> list[list]:
    """Every refused primary key of `table`, in order, `size` rows per read."""
    keys: list[list] = []
    after = None
    while True:
        window = []
        for line in kube.psql(list_batch_sql(table, pk, after, size)).splitlines():
            if not line.strip():
                continue
            try:
                key = json.loads(line)
            except ValueError:
                key = None
            if not isinstance(key, list) or len(key) != len(pk):
                raise Refusal(f"unexpected key row: {line[:200]!r}")
            window.append(key)
        keys += window
        if len(window) < size:
            return keys
        after = window[-1]


def plan_clear(runner_rows, table: str, pk: tuple[str, ...], size: int = BATCH_SIZE,
               log=lambda s: None) -> tuple[int, int]:
    """Keyset loop: batches until a window comes back short. Returns (batches
    run, rows cleared). Rows that stay refused cannot loop it."""
    after = None
    batches = rows = 0
    while True:
        out = runner_rows(clear_batch_sql(table, pk, after, size))
        done, window, last = parse_batch(out, len(pk))
        if window == 0:
            break
        batches += 1
        rows += done
        log(f"{table}: batch {batches} cleared {done} of {window} rows (total {rows})")
        if window < size:
            break
        after = last
    return batches, rows


def policy_refusal(rows: int, dims: int, held: bool = False) -> str | None:
    """Why a write would change nothing, or None. With label_policy_held
    present the declaration is not read, so only a missing row refuses."""
    if rows == 0:
        return ("label_policy has no row: the trigger would key every cleared "
                "row NULL")
    if dims > 1 and not held:
        return (f"label_policy's declaration lists {dims} dimensions: the "
                "trigger would refuse each row again and count it again")
    return None


def read_policy(kube: Kube) -> str | None:
    parts = kube.psql(POLICY_SQL).strip().split("\t")
    try:
        rows, dims = int(parts[0]), int(parts[1])
        held = parts[2].strip() in ("t", "true")
    except (ValueError, IndexError):
        raise Refusal("could not read label_policy")
    return policy_refusal(rows, dims, held)


def check_columns(kube: Kube) -> None:
    """Refuse when one of the 17 tables lacks label_key. The backfill's own
    check also covers tables it stamps directly and this script never clears,
    so this script checks only the tables it reads and writes."""
    have = set(kube.psql(columns_sql()).split())
    missing = [t for t, _ in TABLES if t not in have]
    if missing:
        raise Refusal("label_key is missing on: " + ", ".join(missing)
                      + " (the migration 20261121000000 is not applied)")


def count_all(kube: Kube) -> list[tuple[str, int]]:
    return [(t, int(kube.psql(count_sql(t)).strip())) for t, _ in TABLES]


def step_dry_run(kube: Kube, out=None, err=None, size: int = BATCH_SIZE) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    check_columns(kube)
    total = 0
    for t, pk in TABLES:
        keys = list_refused(kube, t, pk, size)
        for key in keys:
            out.write(f"row\t{t}\t{json.dumps(key)}\n")
        n = int(kube.psql(count_sql(t)).strip())
        out.write(f"{t}\t{n}\n")
        total += n
        if len(keys) != n:
            err.write(f"{t}: listed {len(keys)} rows but counted {n}; "
                      "rows changed between the two reads\n")
    out.write(f"total\t{total}\n")
    why = read_policy(kube)
    if why:
        err.write(f"a write would be refused: {why}\n")
    return EXIT_OK


def step_write(kube: Kube, expect: int, size: int = BATCH_SIZE, out=None, err=None) -> int:
    out, err = out or sys.stdout, err or sys.stderr
    check_columns(kube)
    why = read_policy(kube)
    if why:
        raise Refusal(why)
    total = sum(n for _, n in count_all(kube))
    if total != expect:
        raise Refusal(f"--expect {expect} but {total} rows are refused as label_body_absent")
    done_tables: list[str] = []
    written = 0
    for table, pk in TABLES:
        try:
            batches, rows = plan_clear(lambda s: kube.psql(s, timeouts=True),
                                       table, pk, size,
                                       log=lambda s: err.write(s + "\n"))
        except Refusal as r:
            r.state = {"done_tables": done_tables, "failed_table": table,
                       "rows_cleared_before_failure": written,
                       "not_attempted": [t for t, _ in TABLES
                                         if t != table and t not in done_tables]}
            raise
        done_tables.append(table)
        written += rows
        out.write(f"{table}\tbatches={batches}\trows={rows}\n")
    after = count_all(kube)
    after_total = sum(n for _, n in after)
    for t, n in after:
        out.write(f"{t}\tafter={n}\n")
    out.write(f"total\trows={written}\tafter={after_total}\n")
    if written != expect or after_total != 0:
        err.write(f"REFUSED: wrote {written} rows (expected {expect}) and "
                  f"{after_total} remain refused\n")
        return EXIT_REFUSED
    return EXIT_OK


def main(argv: list[str] | None = None, run=subprocess.run) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true",
                      help="read-only: the rows, then the count, per table a write would clear")
    mode.add_argument("--write", action="store_true",
                      help="clear the rows; needs --expect")
    ap.add_argument("--expect", type=int, help="the total the dry-run printed (with --write)")
    ap.add_argument("--helm-dir", required=True)
    ap.add_argument("--context", help="must equal the context the guard asserts")
    ap.add_argument("-n", "--namespace", required=True)
    ap.add_argument("--pod", required=True, help="the store pod to exec psql in")
    ap.add_argument("--db", default="openddil")
    ap.add_argument("--user", default="openddil")
    ap.add_argument("--batch-size", type=int, default=BATCH_SIZE)
    args = ap.parse_args(argv)
    if args.batch_size < 1:
        ap.error("--batch-size must be at least 1")
    if args.write and args.expect is None:
        ap.error("--write requires --expect N")
    if args.dry_run and args.expect is not None:
        ap.error("--expect is refused with --dry-run")
    if args.expect is not None and args.expect < 0:
        ap.error("--expect must not be negative")
    try:
        ctx = run_guard(pathlib.Path(args.helm_dir), run=run)
        if args.context and args.context != ctx:
            raise Refusal(f"--context {args.context} is not the asserted context {ctx}")
        kube = Kube(ctx, args.namespace, args.pod, args.db, args.user, run=run)
        if args.dry_run:
            return step_dry_run(kube, size=args.batch_size)
        return step_write(kube, args.expect, args.batch_size)
    except Refusal as r:
        print(f"REFUSED: {r.reason}", file=sys.stderr)
        if r.state:
            print(json.dumps(r.state, indent=2, sort_keys=True), file=sys.stderr)
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main())
