"""failure_episodes under the label stamp trigger (migration 20261212000000).

What runs where:
  * The structural tests need nothing: the migration's text, schema.hcl and
    the atlas.sum entry.
  * The postgres tests run only when OPENDDIL_TEST_PG_DSN is set and psql is on
    PATH; otherwise they skip, and the skip reason names which is missing (CI
    sets both and fails the job on any skip). Each runs the whole migration
    chain inside BEGIN ... ROLLBACK (the files' own BEGIN; and COMMIT; lines
    removed), so the database must hold none of the stack's tables to begin
    with, and nothing is left behind.

Fixtures use invented values only: nations ATL, BDR, CRD; holders H1, H2;
policy ids example:policy-1 and urn:oid:1.3.6.1.4.1.32473.N.

The helpers below are copied from tests/test_label_body_verify_sql.py, not
imported from it.

Standard library plus pytest only.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent
MIGRATIONS = REPO_ROOT / "schema" / "migrations"
MIGRATION = MIGRATIONS / "20261212000000_failure_episodes_label_stamp.sql"
PREVIOUS = MIGRATIONS / "20261202000000_label_body_verify.sql"
HCL = REPO_ROOT / "schema" / "schema.hcl"
VECTORS = Path(__file__).parent / "vectors"

NULL_MARK = "<NULL>"
POLICY_1 = "example:policy-1"
POLICY_2 = "urn:oid:1.3.6.1.4.1.32473.2"
ZERO_KEY = "lk2:" + "0" * 64
HEX = "ab" * 32
TABLE = "failure_episodes"
TRIGGER = "trg_label_key_stamp"


def _text() -> str:
    return MIGRATION.read_text(encoding="utf-8")


def _code() -> str:
    return "\n".join(x for x in _text().split("\n") if not x.lstrip().startswith("--"))


def _hcl_table(name: str) -> str:
    m = re.search(r'^table "%s" \{\n(.*?)^\}\n' % name, HCL.read_text(encoding="utf-8"), re.S | re.M)
    assert m, name
    return m.group(1)


def _strip_txn(path: Path) -> str:
    lines = path.read_text(encoding="utf-8").split("\n")
    return "\n".join(x for x in lines if x not in ("BEGIN;", "COMMIT;"))


def _chain(include_new: bool = True) -> str:
    files = sorted(MIGRATIONS.glob("*.sql"))
    if not include_new:
        files = [f for f in files if f.name < MIGRATION.name]
    return "\n".join(_strip_txn(f).rstrip("\n") for f in files)


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


CASES = {c["name"]: c for c in _load(VECTORS / "first_dimension_chain.json")["cases"]}
# The one keyed chain case whose releasable_to is not NULL (the column is NOT NULL here).
LK2_CASE = CASES["release_bdr_no_holder"]
LK2_KEY = LK2_CASE["expect"]["label_key"]
LK2_BODY = LK2_CASE["expect"]["body"]
TWO_DIM_P2 = _load(VECTORS / "lk2.json")["declarations"]["nation_rights"]


# ---------------------------------------------------------------------------
# Postgres-free tests
# ---------------------------------------------------------------------------

def test_migration_sorts_after_the_body_verify_migration_and_is_in_atlas_sum():
    assert MIGRATION.name > PREVIOUS.name
    sum_lines = (MIGRATIONS / "atlas.sum").read_text(encoding="utf-8").splitlines()
    assert any(x.startswith(MIGRATION.name + " h1:") for x in sum_lines)


def test_own_transaction_with_local_timeouts():
    statements = [x for x in _text().split("\n") if x.strip() and not x.startswith("--")]
    assert statements[0] == "BEGIN;"
    assert re.fullmatch(r"SET LOCAL lock_timeout = '\d+m?s';", statements[1])
    assert re.fullmatch(r"SET LOCAL statement_timeout = '\d+m?s';", statements[2])
    assert statements[-1] == "COMMIT;"


def test_one_trigger_on_failure_episodes_and_no_function_is_replaced():
    code = _code()
    assert code.count("CREATE TRIGGER") == 1
    assert re.search(r'CREATE TRIGGER "trg_label_key_stamp"\s+BEFORE INSERT OR UPDATE ON "public"\."failure_episodes"\s+'
                     r'FOR EACH ROW EXECUTE FUNCTION "public"\."label_key_stamp"\(\);', code)
    assert "FUNCTION" not in code.replace('EXECUTE FUNCTION "public"."label_key_stamp"()', "")
    assert "CREATE TABLE" not in code
    tables = set(re.findall(r'ALTER TABLE "public"\."(\w+)"', code))
    assert tables == {TABLE}


def test_both_checks_are_replaced_and_validated_in_the_file():
    code = _code()
    for name in ("failure_episodes_label_key_form", "failure_episodes_label_pair"):
        assert code.count('DROP CONSTRAINT IF EXISTS "%s"' % name) == 1, name
        assert code.count('ADD CONSTRAINT "%s"' % name) == 1, name
        assert code.count('VALIDATE CONSTRAINT "%s"' % name) == 1, name
    assert code.count("NOT VALID") == 2
    assert _text().count("-- squawk-ignore constraint-missing-not-valid") == 2
    assert _text().count("-- squawk-ignore ban-drop-constraint") == 2


def test_schema_hcl_carries_the_widened_checks():
    body = _hcl_table(TABLE)
    assert "'^lk[12]:[0-9a-f]{64}$'" in body
    assert "'^refused:[a-z0-9_]+$'" in body
    assert "(label_key IS NULL) = (label IS NULL)" not in body
    assert "label_key IS NOT NULL AND ((label_key ~ '^refused:' AND label IS NULL)" in body
    assert "label_key ~ '^lk[12]:' AND label IS NOT NULL" in body
    assert "20261212000000" in body


# ---------------------------------------------------------------------------
# Postgres tests
# ---------------------------------------------------------------------------

def _pg_skip_reason() -> str | None:
    if not os.environ.get("OPENDDIL_TEST_PG_DSN"):
        return "OPENDDIL_TEST_PG_DSN is not set"
    if shutil.which("psql") is None:
        return "psql is not on PATH"
    return None


requires_pg = pytest.mark.skipif(_pg_skip_reason() is not None, reason=_pg_skip_reason() or "")


def _lit(value: str | None) -> str:
    if value is None:
        return "NULL"
    return "'" + value.replace("'", "''") + "'"


def _arr(values: list) -> str:
    if not values:
        return "ARRAY[]::text[]"
    return "ARRAY[" + ", ".join(_lit(x) for x in values) + "]::text[]"


def _jb(value) -> str:
    return _lit(json.dumps(value)) + "::jsonb"


def _run_psql(script: str) -> subprocess.CompletedProcess:
    dsn = os.environ["OPENDDIL_TEST_PG_DSN"]
    fd, path = tempfile.mkstemp(suffix=".sql", text=False)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(script.encode("utf-8"))
        return subprocess.run(
            ["psql", "-X", "-q", "-A", "-t", "-F", "\t", "-d", dsn, "-f", path],
            capture_output=True, text=True, encoding="utf-8", timeout=180,
        )
    finally:
        os.unlink(path)


FRESH_GUARD = """
DO $guard$
BEGIN
  IF to_regclass('public.inventory_items') IS NOT NULL OR to_regclass('public.label_policy') IS NOT NULL THEN
    RAISE EXCEPTION 'the test database is not empty: this test needs a fresh database';
  END IF;
