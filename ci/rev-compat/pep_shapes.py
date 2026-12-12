"""Check 4: every Electric shape the deployed PEP requests, against the live schema.

The PEP reads the store only through Electric shapes. This script imports the
bundle's own pep.py (the gateway directory copied out of the runtime bundle
image, on PYTHONPATH) and builds each shape with the PEP's own functions where
it has them: `compose`, `policy_predicate`, `_sql_str`, `_reports_tier_where`,
`_REPORT_COLUMNS` and `_electric_url`. Each shape is then requested the way the
PEP requests it (offset=-1) and must answer 200.

Where the PEP hard-codes a table, columns and where-clause at a call site (its
bounded reads in the CM visibility, asset-list and declaration paths), there is
no function to call. Those are listed in BOUNDED_READS below, written from the
rev 47 bundle's pep.py. PEP_SHA256 pins the file they were read from; if the
bundle's pep.py is not that file, this script fails and says so, because the
list may then be stale.

Shapes a browser asks for through the PEP's /v1/shape passthrough carry the
client's own table, columns and where, so they cannot be derived. The stand-in
is one whole-row shape per labelled table, filtered by the PEP's own
policy_predicate. That is a coverage gap, not a full list.

Usage: pep_shapes.py <phase>
Env: OPENDDIL_ELECTRIC_URL, OPENDDIL_TOPAZ_URL (read by pep.py at import),
     REV_COMPAT_LABELLED_TABLES (comma list), CI_OUT
Only table names and error kinds are printed.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import urllib.error
import urllib.request

PHASE = sys.argv[1] if len(sys.argv) > 1 else "base"
OUT_DIR = os.environ.get("CI_OUT", "/ci-out")
PEP_SHA256 = "9952d687936f0ebf141e1a9132c1136e303e1c5ab226af1b7f5e3fc31cae8ddd"

import pep  # noqa: E402  (the bundle's gateway/pep.py)

NATIONS = ["ATL", "BDR"]
EDGE = pep._sql_str("ci-compat-edge")
ASSET = pep._sql_str("ci-compat-a1")
SERIAL = pep._sql_str("ci-compat-serial")
POLICY = pep.policy_predicate(NATIONS)


def shapes() -> list[tuple[str, str, str, list[str] | None]]:
    """(label, table, where, columns) for every shape."""
    out: list[tuple[str, str, str, list[str] | None]] = []

    # read_visible_row: the PEP's composed visibility read, columns not limited.
    for t in ("telemetry_latest_state", "asset_cm_state",
              "asset_logistics_status", "asset_declaration"):
        out.append((f"visible-row:{t}", t,
                    pep.compose(f"asset_id = {ASSET}", POLICY), None))

    # /reports: one shape per report table, at the hub and at a named tier.
    saved_tier = pep.PEP_TIER
    try:
        for tier in (pep.HUB_TIER, "ci-compat-edge"):
            pep.PEP_TIER = tier
            for t, cols in pep._REPORT_COLUMNS.items():
                out.append((f"reports[{tier}]:{t}", t, pep._reports_tier_where(), list(cols)))
    finally:
        pep.PEP_TIER = saved_tier

    # Bounded reads with literal call sites (rev 47 bundle pep.py).
    out += [
        ("edge-assets:telemetry_latest_state", "telemetry_latest_state",
         f"edge_id = {EDGE}",
         ["asset_id", "edge_id", "platform_variant", "kinematics", "last_sample_at",
          "originator_nation", "releasable_to"]),
        ("edge-assets:asset_registry", "asset_registry", f"edge_id = {EDGE}",
         ["asset_id", "assigned_at"]),
        ("edge-assets:asset_declaration", "asset_declaration", f"edge_id = {EDGE}",
         ["asset_id"]),
        ("edge-assets:asset_fielding", "asset_fielding",
         pep.compose(f"fielded_to = {EDGE}", POLICY),
         ["serial", "platform_variant", "unit", "originator_nation",
          "releasable_to", "due_by"]),
        ("edge-assets:asset_correlation", "asset_correlation", f"edge_id = {EDGE}",
         ["serial"]),
        ("hub-assets:telemetry_latest_state", "telemetry_latest_state", "true",
         ["asset_id", "edge_id", "originator_nation", "releasable_to"]),
        ("hub-assets:asset_declaration", "asset_declaration", "true",
         ["asset_id", "edge_id"]),
        ("hub-assets:asset_fielding", "asset_fielding", pep.compose(None, POLICY),
         ["serial", "fielded_to", "due_by"]),
        ("hub-assets:asset_correlation", "asset_correlation", "true", ["serial"]),
        ("declare:telemetry_latest_state", "telemetry_latest_state",
         f"edge_id = {EDGE} AND asset_id = {ASSET}",
         ["asset_id", "edge_id", "platform_variant", "region_id",
          "originator_nation", "releasable_to"]),
        ("declare:asset_declaration", "asset_declaration", f"asset_id = {ASSET}",
         ["asset_id"]),
        ("declare:asset_fielding", "asset_fielding",
         pep.compose(f"serial = {SERIAL} AND fielded_to = {EDGE}", POLICY),
         ["serial", "platform_variant", "unit", "originator_nation", "releasable_to"]),
        ("declare:asset_correlation", "asset_correlation", f"serial = {SERIAL}",
         ["serial"]),
    ]

    # Stand-in for client-requested shapes: one whole-row shape per labelled table.
    labelled = [t for t in os.environ.get("REV_COMPAT_LABELLED_TABLES", "").split(",") if t]
    for t in labelled:
        out.append((f"passthrough-standin:{t}", t, pep.compose(None, POLICY), None))
    return out


def error_kind(code: int, body: bytes) -> str:
    text = body[:2000].decode("utf-8", "replace").lower()
    if "column" in text:
        return "column"
    if "table" in text or "relation" in text:
        return "table"
    if code == 409:
        return "must-refetch"
    return "http-" + str(code)


def request(table: str, where: str, columns: list[str] | None) -> tuple[int, str]:
    params = {"table": table, "where": where, "offset": "-1"}
    if columns:
        params["columns"] = ",".join(columns)
    if pep.ELECTRIC_COMPACTION:
        params["experimental_compaction"] = "true"
    url = pep._electric_url("/v1/shape", params)
    last = (0, "unreachable")
    for _ in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                resp.read()
                return resp.status, ""
        except urllib.error.HTTPError as exc:
            code, kind = exc.code, error_kind(exc.code, exc.read())
            if code in (409, 502, 503):
                last = (code, kind)
                continue
            return code, kind
        except OSError:
            last = (0, "unreachable")
    return last


def main() -> int:
    results: list[dict[str, str]] = []
    failed = 0

    pep_path = getattr(pep, "__file__", "")
    with open(pep_path, "rb") as fh:
        got = hashlib.sha256(fh.read()).hexdigest()
    if got != PEP_SHA256:
        print("FAIL pep-source-pin: the bundle's pep.py is not the file the "
              "bounded-read list was written from; re-read its call sites")
        results.append({"shape": "pep-source-pin", "result": "FAIL", "kind": "stale-list"})
        failed += 1

    for label, table, where, columns in shapes():
        code, kind = request(table, where, columns)
        if code == 200:
            print(f"OK {label}")
            results.append({"shape": label, "table": table, "result": "OK"})
        else:
            print(f"FAIL {label} table={table} status={code} kind={kind}")
            results.append({"shape": label, "table": table, "result": "FAIL",
                            "status": str(code), "kind": kind})
            failed += 1

    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, f"pep-shapes-{PHASE}.json"), "w") as fh:
        json.dump({"phase": PHASE, "results": results, "failed": failed}, fh, indent=1)
    print(f"pep shapes {PHASE}: {len(results) - failed} ok, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
