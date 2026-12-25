"""failure_episodes (ADR-0051 first slice, item 2): declared, migrated, and
the slice stays inside its fence (no other table, no ledger change, no task
columns)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MIG_DIR = ROOT / "schema" / "migrations"
HCL = (ROOT / "schema" / "schema.hcl").read_text(encoding="utf-8")
MIGRATION = (MIG_DIR / "20261113000000_failure_episodes.sql").read_text(encoding="utf-8")
COLUMNS = (
    "episode_id", "detected_at", "asset_id", "component", "fault_code",
    "cleared_at", "cleared_by", "resolution", "sources", "baseline_id",
    "mod_compliance", "originator_nation", "releasable_to", "label_key", "label",
    "edge_id", "region_id", "body_sha256", "updated_at",
)
WITHHELD = (
    "body_sha256", "stage", "reason", "asset_id", "episode_id", "detected_at",
    "body", "edge_id", "region_id", "first_seen_at", "last_seen_at", "times_seen",
)
# Columns a later migration added, by the file that adds them. They are in
# schema.hcl and in their own file, and not in the creating migration.
ADDED_LATER = {
    "20261224020000_failure_episodes_condition_usage.sql": ("condition_ref", "usage_at_open"),
    "20261224030000_failure_episodes_usage_at_close.sql": ("usage_at_close",),
}
FLOOR = "20261031000000"


def _hcl_block():
    start = HCL.index('table "failure_episodes" ')
    nxt = HCL.find('\ntable "', start + 1)
    return HCL[start:] if nxt == -1 else HCL[start:nxt]


def _withheld_block():
    start = HCL.index('table "failure_episodes_withheld"')
    nxt = HCL.find('\ntable "', start + 1)
    return HCL[start:] if nxt == -1 else HCL[start:nxt]


def test_table_declared_and_migrated():
    assert 'CREATE TABLE "public"."failure_episodes" (' in MIGRATION
    block = _hcl_block()
    for c in COLUMNS:
        assert f'"{c}" ' in MIGRATION, c
        assert f'column "{c}"' in block, c
    later = [c for cols in ADDED_LATER.values() for c in cols]
    for name, cols in ADDED_LATER.items():
        text = (MIG_DIR / name).read_text(encoding="utf-8")
        for c in cols:
            assert f'ADD COLUMN IF NOT EXISTS "{c}" ' in text, c
            assert f'"{c}"' not in MIGRATION, c
            assert f'column "{c}"' in block, c
    assert not set(later) & set(COLUMNS) and len(later) == len(set(later))
    assert block.count("  column ") == len(COLUMNS) + len(later)


def test_releasable_to_has_no_default():
    sql = re.search(r'"releasable_to" text\[\][^\n]*', MIGRATION).group(0)
    assert "DEFAULT" not in sql and "NOT NULL" in sql
    m = re.search(r'column "releasable_to" \{.*?\n  \}', _hcl_block(), re.S).group(0)
    assert "default" not in m


def test_label_and_nation_columns_have_no_default():
    ddl = MIGRATION[MIGRATION.index('CREATE TABLE "public"."failure_episodes" ('):]
    ddl = ddl[: ddl.index("\n);")]
    for c in ("originator_nation", "releasable_to", "label_key", "label"):
        line = re.search(rf'^  "{c}" [^\n]*', ddl, re.M).group(0)
        assert "DEFAULT" not in line, c
        blk = re.search(rf'column "{c}" \{{.*?\n  \}}', _hcl_block(), re.S).group(0)
        assert "default" not in blk, c
    assert "failure_episodes_label_key_form" in MIGRATION
    assert "failure_episodes_label_pair" in MIGRATION
    assert '"idx_failure_episodes_label_key"' in MIGRATION


def test_withheld_table_declared_and_migrated():
    assert 'CREATE TABLE "public"."failure_episodes_withheld" (' in MIGRATION
    block = _withheld_block()
    for c in WITHHELD:
        assert f'"{c}" ' in MIGRATION, c
        assert f'column "{c}"' in block, c
    assert block.count("  column ") == len(WITHHELD)
    assert 'PRIMARY KEY ("body_sha256", "stage", "reason")' in MIGRATION
    assert "columns = [column.body_sha256, column.stage, column.reason]" in block
    assert '"idx_failure_episodes_withheld_asset_id"' in MIGRATION


def test_primary_key():
    assert 'PRIMARY KEY ("episode_id", "detected_at")' in MIGRATION
    assert "columns = [column.episode_id, column.detected_at]" in _hcl_block()


def test_own_transaction_with_local_timeouts():
    # Atlas applies with --tx-mode none, so the file is its own transaction:
    # BEGIN, then both timeouts as SET LOCAL, before any other statement;
    # COMMIT as the last statement. squawk: require-lock-timeout,
    # require-statement-timeout. A test that runs this file inside its own
    # BEGIN ... ROLLBACK must drop the BEGIN;/COMMIT; lines first.
    lines = MIGRATION.split("\n")
    statements = [x for x in lines if x.strip() and not x.startswith("--")]
    assert statements[0] == "BEGIN;"
    assert re.fullmatch(r"SET LOCAL lock_timeout = '\d+m?s';", statements[1])
    assert re.fullmatch(r"SET LOCAL statement_timeout = '\d+m?s';", statements[2])
    assert statements[-1] == "COMMIT;"
    assert lines.count("BEGIN;") == 1
    assert lines.count("COMMIT;") == 1


def test_no_usage_meter_or_task_columns():
    # No column is named for one meter or for a task. usage_at_open holds the
    # meters read at open as one object, keyed by meter kind.
    for c in COLUMNS + tuple(c for cols in ADDED_LATER.values() for c in cols):
        assert not re.search(r"rounds|moves|task", c)
    assert not re.search(r'"[a-z_]*(rounds|moves|task)[a-z_]*" (text|int|jsonb|timestamptz)', MIGRATION)


SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
# An optional schema, then the table name, each quoted or not. Group 1 is the table name.
TABLE_NAME = r'(?:"?\w+"?\s*\.\s*)?"?(\w+)"?'
CREATE_TABLE = re.compile(
    r"\bCREATE\s+(?:(?:GLOBAL|LOCAL)\s+)?(?:(?:TEMP|TEMPORARY|UNLOGGED)\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?"
    + TABLE_NAME,
    re.I,
)
ALTER_TABLE = re.compile(r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?" + TABLE_NAME, re.I)
TASK_COLUMN = re.compile(r'(?<![\w"])"?(task_id|task_status|task_state)"?(?![\w"])')


def slice_violations(sql_texts):
    """Violations of the slice fence over migration texts newer than FLOOR. Comments are dropped first, so prose
    naming a table is not a statement."""
    out = []
    for text in sql_texts:
        sql = SQL_COMMENT.sub(" ", text)
        for m in CREATE_TABLE.finditer(sql):
            if m.group(1).lower() not in ("failure_episodes", "failure_episodes_withheld"):
                out.append(f"CREATE TABLE {m.group(1).lower()}")
        if any(m.group(1).lower() == "egress_delivered_events" for m in ALTER_TABLE.finditer(sql)):
            out.append("ALTER TABLE egress_delivered_events")
        for m in TASK_COLUMN.finditer(sql):
            out.append(f"column {m.group(1)}")
    return out


# Named exception (ruling 9 December): the label-key compat migration adds the two label tables and nothing
# else the fence reports. It is excluded from the real-tree check and pinned to exactly those two.
LABEL_KEY_COMPAT = {
    "20261121000000_label_key_compat_columns.sql": [
        "CREATE TABLE label_policy", "CREATE TABLE label_registry"],
}

# Named exception, proposed in the same form (stack #10): the label-body verify migration adds the refusal
# table and nothing else the fence reports.
LABEL_BODY_VERIFY = {
    "20261202000000_label_body_verify.sql": ["CREATE TABLE label_refusal"],
}

# Named exception, proposed in the same form: the indicators migration adds the two indicator tables
# (ADR-0053 section 1) and nothing else the fence reports.
INDICATORS = {
    "20261224040000_indicators.sql": ["CREATE TABLE indicators", "CREATE TABLE indicators_withheld"],
}

# Every named exception. Each file is excluded from the real-tree check and pinned below to exactly its own list.
EXCEPTIONS = {**LABEL_KEY_COMPAT, **LABEL_BODY_VERIFY, **INDICATORS}


def _real_texts():
    return [
        p.read_text(encoding="utf-8")
        for p in sorted(MIG_DIR.glob("*.sql"))
        if p.name.split("_")[0] > FLOOR and p.name not in EXCEPTIONS
    ]


def test_real_tree_has_no_violations():
    texts = _real_texts()
    assert texts
    assert slice_violations(texts) == []


def test_each_exception_is_exactly_its_own_changes():
    for name, allowed in EXCEPTIONS.items():
        assert name.split("_")[0] > FLOOR, name
        assert sorted(slice_violations([(MIG_DIR / name).read_text(encoding="utf-8")])) == sorted(allowed), name


def test_red_ledger_alter_and_new_table_reported():
    alter = 'ALTER TABLE "public"."egress_delivered_events" ADD COLUMN "task_status" text NULL;'
    v = slice_violations(_real_texts() + [alter])
    assert "ALTER TABLE egress_delivered_events" in v
    assert "column task_status" in v
    create = 'CREATE TABLE "public"."episode_tasks" ("id" text NOT NULL);'
    assert "CREATE TABLE episode_tasks" in slice_violations(_real_texts() + [create])


def test_red_task_id_on_withheld_reported():
    planted = 'ALTER TABLE "public"."failure_episodes_withheld" ADD COLUMN "task_id" text NULL;'
    assert "column task_id" in slice_violations(_real_texts() + [planted])


# Every spelling Postgres accepts for the three fenced statements. The first fence matched only the quoted,
# schema-qualified form, so a migration written `CREATE TABLE IF NOT EXISTS` added two tables unseen.
SEEN_CREATES = {
    'CREATE TABLE IF NOT EXISTS "public"."episode_tasks" ("id" text NOT NULL);': "episode_tasks",
    "create table if not exists public.episode_tasks (id text not null);": "episode_tasks",
    'CREATE TABLE "episode_tasks" ("id" text NOT NULL);': "episode_tasks",
    "CREATE TABLE episode_tasks (id text NOT NULL);": "episode_tasks",
    'CREATE UNLOGGED TABLE "public"."episode_tasks" ("id" text NOT NULL);': "episode_tasks",
    "CREATE TEMPORARY TABLE IF NOT EXISTS episode_tasks (id text);": "episode_tasks",
    'CREATE TABLE\n  IF NOT EXISTS\n  "public"."episode_tasks" ("id" text NOT NULL);': "episode_tasks",
}


def test_red_every_create_table_spelling_reported():
    for sql, name in SEEN_CREATES.items():
        assert f"CREATE TABLE {name}" in slice_violations([sql]), sql


def test_red_every_ledger_alter_spelling_reported():
    for sql in (
        'ALTER TABLE IF EXISTS "public"."egress_delivered_events" ADD COLUMN "x" text NULL;',
        'ALTER TABLE ONLY "public"."egress_delivered_events" ADD COLUMN "x" text NULL;',
        "ALTER TABLE egress_delivered_events ADD COLUMN x text NULL;",
        "alter table public.egress_delivered_events add column x text null;",
    ):
        assert "ALTER TABLE egress_delivered_events" in slice_violations([sql]), sql


def test_red_unquoted_task_column_reported():
    planted = "ALTER TABLE failure_episodes_withheld ADD COLUMN IF NOT EXISTS task_state text NULL;"
    assert "column task_state" in slice_violations([planted])


def test_allowed_tables_in_every_spelling_pass():
    for sql in (
        'CREATE TABLE IF NOT EXISTS "public"."failure_episodes" ("episode_id" text NOT NULL);',
        "CREATE TABLE failure_episodes_withheld (body_sha256 text NOT NULL);",
    ):
        assert slice_violations([sql]) == [], sql


def test_comments_and_near_names_are_not_reported():
    sql = (
        '-- CREATE TABLE "public"."episode_tasks" would break the fence.\n'
        "/* ALTER TABLE egress_delivered_events is out of scope. */\n"
        'ALTER TABLE "public"."egress_delivered_events_archive" ADD COLUMN "subtask_ids" text NULL;\n'
    )
    assert slice_violations([sql]) == []