END
$guard$;
"""


def _parse(proc: subprocess.CompletedProcess) -> dict[str, list[list[str]]]:
    assert proc.returncode == 0, proc.stderr
    rows: dict[str, list[list[str]]] = {}
    for line in proc.stdout.splitlines():
        if line:
            parts = line.split("\t")
            rows.setdefault(parts[0], []).append(parts[1:])
    return rows


def _run(body: str) -> dict[str, list[list[str]]]:
    """Run FRESH_GUARD, the whole chain, then `body`, all in one transaction
    that is rolled back. Returns {tag: [row fields after the tag, ...]}."""
    return _parse(_run_psql("\n".join([
        "\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, _chain(), "", body, "ROLLBACK;", "",
    ])))


def _tag(tag: str, select: str) -> str:
    cols = [c.strip() for c in select.split("|||")]
    inner = ", ".join("coalesce((%s)::text, '%s')" % (c, NULL_MARK) for c in cols)
    return "SELECT %s, %s;" % (_lit(tag), inner)


def _rows(tag: str) -> str:
    return ("SELECT %s, episode_id, coalesce(label_key, '%s'), coalesce(label::text, '%s') "
            "FROM failure_episodes ORDER BY episode_id;" % (_lit(tag), NULL_MARK, NULL_MARK))


def _refusals(tag: str) -> str:
    return "SELECT %s, table_name, reason, dimension, n FROM label_refusal ORDER BY 2, 3, 4;" % _lit(tag)


def _registry(tag: str) -> str:
    return "SELECT %s, label_key, label::text FROM label_registry ORDER BY 2;" % _lit(tag)


def _held_if_present(declaration: dict) -> str:
    """Also hold the declaration where label_policy_held exists. A later
    migration (20261203000000, not on this branch's base) adds that table and
    makes the trigger read declarations from it; this file must pass before and
    after it. clock_timestamp(): declared_at is in that table's primary key."""
    return ("DO $held$ BEGIN "
            "IF to_regclass('public.label_policy_held') IS NOT NULL THEN "
            "EXECUTE format('INSERT INTO label_policy_held (policy_id, declared_at, declaration, exports_4774, "
            "declared_by, reason, active) VALUES (%L, clock_timestamp(), %L::jsonb, false, ''example'', ''test'', false)', "
            + _lit(declaration["policy_id"]) + ", (" + _jb(declaration) + ")::text); "
            "END IF; END $held$;")


def _policy(policy_id: str = POLICY_1, declaration: dict | None = None) -> str:
    """Replace the singleton policy row (optionally with a declaration)."""
    sql = ("DELETE FROM label_policy; "
           "INSERT INTO label_policy (policy_id, declared_by, declared_at, declaration) "
           "VALUES (%s, 'example', now(), %s);"
           % (_lit(policy_id), _jb(declaration) if declaration is not None else "NULL"))
    if declaration is not None:
        sql += "\n" + _held_if_present(declaration)
    return sql


def _ins(episode_id: str, nation: str, release: list, key_sql: str = "NULL", label_sql: str = "NULL",
         tail: str = "") -> str:
    """One closed episode. key_sql and label_sql are SQL expressions."""
    return ("INSERT INTO failure_episodes (episode_id, detected_at, asset_id, cleared_at, originator_nation, "
            "releasable_to, body_sha256, label_key, label) "
            "VALUES (%s, '2026-01-01T00:00:00Z', 'asset-1', '2026-01-01T01:00:00Z', %s, %s, 'sha', %s, %s)%s;"
            % (_lit(episode_id), _lit(nation), _arr(release), key_sql, label_sql, (" " + tail) if tail else ""))


def _ins_lk2(episode_id: str, key: str = LK2_KEY, body: dict | None = None, release: list | None = None,
             tail: str = "") -> str:
    return _ins(episode_id, LK2_CASE["originator_nation"],
                LK2_CASE["releasable_to"] if release is None else release,
                _lit(key), _jb(LK2_BODY if body is None else body), tail)


def _stored(rows: list[list[str]]) -> dict[str, tuple[str | None, dict | None]]:
    return {r[0]: (None if r[1] == NULL_MARK else r[1], None if r[2] == NULL_MARK else json.loads(r[2]))
            for r in rows}


def test_the_lk2_fixture_is_usable_here():
    assert LK2_KEY.startswith("lk2:") and LK2_CASE["releasable_to"] is not None
    assert TWO_DIM_P2["policy_id"] == POLICY_2


@requires_pg
def test_the_trigger_and_both_checks_are_on_the_table():
    rows = _run("\n".join([
        _tag("trg", "(SELECT count(*) FROM pg_trigger WHERE tgrelid='public.failure_episodes'::regclass "
                    "AND tgname=%s AND NOT tgisinternal)" % _lit(TRIGGER)),
        _tag("trg_all", "(SELECT count(*) FROM pg_trigger WHERE tgrelid='public.failure_episodes'::regclass "
                        "AND NOT tgisinternal)"),
        "SELECT 'con', conname, convalidated::text FROM pg_constraint "
        "WHERE conrelid='public.failure_episodes'::regclass AND contype='c' ORDER BY 2;",
    ]))
    assert rows["trg"] == [["1"]] and rows["trg_all"] == [["1"]]
    assert rows["con"] == [["failure_episodes_label_key_form", "true"], ["failure_episodes_label_pair", "true"]]


@requires_pg
def test_an_lk2_episode_is_stored_as_given_and_its_key_registered():
    # No policy held at this tier, then the body's own policy held with its declaration.
    rows = _run("\n".join([
        _ins_lk2("e1"),
        _policy(POLICY_2, TWO_DIM_P2),
        _ins_lk2("e2"),
        _rows("row"), _registry("reg"), _refusals("ref"),
    ]))
    got = _stored(rows["row"])
    assert got["e1"] == (LK2_KEY, LK2_BODY)
    assert got["e2"] == (LK2_KEY, LK2_BODY)
    assert [(r[0], json.loads(r[1])) for r in rows["reg"]] == [(LK2_KEY, LK2_BODY)]
    assert "ref" not in rows


@requires_pg
def test_a_replayed_lk2_episode_is_one_row_and_one_registry_row():
    rows = _run("\n".join([
        _ins_lk2("e1", tail="ON CONFLICT DO NOTHING"),
        _ins_lk2("e1", tail="ON CONFLICT DO NOTHING"),
        _rows("row"), _registry("reg"), _refusals("ref"),
    ]))
    assert _stored(rows["row"]) == {"e1": (LK2_KEY, LK2_BODY)}
    assert len(rows["reg"]) == 1 and rows["reg"][0][0] == LK2_KEY
    assert "ref" not in rows


@requires_pg
def test_a_refused_episode_is_written_with_the_sentinel_and_counted():
    rows = _run("\n".join([
        # The key of another body.
        _ins_lk2("e_key", key=ZERO_KEY),
        # A good key and body, against columns that say something else.
        _ins_lk2("e_cols", release=["CRD"]),
        _rows("row"), _registry("reg"), _refusals("ref"),
    ]))
    got = _stored(rows["row"])
    assert got["e_key"] == ("refused:label_key_mismatch", None)
    assert got["e_cols"] == ("refused:label_columns_mismatch", None)
    assert "reg" not in rows
    assert rows["ref"] == [[TABLE, "label_columns_mismatch", "", "1"], [TABLE, "label_key_mismatch", "", "1"]]


@requires_pg
def test_a_refused_row_copied_in_stays_refused_and_is_not_counted_again():
    rows = _run("\n".join([
        _ins("e1", "ATL", ["BDR"], _lit("refused:label_key_mismatch")),
        _rows("row"), _refusals("ref"),
    ]))
    assert _stored(rows["row"]) == {"e1": ("refused:label_key_mismatch", None)}
    assert "ref" not in rows


@requires_pg
def test_an_episode_with_no_body_is_keyed_from_its_columns_when_a_policy_is_held():
    rows = _run("\n".join([
        _ins("e_none", "ATL", ["BDR"]),
        _policy(POLICY_1),
        _ins("e_cols", "ATL", ["BDR"]),
        # The writer's own lk1 key and body, as the projector compiles them.
        _ins("e_body", "ATL", ["BDR"], "label_key_of('ATL', ARRAY['BDR']::text[])",
             "label_body_of('ATL', ARRAY['BDR']::text[])"),
        _rows("row"), _registry("reg"), _refusals("ref"),
        _tag("want", "label_key_of('ATL', ARRAY['BDR']::text[]) ||| label_body_of('ATL', ARRAY['BDR']::text[])"),
    ]))
    want_key, want_body = rows["want"][0][0], json.loads(rows["want"][0][1])
    assert want_key.startswith("lk1:")
    got = _stored(rows["row"])
    assert got["e_none"] == (None, None)
    assert got["e_cols"] == (want_key, want_body)
    assert got["e_body"] == (want_key, want_body)
    assert [(r[0], json.loads(r[1])) for r in rows["reg"]] == [(want_key, want_body)]
    assert "ref" not in rows


@requires_pg
def test_an_episode_with_no_body_is_keyed_from_its_columns_under_a_two_dimension_policy():
    # Since 20261203000000 the trigger reads no declaration for a row with no
    # body: it is keyed from the two nation columns and never refused as
    # label_body_absent, whatever the policy declares.
    rows = _run("\n".join([
        _policy(POLICY_2, TWO_DIM_P2),
        _ins("e1", "ATL", ["BDR"]),
        _rows("row"), _registry("reg"), _refusals("ref"),
        _tag("want", "label_key_of('ATL', ARRAY['BDR']::text[]) ||| label_body_of('ATL', ARRAY['BDR']::text[])"),
    ]))
    want_key, want_body = rows["want"][0][0], json.loads(rows["want"][0][1])
    assert want_key.startswith("lk1:")
    assert _stored(rows["row"]) == {"e1": (want_key, want_body)}
    assert [(r[0], json.loads(r[1])) for r in rows["reg"]] == [(want_key, want_body)]
    assert "ref" not in rows


@requires_pg
def test_the_checks_alone_admit_and_reject_the_right_pairs():
    """With the trigger disabled, so that the two checks are what is tested."""
    body = _jb(LK2_BODY)
    cases = [
        ("ok_null", "NULL", "NULL", "ok"),
        ("ok_lk1", _lit("lk1:" + HEX), body, "ok"),
        ("ok_lk2", _lit("lk2:" + HEX), body, "ok"),
        ("ok_refused", _lit("refused:label_body_absent"), "NULL", "ok"),
        ("bad_lk3", _lit("lk3:" + HEX), body, "check_violation"),
        ("bad_short", _lit("lk2:abc"), body, "check_violation"),
        ("bad_refused_form", _lit("refused:Not A Reason"), "NULL", "check_violation"),
        ("bad_refused_with_body", _lit("refused:label_body_absent"), body, "check_violation"),
        ("bad_key_no_body", _lit("lk2:" + HEX), "NULL", "check_violation"),
        ("bad_body_no_key", "NULL", body, "check_violation"),
    ]
    lines = ["ALTER TABLE failure_episodes DISABLE TRIGGER trg_label_key_stamp;",
             "CREATE TEMP TABLE outcome (name text, result text);"]
    for name, key_sql, label_sql, _ in cases:
        lines.append(
            "DO $do$ BEGIN\n  %s\n  INSERT INTO outcome VALUES (%s, 'ok');\n"
            "EXCEPTION WHEN check_violation THEN INSERT INTO outcome VALUES (%s, 'check_violation');\nEND $do$;"
            % (_ins(name, "ATL", ["BDR"], key_sql, label_sql), _lit(name), _lit(name)))
    lines.append("SELECT 'out', name, result FROM outcome ORDER BY 2;")
    rows = _run("\n".join(lines))
    got = {r[0]: r[1] for r in rows["out"]}
    assert got == {name: want for name, _, _, want in cases}


@requires_pg
def test_rows_written_before_the_migration_pass_it_unchanged():
    """An lk1 row and an unkeyed row, written under the old checks with no
    trigger, are the same after the file runs; an update then stamps the
    unkeyed one."""
    old = "\n".join([
        _policy(POLICY_1),
        _ins("e_lk1", "ATL", ["BDR"], "label_key_of('ATL', ARRAY['BDR']::text[])",
             "label_body_of('ATL', ARRAY['BDR']::text[])"),
        _ins("e_null", "ATL", ["BDR"]),
        _rows("before"),
    ])
    after = "\n".join([
        _rows("after"),
        "UPDATE failure_episodes SET originator_nation = originator_nation WHERE episode_id = 'e_null';",
        _rows("stamped"),
        _tag("reg", "(SELECT count(*) FROM label_registry)"),
    ])
    rows = _parse(_run_psql("\n".join([
        "\\set ON_ERROR_STOP 1", "BEGIN;", FRESH_GUARD, _chain(include_new=False), "", old,
        _strip_txn(MIGRATION), after, "ROLLBACK;", "",
    ])))
    before = _stored(rows["before"])
    assert before["e_null"] == (None, None) and before["e_lk1"][0].startswith("lk1:")
    assert _stored(rows["after"]) == before
    stamped = _stored(rows["stamped"])
    assert stamped["e_null"] == before["e_lk1"] and stamped["e_lk1"] == before["e_lk1"]
    assert rows["reg"] == [["1"]]


def test_every_reason_the_chain_can_write_fits_the_refused_form():
    """label_key_form admits refused:[a-z0-9_]+. Every reason literal the
    migrations hand to lk2_no_key, or assign to the trigger's v_reason, must fit."""
    reasons = set()
    for f in MIGRATIONS.glob("*.sql"):
        text = f.read_text(encoding="utf-8")
        reasons.update(re.findall(r"lk2_no_key\"?\('([^']*)'", text))
        reasons.update(re.findall(r"v_reason := '([^']*)'", text))
    assert {"no_policy", "label_key_mismatch", "label_columns_mismatch"} <= reasons
    assert [r for r in sorted(reasons) if not re.fullmatch(r"[a-z0-9_]+", r)] == []


@requires_pg
def test_a_reason_outside_the_refused_form_is_rejected_by_the_check_with_the_trigger_on():
    # No code path writes such a reason today (see the test above). If one ever
    # did, the trigger would pass the refused key through and the check would
    # reject the insert, losing the episode: pinned here as the behaviour.
    rows = _run("\n".join([
        "CREATE TEMP TABLE outcome (name text, result text);",
        *["DO $do$ BEGIN\n  %s\n  INSERT INTO outcome VALUES (%s, 'ok');\n"
          "EXCEPTION WHEN check_violation THEN INSERT INTO outcome VALUES (%s, 'check_violation');\nEND $do$;"
          % (_ins(name, "ATL", ["BDR"], _lit(key)), _lit(name), _lit(name))
          for name, key in [("e_upper", "refused:Bad_Reason"), ("e_dash", "refused:bad-reason"),
                            ("e_colon", "refused:bad:reason"), ("e_empty", "refused:"),
                            ("e_good", "refused:good_reason_2")]],
        "SELECT 'out', name, result FROM outcome ORDER BY 2;",
        _rows("row"), _refusals("ref"),
    ]))
    assert {r[0]: r[1] for r in rows["out"]} == {
        "e_upper": "check_violation", "e_dash": "check_violation", "e_colon": "check_violation",
        "e_empty": "check_violation", "e_good": "ok"}
    assert _stored(rows["row"]) == {"e_good": ("refused:good_reason_2", None)}
    assert "ref" not in rows


@requires_pg
def test_an_update_of_a_refused_row_leaves_it_refused_and_uncounted():
    rows = _run("\n".join([
        _ins_lk2("e1", key=ZERO_KEY),
        _tag("n0", "(SELECT sum(n) FROM label_refusal)"),
        # Columns that would now stamp a good key; a cleared_at change as well.
        "UPDATE failure_episodes SET originator_nation = 'CRD', releasable_to = ARRAY['ATL']::text[], "
        "cleared_at = '2026-01-01T02:00:00Z' WHERE episode_id = 'e1';",
        _rows("row"), _refusals("ref"), _registry("reg"),
    ]))
    assert rows["n0"] == [["1"]]
    assert _stored(rows["row"]) == {"e1": ("refused:label_key_mismatch", None)}
    assert rows["ref"] == [[TABLE, "label_key_mismatch", "", "1"]]
    assert "reg" not in rows


@requires_pg
def test_an_update_of_an_lk1_row_with_a_changed_nation_is_rekeyed_from_its_columns():
    rows = _run("\n".join([
        _policy(POLICY_1),
        _ins("e1", "ATL", ["BDR"], "label_key_of('ATL', ARRAY['BDR']::text[])",
             "label_body_of('ATL', ARRAY['BDR']::text[])"),
        _tag("old", "label_key_of('ATL', ARRAY['BDR']::text[])"),
        "UPDATE failure_episodes SET originator_nation = 'CRD' WHERE episode_id = 'e1';",
        _rows("row"), _registry("reg"), _refusals("ref"),
        _tag("want", "label_key_of('CRD', ARRAY['BDR']::text[]) ||| label_body_of('CRD', ARRAY['BDR']::text[])"),
    ]))
    old_key = rows["old"][0][0]
    want_key, want_body = rows["want"][0][0], json.loads(rows["want"][0][1])
    assert want_key.startswith("lk1:") and want_key != old_key
    assert _stored(rows["row"]) == {"e1": (want_key, want_body)}
    assert sorted(r[0] for r in rows["reg"]) == sorted([old_key, want_key])
    assert "ref" not in rows


@requires_pg
def test_an_update_of_an_lk2_row_with_a_changed_nation_is_refused_as_columns_mismatch():
    rows = _run("\n".join([
        _ins_lk2("e1"),
        "UPDATE failure_episodes SET originator_nation = 'CRD' WHERE episode_id = 'e1';",
        _rows("row"), _refusals("ref"),
    ]))
    assert _stored(rows["row"]) == {"e1": ("refused:label_columns_mismatch", None)}
    assert rows["ref"] == [[TABLE, "label_columns_mismatch", "", "1"]]
