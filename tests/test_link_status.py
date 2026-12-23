"""link_status must be declared, migrated, and published to Electric."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HCL = (ROOT / "schema" / "schema.hcl").read_text(encoding="utf-8")
ELECTRIFY = (ROOT / "electric" / "electrify.sql").read_text(encoding="utf-8")
MIGRATIONS = ROOT / "schema" / "migrations"


def test_link_status_in_schema_hcl():
    assert 'table "link_status"' in HCL


def test_link_status_has_migration():
    sql = "\n".join(p.read_text(encoding="utf-8") for p in MIGRATIONS.glob("*.sql"))
    assert 'CREATE TABLE "public"."link_status"' in sql


def test_link_status_in_electric_publication():
    assert "public.link_status" in ELECTRIFY
    assert "tablename = 'link_status'" in ELECTRIFY
    assert "ADD TABLE public.link_status" in ELECTRIFY


_NEW_COLUMNS = {
    "parent_id": ("text", "NULL"),
    "bearer": ("text", "NOT NULL DEFAULT 'default'"),
    "vantage": ("text", "NOT NULL DEFAULT 'parent'"),
    "state": ("text", "NULL"),
    "reason": ("text", "NULL"),
    "last_heard_at": ("timestamptz", "NULL"),
    "backlog": ("bigint", "NOT NULL DEFAULT -1"),
    "loss_ratio": ("double precision", "NULL"),
    "throughput_bps": ("double precision", "NULL"),
    "decided_at": ("timestamptz", "NULL"),
    "imposed": ("jsonb", "NOT NULL DEFAULT '[]'::jsonb"),
    "thresholds": ("jsonb", "NULL"),
}
_NEW_CHECKS = {
    "link_status_vantage_check": ("vantage", ["parent", "child"]),
    "link_status_state_check": ("state", ["unknown", "up", "idle", "degraded", "down"]),
    "link_status_reason_check": (
        "reason",
        ["unheard", "silent", "lagging", "lossy", "warm-up", "restoring"],
    ),
}


def _link_status_table_hcl() -> str:
    start = HCL.index('table "link_status"')
    return HCL[start:HCL.index('\ntable "', start + 1)]


def test_link_status_view_columns_and_checks():
    import re

    hcl = _link_status_table_hcl()
    sql = next(
        p.read_text(encoding="utf-8")
        for p in sorted(MIGRATIONS.glob("*.sql"))
        if p.name.endswith("_link_status_view_columns.sql")
    )
    for name, (typ, rest) in _NEW_COLUMNS.items():
        assert f'ADD COLUMN IF NOT EXISTS "{name}" {typ} {rest}' in sql, name
        assert re.search(rf'column "{name}" \{{', hcl), name
    # The columns that must stay nullable, so an older receiver's rows stay valid.
    for name in ("state", "reason", "last_heard_at", "loss_ratio", "throughput_bps",
                 "decided_at", "thresholds", "parent_id"):
        block = hcl[hcl.index(f'column "{name}"'):]
        assert "null = true" in block.split("}")[0], name
    for name, (col, values) in _NEW_CHECKS.items():
        expr = f"{col} IN (" + ", ".join(f"'{v}'" for v in values) + ")"
        assert f'ADD CONSTRAINT "{name}" CHECK ({expr}) NOT VALID' in sql, name
        assert f'VALIDATE CONSTRAINT "{name}"' in sql, name
        assert f'check "{name}"' in hcl and f'expr = "{expr}"' in hcl, name


def test_link_status_view_migration_keeps_the_legacy_checks():
    hcl = _link_status_table_hcl()
    assert "link_status_link_state_check" in hcl
    assert "link_status_traffic_check" in hcl
    sql = (MIGRATIONS / "20261009000000_link_status.sql").read_text(encoding="utf-8")
    assert "link_status_link_state_check" in sql
