#!/usr/bin/env python3
"""Check 5: messages through the released mapper and projector into Postgres.

Usage: edge_check.py <phase>     (base | next)

The three containers (ci-redpanda, ci-connect, ci-projector) are started once
by edge_up.sh and keep running across the migration. This script, per phase:

  1. seeds the launcher the projector's Fire admission read looks for, and the
     singleton label_policy row;
  2. produces one JSON message per branch of openddil-base-connect.yaml's
     switch to ingress-dis-raw (templates in edge_input/, ids carry the phase);
  3. polls Postgres for up to 90 s, then prints one PASS or FAIL line per check.

Output is counts only: no row contents, no message bodies, no connection
strings. Exit 1 on any failure. Standard library only; Postgres and the broker
are reached through `docker exec`.

Env: COMPAT (this directory; default: the script's directory).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

PHASE = sys.argv[1] if len(sys.argv) > 1 else ""
if PHASE not in ("base", "next"):
    sys.exit("usage: edge_check.py base|next")

HERE = Path(os.environ.get("COMPAT") or Path(__file__).resolve().parent)
INPUT_DIR = HERE / "edge_input"
BROKER = "127.0.0.1:9092"
CONNECT_METRICS = "http://127.0.0.1:4196/metrics"
POLL_S = 90
LAUNCHER = f"ci-edge-{PHASE}-launcher"
ASSET = f"ci-edge-{PHASE}-asset"
MUNITION = f"ci-edge-{PHASE}-munition"
FIRE = f"ci-edge-{PHASE}-fire"
RESUPPLY = f"ci-edge-{PHASE}-resupply"
TAG = f"ci-edge-{PHASE}-"

# Values for the columns of the seeded launcher row (same idea as
# projector_drive.py's FIXED): enough to satisfy NOT NULL and the label columns.
SEED_FIXED = {
    "originator_nation": "'ATL'",
    "releasable_to": "ARRAY['ATL']::text[]",
    "edge_id": "'ci-edge'",
    "region_id": "'ci-region'",
    "operational_status": "'operational'",
    "reporting_status": "'reporting'",
    "posture_status": "'unspecified'",
}


def run(cmd: list[str], stdin: str | None = None, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, input=stdin, capture_output=True, text=True,
                          timeout=timeout, encoding="utf-8", errors="replace")


def psql(sql: str) -> str:
    """Run SQL in ci-pg and return stdout. Raises with the first stderr line only."""
    r = run(["docker", "exec", "-i", "ci-pg", "psql", "-U", "postgres", "-h", "127.0.0.1",
             "-v", "ON_ERROR_STOP=1", "-Atq", "-f", "-"], stdin=sql)
    if r.returncode != 0:
        first = (r.stderr.strip().splitlines() or ["psql failed"])[0]
        raise RuntimeError(re.sub(r"postgres(ql)?://\S+", "<dsn>", first)[:200])
    return r.stdout.strip()


def lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def seed() -> None:
    """The label policy and one admitted launcher (telemetry_latest_state row)."""
    psql("INSERT INTO label_policy (singleton, policy_id, declared_by, declared_at) "
         "VALUES (true, 'ci-compat', 'ci', now()) ON CONFLICT DO NOTHING")
    rows = psql(
        "SELECT column_name || '|' || udt_name FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'telemetry_latest_state' "
        "AND is_nullable = 'NO' AND column_default IS NULL AND is_generated = 'NEVER' "
        "ORDER BY ordinal_position")
    cols, vals = [], []
    for item in rows.splitlines():
        col, udt = item.split("|")
        if col == "asset_id":
            v = lit(LAUNCHER)
        elif col in SEED_FIXED:
            v = SEED_FIXED[col]
        elif udt in ("text", "varchar", "bpchar"):
            v = lit("ci-edge")
        elif udt in ("int2", "int4", "int8", "numeric", "float4", "float8"):
            v = "1"
        elif udt == "bool":
            v = "false"
        elif udt in ("timestamptz", "timestamp"):
            v = "now()"
        elif udt == "jsonb":
            v = "'{}'::jsonb"
        elif udt == "_text":
            v = "ARRAY['ATL']::text[]"
        else:
            raise RuntimeError(f"no seed value for a telemetry_latest_state column of type {udt}")
        cols.append('"' + col + '"')
        vals.append(v)
    psql(f'INSERT INTO telemetry_latest_state ({",".join(cols)}) VALUES ({",".join(vals)}) '
         'ON CONFLICT DO NOTHING')


def render(name: str, now: str) -> tuple[str, str]:
    """(key, one-line json) for a template, with the phase and time filled in."""
    text = (INPUT_DIR / name).read_text(encoding="utf-8")
    text = text.replace("@PHASE@", PHASE).replace("@NOW@", now)
    doc = json.loads(text)
    key = doc.get("entity_id_urn") or doc.get("launcher_urn") or ""
    return key, json.dumps(doc, separators=(",", ":"))


def produce(topic: str, key: str, line: str) -> None:
    r = run(["docker", "exec", "-i", "ci-redpanda", "rpk", "topic", "produce", topic,
             "-k", key, "--brokers", BROKER], stdin=line + "\n")
    if r.returncode != 0:
        raise RuntimeError(f"produce to {topic} failed")


def consume(topic: str, secs: int = 8) -> list[str]:
    """Every record on a topic as 'key<TAB>value' lines (bounded by a timeout)."""
    r = run(["docker", "exec", "ci-redpanda", "timeout", str(secs), "rpk", "topic", "consume",
             topic, "--brokers", BROKER, "-o", "start", "-f", "%k\t%v\n"], timeout=secs + 40)
    if r.returncode not in (0, 124):
        raise RuntimeError(f"consume of {topic} failed (rc={r.returncode})")
    return [ln for ln in r.stdout.splitlines() if ln.strip()]


def event_report_dropped() -> float | None:
    try:
        with urllib.request.urlopen(CONNECT_METRICS, timeout=10) as resp:
            body = resp.read().decode("utf-8", "replace")
    except OSError:
        return None
    total = 0.0
    found = False
    for ln in body.splitlines():
        m = re.match(r'dis_event_report_dropped(?:_total)?\{[^}]*reason="unconfigured"[^}]*\}\s+(\S+)', ln)
        if m:
            found = True
            total += float(m.group(1))
    return total if found else 0.0


def row_counts(table: str, column: str, value: str) -> tuple[int, int]:
    out = psql(
        f'SELECT count(*), count(*) FILTER (WHERE label_key IS NOT NULL AND label_key NOT LIKE \'refused:%\') '
        f'FROM "{table}" WHERE "{column}" = {lit(value)}')
    a, b = out.split("|")
    return int(a), int(b)


def refusal_total() -> int | None:
    if psql("SELECT to_regclass('public.label_refusal') IS NOT NULL") != "t":
        return None
    return int(psql("SELECT coalesce(sum(n), 0) FROM label_refusal"))


def log_error_count(container: str, since: str, pattern: str) -> int:
    r = run(["docker", "logs", "--since", since, container], timeout=60)
    text = r.stdout + r.stderr
    return sum(1 for ln in text.splitlines() if re.search(pattern, ln))


RESULTS: list[tuple[str, bool, str]] = []


def verdict(name: str, ok: bool, detail: str) -> None:
    RESULTS.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)


def main() -> int:
    since = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    try:
        seed()
        refusals_before = refusal_total()
        dropped_before = event_report_dropped()
        # Fire first, so a track that follows can be joined to its launcher.
        for name, topic in (("fire.json", "ingress-dis-raw"),
                            ("resupply_received.json", "ingress-dis-raw"),
                            ("munition_track.json", "ingress-dis-raw"),
                            ("entity_state.json", "ingress-dis-raw"),
                            ("event_report.json", "ingress-dis-raw")):
            key, line = render(name, now)
            produce(topic, key, line)
        print("produced 5 messages to ingress-dis-raw", flush=True)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        verdict("setup", False, f"{type(exc).__name__}: {exc}")
        return 1

    tables = [("effector_launch", "event_urn", FIRE),
              ("effector_resupply", "event_urn", RESUPPLY),
              ("munition_track", "munition_asset_id", MUNITION)]
    counts: dict[str, tuple[int, int]] = {t: (0, 0) for t, _, _ in tables}
    default_seen = 0
    dropped_after = dropped_before
    errors: list[str] = []
    deadline = time.monotonic() + POLL_S
    while True:
        try:
            for t, c, v in tables:
                counts[t] = row_counts(t, c, v)
            default_seen = sum(1 for ln in consume("raw-sensor-stream") if ln.split("\t", 1)[0] == ASSET)
            dropped_after = event_report_dropped()
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
        done = (all(counts[t][1] >= 1 for t, _, _ in tables) and default_seen >= 1
                and dropped_before is not None and dropped_after is not None
                and dropped_after > dropped_before)
        if done or time.monotonic() > deadline:
            break
        time.sleep(3)

    for t, _, _ in tables:
        arrived, labelled = counts[t]
        verdict(f"row {t}", arrived >= 1 and labelled >= 1,
                f"arrived={arrived} labelled={labelled}")

    try:
        refusals_after = refusal_total()
        if refusals_after is None:
            verdict("label_refusal", True, "table absent in this schema")
        else:
            new = refusals_after - (refusals_before or 0)
            verdict("label_refusal", new == 0, f"new_refusals={new}")
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        verdict("label_refusal", False, f"{type(exc).__name__}: {exc}")

    try:
        dlq = [ln for ln in consume("ingress-dlq") if TAG in ln]
        verdict("dead-letter topic", len(dlq) == 0, f"records_for_this_phase={len(dlq)}")
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        verdict("dead-letter topic", False, f"{type(exc).__name__}: {exc}")

    verdict("default branch to raw-sensor-stream", default_seen >= 1, f"records={default_seen}")

    if dropped_before is None or dropped_after is None:
        verdict("event_report branch", False, "Connect metrics endpoint unreachable")
    else:
        verdict("event_report branch", dropped_after > dropped_before,
                f"unconfigured_drops_added={int(dropped_after - dropped_before)}")

    try:
        n = log_error_count("ci-connect", since, r"level=(error|fatal)|Ingress Failure|intake_failed")
        verdict("connect log", n == 0, f"error_lines={n}")
        n = log_error_count("ci-projector", since, r"\s(ERROR|CRITICAL)\s")
        verdict("projector log", n == 0, f"error_lines={n}")
    except (OSError, subprocess.SubprocessError) as exc:
        verdict("container logs", False, f"{type(exc).__name__}")

    if errors:
        print(f"poll errors: {len(errors)}; last: {errors[-1]}", flush=True)
    failed = [n for n, ok, _ in RESULTS if not ok]
    print(f"edge-mappers ({PHASE}): {len(RESULTS) - len(failed)} passed, {len(failed)} failed", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
