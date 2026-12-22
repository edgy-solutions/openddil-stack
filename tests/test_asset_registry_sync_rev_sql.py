"""
asset_registry keeps the rev of the last registry-sync record applied to it:
schema/migrations/20261215000000_asset_registry_sync_rev.sql.

The postgres tests skip without OPENDDIL_TEST_PG_DSN and psql, exactly as
tests/test_label_body_verify_sql.py skips (CI fails the job on any skip). Each
runs the whole chain inside BEGIN ... ROLLBACK through that file's helpers.

Fixtures use invented values only.
"""
from __future__ import annotations

import importlib.util
import re
from pathlib import Path

TESTS = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("label_body_verify_helpers_sync_rev", TESTS / "test_label_body_verify_sql.py")
lbv = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lbv)
requires_pg = lbv.requires_pg

MIGRATION = lbv.MIGRATIONS / "20261215000000_asset_registry_sync_rev.sql"
PREVIOUS = lbv.MIGRATIONS / "20261214000000_region_registry_label.sql"
NULL = lbv.NULL_MARK


def _code() -> str:
    return "\n".join(x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if not x.lstrip().startswith("--"))


def _run(body: str, include_new: bool = True) -> dict[str, list[list[str]]]:
    """FRESH_GUARD, the chain (with or without this migration), then `body`, in one
    transaction that is rolled back. Returns {tag: [row fields after the tag, ...]}."""
    chain = lbv._chain(True, None if include_new else PREVIOUS)
    script = "\n".join(["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, chain, "", body, "ROLLBACK;", ""])
    proc = lbv._run_psql(script)
    assert proc.returncode == 0, proc.stderr
    rows: dict[str, list[list[str]]] = {}
    for line in proc.stdout.splitlines():
        if line:
            parts = line.split("\t")
            rows.setdefault(parts[0], []).append(parts[1:])
    return rows


# --- offline ---------------------------------------------------------------

def test_sorts_after_the_registry_label_migration_and_is_in_atlas_sum():
    assert MIGRATION.name > PREVIOUS.name
    assert not [f for f in lbv.MIGRATIONS.glob("*.sql") if PREVIOUS.name < f.name < MIGRATION.name]
    sums = (lbv.MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    assert any(x.startswith(MIGRATION.name + " h1:") for x in sums)


def test_own_transaction_with_local_timeouts_and_one_additive_alter():
    statements = [x for x in MIGRATION.read_text(encoding="utf-8").split("\n") if x.strip() and not x.startswith("--")]
    assert statements[0] == "BEGIN;"
    assert re.fullmatch(r"SET LOCAL lock_timeout = '\d+m?s';", statements[1])
    assert re.fullmatch(r"SET LOCAL statement_timeout = '\d+m?s';", statements[2])
    assert statements[3:-1] == ['ALTER TABLE "public"."asset_registry" ADD COLUMN IF NOT EXISTS "sync_rev" bigint NULL;']
    assert statements[-1] == "COMMIT;"


def test_nothing_is_dropped_or_rewritten_and_the_column_has_no_default():
    code = _code().upper()
    for word in ("DEFAULT", "DELETE", "DROP", "UPDATE", "NOT NULL", "TRIGGER"):
        assert word not in code, word


# --- postgres ----------------------------------------------------------------

_COLUMN = ("SELECT 'col', data_type, is_nullable, coalesce(column_default, '%s') FROM information_schema.columns "
           "WHERE table_schema = 'public' AND table_name = 'asset_registry' AND column_name = 'sync_rev';" % NULL)


@requires_pg
def test_column_is_nullable_bigint_with_no_default_and_absent_before_the_migration():
    rows = _run(_COLUMN)
    assert rows["col"] == [["bigint", "YES", NULL]]
    assert _run(_COLUMN, include_new=False).get("col") is None


@requires_pg
def test_an_existing_row_reads_null_and_a_new_row_defaults_to_null():
    insert = ("INSERT INTO asset_registry (asset_id, edge_id, region_id, assignment_source, assigned_by) "
              "VALUES ('1010', 'e1', 'R1', 'position', 'example');")
    read = "SELECT 'rev', coalesce(sync_rev::text, '%s') FROM asset_registry WHERE asset_id = '1010';" % NULL
    # A row that exists before the migration, then the migration.
    chain_before = lbv._chain(True, PREVIOUS)
    script = "\n".join(["\\set ON_ERROR_STOP 1", "BEGIN;", lbv.FRESH_GUARD, chain_before, insert,
                        lbv._strip_txn(MIGRATION), read, "ROLLBACK;", ""])
    proc = lbv._run_psql(script)
    assert proc.returncode == 0, proc.stderr
    assert [l.split("\t") for l in proc.stdout.splitlines() if l] == [["rev", NULL]]
    # A row written after it, with no value for the column.
    assert _run(insert + "\n" + read)["rev"] == [[NULL]]


@requires_pg
def test_the_column_takes_a_millisecond_epoch_and_the_migration_is_repeatable():
    body = "\n".join([
        "INSERT INTO asset_registry (asset_id, edge_id, region_id, assignment_source, assigned_by, sync_rev) "
        "VALUES ('1010', 'e1', 'R1', 'position', 'example', 1798000000000);",
        lbv._strip_txn(MIGRATION),
        "SELECT 'rev', sync_rev::text FROM asset_registry WHERE asset_id = '1010';",
    ])
    assert _run(body)["rev"] == [["1798000000000"]]
