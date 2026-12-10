"""failure_episodes_withheld.released_at: one nullable column, migrated and declared. Static, no database."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIG_DIR = ROOT / "schema" / "migrations"
NAME = "20261211000000_failure_episodes_withheld_released.sql"
MIGRATION = MIG_DIR / NAME
HCL = (ROOT / "schema" / "schema.hcl").read_text(encoding="utf-8")


def _statements():
    text = "\n".join(l for l in MIGRATION.read_text(encoding="utf-8").splitlines() if not l.lstrip().startswith("--"))
    return [s.strip() for s in text.split(";") if s.strip()]


def test_migration_exists_and_sorts_after_every_other():
    assert MIGRATION.is_file()
    others = [p.name for p in MIG_DIR.glob("*.sql") if p.name != NAME]
    assert others and all(o < NAME for o in others)


def test_migration_is_in_atlas_sum():
    lines = (MIG_DIR / "atlas.sum").read_text(encoding="utf-8").splitlines()
    assert any(l.startswith(NAME + " h1:") for l in lines)


def test_adds_exactly_one_nullable_column_without_default():
    stmts = _statements()
    assert stmts[0] == "BEGIN" and stmts[-1] == "COMMIT"
    assert "SET LOCAL lock_timeout = '5s'" in stmts
    assert "SET LOCAL statement_timeout = '60s'" in stmts
    body = [s for s in stmts if not s.startswith(("BEGIN", "COMMIT", "SET LOCAL"))]
    assert body == ['ALTER TABLE "public"."failure_episodes_withheld" ADD COLUMN "released_at" timestamptz NULL']
    assert not re.search(r"\b(DEFAULT|NOT\s+NULL)\b", body[0], re.I)


def test_touches_no_other_table():
    sql = "\n".join(_statements())
    assert re.findall(r"\b(?:ALTER|CREATE|DROP)\s+TABLE\b", sql, re.I) == ["ALTER TABLE"]
    assert "CREATE INDEX" not in sql.upper()
    assert sql.count("failure_episodes") == 1


def test_schema_hcl_declares_the_column_nullable():
    start = HCL.index('table "failure_episodes_withheld"')
    nxt = HCL.find('\ntable "', start + 1)
    block = HCL[start:] if nxt == -1 else HCL[start:nxt]
    m = re.search(r'column "released_at" \{(.*?)\}', block, re.S)
    assert m
    assert re.search(r"type\s*=\s*timestamptz", m.group(1))
    assert re.search(r"null\s*=\s*true", m.group(1))
    assert "default" not in m.group(1)
