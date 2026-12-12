"""Check 2: drive the deployed projector's own store code against the live schema.

Runs INSIDE the projector image (PYTHONPATH=/app/src), so `persistence.postgres`
is the image's code, not a copy. Written against projector commit e340f43.

Every call is one small synthetic call. Output per call is `OK <name>` or
`FAIL <name> <exception class> <first line of message>`; record contents are
never printed. Results go to ci-out/projector-<phase>.json.

Row columns: for the tables the handlers write through `Write`, the column set
is the handler's own (listed in HANDLER_COLUMNS, copied from e340f43's
handlers). A column named here that the live table lacks is a FAIL. For tables
whose handler builds its row from a data-driven loop, the row carries the
table's NOT NULL columns without a default.

Usage: projector_drive.py <phase>     (POSTGRES_DSN in the environment)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import sys
from typing import Any

import asyncpg

from persistence.postgres import PostgresPool, Revive, Write, ELEMENT_STATE_COLUMNS

PHASE = sys.argv[1] if len(sys.argv) > 1 else "base"
OUT_DIR = os.environ.get("CI_OUT", "/ci-out")
CALL_TIMEOUT_S = 20.0
NOW = dt.datetime.now(dt.timezone.utc)
A1 = "ci-compat-a1"
LABELS = {"originator_nation": "ATL", "releasable_to": ["ATL", "BDR"]}
EDGE = {"edge_id": "ci-compat-edge", "region_id": "ci-compat-region"}

# The projector's retry loops never give up on a connection error, so every
# call below runs under asyncio.wait_for.
RESULTS: list[dict[str, str]] = []
SKIPPED: list[str] = []
WRITTEN: list[tuple[str, str, str]] = []  # (table, key column, key value)


def _line(msg: str) -> str:
    return " ".join(msg.split("\n")[0].split())[:160]


async def step(name: str, coro: Any) -> Any:
    try:
        value = await asyncio.wait_for(coro, CALL_TIMEOUT_S)
    except BaseException as exc:  # noqa: BLE001 - report every failure kind
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        kind = type(exc).__name__
        RESULTS.append({"name": name, "result": "FAIL", "error": kind})
        print(f"FAIL {name} {kind} {_line(str(exc))}", flush=True)
        return None
    RESULTS.append({"name": name, "result": "OK"})
    print(f"OK {name}", flush=True)
    return value if value is not None else True


# -- synthetic values ---------------------------------------------------------

LIST_JSONB = {
    "capabilities", "installed", "mod_status", "discrepancies",
    "manual_discrepancies", "constraining_factors", "factors", "components",
    "fluid_trends", "consumable_trends", "component_wear_trends", "sources",
    "mod_compliance",
}
FIXED = {
    "originator_nation": "ATL",
    "releasable_to": ["ATL", "BDR"],
    "edge_id": "ci-compat-edge",
    "region_id": "ci-compat-region",
    "source": "declare",
    "operational_status": "operational",
    "reporting_status": "reporting",
    "posture_status": "unspecified",
    "key_kind": "asset",
    "releasability_class": "ATL,BDR",
    "overall_severity": "LOGISTICS_SEVERITY_UNSPECIFIED",
    "lifecycle": "LIFECYCLE_UNSPECIFIED",
    "overall_status": "CONFIG_STATUS_UNSPECIFIED",
    "last_alerted_status": None,
    "last_observed_at": None,
    "previous_severity": None,
    "severity": "info",
    "element_rollup": None,
}
NULLABLE_NONE = {"last_alerted_status", "last_observed_at", "previous_severity",
                 "element_rollup"}


def value_for(table: str, col: str, udt: str, tag: str) -> Any:
    if col in FIXED:
        return FIXED[col]
    if udt in ("text", "varchar", "bpchar"):
        return f"ci-compat-{tag}-{col}"[:60]
    if udt in ("int2", "int4", "int8"):
        return 1
    if udt in ("float4", "float8"):
        return 1.0
    if udt == "numeric":
        return 1
    if udt == "bool":
        return False
    if udt == "timestamptz":
        return NOW
    if udt == "timestamp":
        return NOW.replace(tzinfo=None)
    if udt == "date":
        return NOW.date()
    if udt == "jsonb":
        return [] if col in LIST_JSONB else {}
    if udt == "_text":
        return ["ATL"]
    if udt == "_float8":
        return [1.0]
    raise ValueError(f"no synthetic value for column type {udt}")


async def table_columns(conn: asyncpg.Connection, table: str) -> dict[str, dict[str, Any]]:
    recs = await conn.fetch(
        "SELECT column_name, udt_name, is_nullable, column_default, is_generated "
        "FROM information_schema.columns WHERE table_schema = 'public' "
        "AND table_name = $1", table)
    return {r["column_name"]: dict(r) for r in recs}


async def build_row(conn: asyncpg.Connection, table: str, cols: list[str] | None,
                    tag: str, **fixed: Any) -> dict[str, Any]:
    live = await table_columns(conn, table)
    if not live:
        raise LookupError("table missing")
    if cols is None:
        cols = [c for c, i in live.items()
                if i["is_nullable"] == "NO" and i["column_default"] is None
                and i["is_generated"] == "NEVER"]
        cols += [c for c in ("originator_nation", "releasable_to")
                 if c in live and c not in cols]
    row: dict[str, Any] = {}
    for c in cols:
        if c not in live:
            raise LookupError(f"column {c} missing")
        row[c] = fixed[c] if c in fixed else value_for(table, c, live[c]["udt_name"], tag)
    return row


HANDLER_COLUMNS: dict[str, list[str]] = {
    "telemetry_latest_state": [
        "asset_id", "edge_id", "region_id", "originator_nation", "releasable_to",
        "platform_variant", "callsign", "subsystem", "force_id", "kinematics",
        "sustainment", "provenance", "last_sample_at", "schema_revision",
        "power_state", "functional_mode", "health_state", "actively_receiving",
        "actively_transmitting", "posture_status", "posture_since",
        "reporting_status", "reporting_status_at", "updated_at",
        "operational_status", "operational_status_at"],
    "inventory_items": [
        "id", "name", "asset_id", "layer_name", "available_count",
        "allocated_count", "updated_at", "originator_nation", "releasable_to"],
    "asset_capability_state": [
        "asset_id", "capabilities", "schema_version", "mode", "observed_at",
        "updated_at", "edge_id", "region_id", "originator_nation", "releasable_to"],
    "asset_cm_state": [
        "asset_id", "edge_id", "region_id", "originator_nation", "releasable_to",
        "baseline_id", "lifecycle", "overall_status", "last_alerted_status",
        "as_of", "last_observed_at", "installed", "mod_status", "discrepancies",
        "manual_discrepancies", "updated_at"],
    "asset_logistics_status": [
        "asset_id", "edge_id", "region_id", "originator_nation", "releasable_to",
        "platform_variant", "overall_severity", "previous_severity",
        "constraining_factors", "projected_mission_capable_remaining_seconds",
        "projected_time_to_next_constraint_seconds", "cm_baseline_id",
        "status_revision", "computed_at", "latest_telemetry_sample_time",
        "is_transition", "is_initial", "updated_at"],
    "asset_telemetry_windows": [
        "asset_id", "edge_id", "region_id", "originator_nation", "releasable_to",
        "platform_variant", "fluid_trends", "consumable_trends",
        "component_wear_trends", "window_duration_seconds", "sample_count",
        "element_rollup", "computed_at", "updated_at"],
    "region_fleet_summary": [
        "region_id", "nominal", "degraded", "critical", "non_operational",
        "destroyed", "deactivated", "removed", "asset_count", "observed_at",
        "updated_at", "releasability_class", "originator_nation", "releasable_to"],
    "region_top_factors": [
        "region_id", "factors", "observed_at", "updated_at",
        "releasability_class", "originator_nation", "releasable_to"],
    "region_wear_trends": [
        "region_id", "components", "observed_at", "updated_at",
        "releasability_class", "originator_nation", "releasable_to"],
    "tactical_events": [
        "id", "edge_id", "region_id", "originator_nation", "releasable_to",
        "source", "type", "subject", "severity", "time", "data"],
    "effector_launch": [
        "event_urn", "launcher_asset_id", "munition_asset_id", "munition_type",
        "quantity", "target_asset_id", "launched_at", "edge_id", "region_id",
        "originator_nation", "releasable_to"],
    "effector_resupply": [
        "event_urn", "launcher_asset_id", "supplier_asset_id", "munition_type",
        "quantity", "received_at", "edge_id", "region_id", "originator_nation",
        "releasable_to"],
    "asset_element_telemetry": [
        "asset_id", "platform_variant", "profile_name", "operational",
        "observed_at", "updated_at", "edge_id", "region_id",
        "originator_nation", "releasable_to"],
}
AGGREGATE_NO_NATION = {"region_fleet_summary", "region_top_factors", "region_wear_trends"}

# table -> (mode, key columns, jsonb columns). Tables whose column set is the
# handler's loop (cols None above) are listed with None in HANDLER_COLUMNS.get.
WRITES: list[tuple[str, str, list[str], set[str], dict[str, Any]]] = [
    ("telemetry_latest_state", "upsert", ["asset_id"],
     {"kinematics", "sustainment", "provenance"}, {"asset_id": A1}),
    ("inventory_items", "upsert", ["id"], set(), {"asset_id": A1}),
    ("asset_capability_state", "upsert", ["asset_id"], {"capabilities"}, {"asset_id": A1}),
    ("asset_cm_state", "upsert", ["asset_id"],
     {"installed", "mod_status", "discrepancies", "manual_discrepancies"},
     {"asset_id": A1}),
    ("asset_logistics_status", "upsert", ["asset_id"], {"constraining_factors"},
     {"asset_id": A1}),
    ("asset_telemetry_windows", "upsert", ["asset_id"],
     {"fluid_trends", "consumable_trends", "component_wear_trends", "element_rollup"},
     {"asset_id": A1}),
    ("region_fleet_summary", "upsert", ["region_id", "releasability_class"], set(), {}),
    ("region_top_factors", "upsert", ["region_id", "releasability_class"], {"factors"}, {}),
    ("region_wear_trends", "upsert", ["region_id", "releasability_class"], {"components"}, {}),
    ("tactical_events", "append", ["id"], {"data"},
     {"id": "ci-compat-ev-1", "subject": A1}),
    ("asset_correlation", "upsert", ["serial"], set(), {}),
    ("asset_declaration", "upsert", ["asset_id"], set(), {}),
    ("asset_fielding", "upsert", ["serial"], set(), {}),
    ("parts_availability", "upsert", ["site", "part_ref"], set(), {}),
    ("effector_launch", "append", ["event_urn"], set(),
     {"event_urn": "ci-compat-fire-1", "launcher_asset_id": A1,
      "munition_asset_id": "ci-compat-m1"}),
    ("effector_resupply", "append", ["event_urn", "munition_type"], set(),
     {"event_urn": "ci-compat-resupply-1", "launcher_asset_id": A1}),
]
# Handler loops, not column lists, build these rows (columns come from the table).
LABEL_CHECK_KEYS = {
    "telemetry_latest_state": "asset_id", "inventory_items": "id",
    "asset_capability_state": "asset_id", "asset_cm_state": "asset_id",
    "asset_logistics_status": "asset_id", "asset_telemetry_windows": "asset_id",
    "tactical_events": "id", "effector_launch": "event_urn",
    "effector_resupply": "event_urn", "asset_correlation": "serial",
    "asset_declaration": "asset_id", "asset_fielding": "serial",
    "asset_element_telemetry": "asset_id", "munition_track": "munition_asset_id",
}


async def run() -> None:
    dsn = os.environ["POSTGRES_DSN"]
    conn = await asyncpg.connect(dsn)
    await conn.execute(
        "INSERT INTO label_policy (singleton, policy_id, declared_by, declared_at) "
        "VALUES (true, 'ci-compat', 'ci', now()) ON CONFLICT DO NOTHING")
    pool = PostgresPool(dsn, retry_base_seconds=0.1, retry_max_seconds=0.5)
    if await step("connect", pool.connect()) is None:
        return

    for name in ("insert_failure_episode", "upsert_failure_episode_withheld",
                 "fetch_label_policy_id", "apply_effector_detonation",
                 "sweep_effector_timeouts", "upsert_munition_track",
                 "join_munition_track_launcher", "terminate_munition_track",
                 "heal_munition_track_launchers", "sweep_munition_track_silence",
                 "replace_effector_declared_load", "write_element_state",
                 "fetch_element_state", "fetch_asset_labels",
                 "sweep_reporting_staleness", "prune_owned", "prune_older_than",
                 "row_exists", "execute"):
        if not hasattr(pool, name):
            SKIPPED.append(name)
            print(f"SKIP {name} (not present in this projector)", flush=True)

    async def prep_write(table: str, mode: str, keys: list[str], jsonb: set[str],
                         fixed: dict[str, Any]) -> Write:
        cols = HANDLER_COLUMNS.get(table)
        row = await build_row(conn, table, cols, table.replace("_", "-"), **fixed)
        if table in AGGREGATE_NO_NATION:
            row["originator_nation"] = None
        if table == "asset_declaration":
            row.pop("dims", None)
        return Write(table=table, mode=mode, key_columns=keys, row=row,
                     jsonb_columns={c for c in jsonb if c in row})

    # execute(Write): one per table the projector's Write builder targets.
    for table, mode, keys, jsonb, fixed in WRITES:
        async def go(table=table, mode=mode, keys=keys, jsonb=jsonb, fixed=fixed):
            w = await prep_write(table, mode, keys, jsonb, fixed)
            await pool.execute(w)
            if w.row.get("originator_nation") and table in LABEL_CHECK_KEYS:
                WRITTEN.append((table, LABEL_CHECK_KEYS[table], w.row[LABEL_CHECK_KEYS[table]]))
            return True
        await step(f"execute:{table}", go())

    # Other Write modes and options the handlers use.
    async def upsert_revive():
        w = await prep_write("telemetry_latest_state", "upsert", ["asset_id"],
                             {"kinematics", "sustainment", "provenance"}, {"asset_id": A1})
        for c in ("operational_status", "operational_status_at"):
            w.row.pop(c)
        w.revive = Revive(column="operational_status", from_values=("deactivated",),
                          to_value="operational", at_column="operational_status_at",
                          at_from="updated_at")
        await pool.execute(w)
        return True
    await step("execute:telemetry_latest_state:revive", upsert_revive())

    async def update_mode():
        w = Write(table="telemetry_latest_state", mode="update", key_columns=["asset_id"],
                  row={"asset_id": A1, "operational_status": "operational",
                       "operational_status_at": NOW, "updated_at": NOW})
        return (await pool.execute(w)) == 1
    await step("execute:telemetry_latest_state:update", update_mode())

    async def labelled_append():
        w = Write(table="tactical_events", mode="append", key_columns=["id"],
                  row={"id": f"ci-compat-ev-2-{PHASE}", "edge_id": EDGE["edge_id"],
                       "region_id": EDGE["region_id"], "source": "ci-compat",
                       "type": "ci-compat", "subject": A1, "severity": "info",
                       "time": NOW, "data": {}},
                  jsonb_columns={"data"}, labels_from_record=A1)
        out = await pool.execute(w)
        if out != "inserted":
            raise AssertionError(f"labelled append outcome {out}")
        WRITTEN.append(("tactical_events", "id", f"ci-compat-ev-2-{PHASE}"))
        return True
    await step("execute:tactical_events:labels_from_record", labelled_append())

    # Reads and sweeps.
    async def policy():
        if await pool.fetch_label_policy_id() != "ci-compat":
            raise AssertionError("policy id not read back")
        return True
    await step("fetch_label_policy_id", policy())

    async def exists():
        if not await pool.row_exists("telemetry_latest_state", "asset_id", A1):
            raise AssertionError("seeded row not found")
        return True
    await step("row_exists", exists())

    # Munition track and effector paths.
    async def track(mid: str):
        return await pool.upsert_munition_track(
            munition_asset_id=mid, munition_type="ci-compat-mt",
            ecef=(1.0, 2.0, 3.0), sample_time=NOW, edge_id=EDGE["edge_id"],
            region_id=EDGE["region_id"], now=NOW)
    await step("upsert_munition_track:insert", track("ci-compat-m1"))
    await step("upsert_munition_track:update", track("ci-compat-m1"))
    await step("upsert_munition_track:unjoined", track("ci-compat-m2"))
    WRITTEN.append(("munition_track", "munition_asset_id", "ci-compat-m1"))

    async def join():
        n = await pool.join_munition_track_launcher(
            munition_asset_id="ci-compat-m2", launcher_asset_id=A1,
            event_urn="ci-compat-fire-1", edge_id=EDGE["edge_id"],
            region_id=EDGE["region_id"], originator_nation="ATL",
            releasable_to=["ATL", "BDR"], now=NOW)
        return n is not None
    await step("join_munition_track_launcher", join())
    WRITTEN.append(("munition_track", "munition_asset_id", "ci-compat-m2"))

    await step("heal_munition_track_launchers", pool.heal_munition_track_launchers(now=NOW))
    await step("sweep_munition_track_silence",
               pool.sweep_munition_track_silence(silence_s=86400.0 * 365, now=NOW))
    await step("sweep_effector_timeouts",
               pool.sweep_effector_timeouts(timeout_s=86400.0 * 365, now=NOW))
    await step("apply_effector_detonation", pool.apply_effector_detonation(
        event_urn="ci-compat-fire-1", terminal_state="detonated",
        detonation_result=1, terminated_at=NOW, now=NOW))
    await step("terminate_munition_track", pool.terminate_munition_track(
        munition_asset_id="ci-compat-m1", event_urn="ci-compat-fire-1",
        terminal_state="detonated", detonation_result=1, terminated_at=NOW, now=NOW))
    await step("replace_effector_declared_load", pool.replace_effector_declared_load(
        [("ci-compat-a1", "asset", "ci-compat-mt", 3)]))

    # Element state.
    async def element(restamp: bool):
        aw = await prep_write("asset_element_telemetry", "upsert", ["asset_id"],
                              {"operational"}, {"asset_id": A1})
        element_row = {c: None for c in ELEMENT_STATE_COLUMNS}
        element_row.update({
            "asset_id": A1, "element_path": "ci-compat/e1", "depth": 1,
            "layer_name": "ci-compat", "value_changes": 1, "subtree_changes": 1,
            "subtree_changes_window": 1, "observed_at": NOW, "updated_at": NOW,
            "provenance": {}, **LABELS})
        await pool.write_element_state(
            aw, [element_row], restamp_labels=dict(LABELS) if restamp else None)
        return True
    await step("write_element_state", element(False))
    await step("write_element_state:restamp", element(True))
    WRITTEN.append(("asset_element_telemetry", "asset_id", A1))

    async def fetch_state():
        rows = await pool.fetch_element_state(A1)
        if not rows:
            raise AssertionError("element rows not read back")
        return True
    await step("fetch_element_state", fetch_state())

    async def fetch_labels():
        got = await pool.fetch_asset_labels(A1)
        if not got:
            raise AssertionError("asset labels not read back")
        return True
    await step("fetch_asset_labels", fetch_labels())

    await step("sweep_reporting_staleness", pool.sweep_reporting_staleness(
        "telemetry_latest_state", sample_column="last_sample_at",
        reporting_column="reporting_status", reporting_at_column="reporting_status_at",
        not_reporting_value="not_reporting", stale_after_s=86400.0 * 365, now=NOW))

    # Prunes: windows far longer than the rows' age, so nothing here is deleted.
    await step("prune_older_than:age_only", pool.prune_older_than(
        "tactical_events", "time", 24.0 * 365 * 10))
    await step("prune_older_than:asset_keyed", pool.prune_older_than(
        "asset_logistics_status", "updated_at", 24.0 * 365 * 10, asset_id_keyed=True))
    await step("prune_older_than:lifecycle_table", pool.prune_older_than(
        "telemetry_latest_state", "updated_at", 24.0 * 365 * 10, asset_id_keyed=True))
    await step("prune_owned", pool.prune_owned("asset_element_state"))

    # Failure episodes. label_key/label are NULL together, as the table requires.
    async def episode_row() -> dict[str, Any]:
        return {
            "episode_id": "ci-compat-ep-1", "detected_at": NOW, "asset_id": A1,
            "component": "ci-compat", "fault_code": "ci-compat", "cleared_at": NOW,
            "cleared_by": "", "resolution": "", "sources": [], "baseline_id": "",
            "mod_compliance": [], "originator_nation": "ATL",
            "releasable_to": ["ATL", "BDR"], "label_key": None, "label": None,
            "edge_id": EDGE["edge_id"], "region_id": EDGE["region_id"],
            "body_sha256": "0" * 64, "updated_at": NOW}

    async def episode():
        first = await pool.insert_failure_episode(await episode_row())
        second = await pool.insert_failure_episode(await episode_row())
        if (str(first), str(second)) != ("inserted", "duplicate"):
            raise AssertionError(f"outcomes {first}/{second}")
        return True
    await step("insert_failure_episode", episode())

    await step("upsert_failure_episode_withheld", pool.upsert_failure_episode_withheld({
        "body_sha256": "1" * 64, "stage": "ci-compat", "reason": "ci-compat",
        "asset_id": A1, "episode_id": "ci-compat-ep-2", "detected_at": NOW,
        "body": {}, "edge_id": EDGE["edge_id"], "region_id": EDGE["region_id"]}))

    # Label keys: every labelled row written above must be keyed from its columns.
    async def label_keys():
        bad: list[str] = []
        counts = {"checked": 0}
        for table, key_col, key in WRITTEN:
            live = await table_columns(conn, table)
            if "label_key" not in live:
                continue
            rec = await conn.fetchrow(
                f'SELECT label_key FROM "{table}" WHERE "{key_col}" = $1 LIMIT 1', key)
            if rec is None:
                continue
            counts["checked"] += 1
            lk = rec["label_key"]
            if lk is None or str(lk).startswith("refused:"):
                bad.append(table)
        print(f"label_key rows checked={counts['checked']} bad={len(bad)}", flush=True)
        if bad:
            raise AssertionError("label_key NULL or refused in: " + ",".join(sorted(set(bad))))
        if counts["checked"] == 0:
            raise AssertionError("no labelled row was read back")
        return True
    await step("label_key_from_columns", label_keys())

    await pool.close()
    await conn.close()


def main() -> int:
    try:
        asyncio.run(run())
    except BaseException as exc:  # noqa: BLE001
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        RESULTS.append({"name": "setup", "result": "FAIL", "error": type(exc).__name__})
        print(f"FAIL setup {type(exc).__name__} {_line(str(exc))}", flush=True)
    failed = [r for r in RESULTS if r["result"] == "FAIL"]
    os.makedirs(OUT_DIR, exist_ok=True)
    with open(os.path.join(OUT_DIR, f"projector-{PHASE}.json"), "w") as fh:
        json.dump({"phase": PHASE, "results": RESULTS, "skipped": SKIPPED,
                   "failed": len(failed)}, fh, indent=1)
    print(f"projector {PHASE}: {len(RESULTS) - len(failed)} ok, {len(failed)} failed, "
          f"{len(SKIPPED)} skipped", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
