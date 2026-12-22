"""What Atlas leaves after a failed apply of the label key migration, and what a retry does.

The chart applies migrations with `atlas migrate apply --tx-mode none`, from the image in
`utilities.atlas` (arigaio/atlas:0.32.0). The hub's schema Job retries on failure
(restartPolicy OnFailure, backoffLimit 6), so the same command runs again.

20261121000000 is one BEGIN/COMMIT with `lock_timeout` 5 s. Here a second session holds
ACCESS SHARE on one of its 17 tables, standing in for a long reader. The file is applied twice
with the lock held and once after it is released. After each apply the test records the
revision row Atlas left and the schema of `public`.

Needs: OPENDDIL_TEST_PG_DSN (a Postgres the test may create databases on), psql on PATH,
docker, and ATLAS_IMAGE (the image to run). Nothing skips: a missing need fails the test.
The CI job is `atlas failed apply and retry` in .github/workflows/schema-checks.yml.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.parse
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "schema" / "migrations"
TARGET = "20261121000000"
TARGET_FILE = next(MIGRATIONS.glob(TARGET + "_*.sql"))
TABLES = re.findall(r'^ALTER TABLE "public"\."(\w+)"', TARGET_FILE.read_text(encoding="utf-8"), re.M)
NEW_TABLES = ("label_policy", "label_registry")
NEW_FUNCTIONS = ("label_key_of", "label_body_of", "label_key_stamp")
# What a later file replaces on purpose: removed object -> (the file that replaces it, what it puts in
# its place). The later apply must remove exactly these (for the files present) and nothing else, and
# each replacement must be there afterwards.
REPLACED_LATER = {
    "trg asset_declaration.trg_label_key_stamp": (
        "20261213000000_declaration_correlation_label.sql", "trg asset_declaration.trg_label_stamp_declaration"),
    "trg asset_correlation.trg_label_key_stamp": (
        "20261213000000_declaration_correlation_label.sql", "trg asset_correlation.trg_label_stamp_correlation"),
}
APPLY_TIMEOUT = 240

FINGERPRINT = """
select 'col ' || table_name || '.' || column_name from information_schema.columns where table_schema = 'public'
union all
select 'trg ' || c.relname || '.' || t.tgname from pg_trigger t join pg_class c on c.oid = t.tgrelid
  join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public' and not t.tgisinternal
union all
select 'idx ' || indexname from pg_indexes where schemaname = 'public'
union all
select 'tab ' || table_name from information_schema.tables where table_schema = 'public'
union all
select 'fn ' || p.proname from pg_proc p join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'public'
"""

REVISION = (
    "select row_to_json(r)::text from atlas_schema_revisions.atlas_schema_revisions r "
    "where version = '%s'" % TARGET
)


def _need(name: str) -> str:
    value = os.environ.get(name)
    assert value, "%s is not set; this test does not skip" % name
    return value


def _dsn(db: str) -> str:
    u = urllib.parse.urlsplit(_need("OPENDDIL_TEST_PG_DSN"))
    return urllib.parse.urlunsplit((u.scheme, u.netloc, "/" + db, u.query, ""))


def _psql(dsn: str, sql: str) -> list[str]:
    p = subprocess.run(["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1", "-d", dsn, "-c", sql],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, "psql failed: %s" % p.stderr.strip()[-400:]
    return [line for line in p.stdout.splitlines() if line.strip()]


def _atlas(db: str, amount: int | None = None) -> tuple[int, str, float]:
    """One `atlas migrate apply`, as the chart runs it. The URL carries the CI password only."""
    u = urllib.parse.urlsplit(_dsn(db))
    url = urllib.parse.urlunsplit(("postgres", u.netloc, u.path, "sslmode=disable", ""))
    cmd = ["docker", "run", "--rm", "--network", "host",
           "-v", "%s:/migrations:ro" % MIGRATIONS.as_posix(),
           _need("ATLAS_IMAGE"), "migrate", "apply",
           "--dir", "file:///migrations", "--tx-mode", "none", "--url", url]
    if amount is not None:
        cmd.append(str(amount))
    t0 = time.monotonic()
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=APPLY_TIMEOUT)
    return p.returncode, (p.stdout + p.stderr).replace(u.password or "\0", "***"), time.monotonic() - t0


def _revision(db: str) -> dict | None:
    rows = _psql(_dsn(db), REVISION)
    assert len(rows) <= 1, "more than one revision row for %s" % TARGET
    if not rows:
        return None
    r = json.loads(rows[0])
    return {k: r.get(k) for k in ("version", "applied", "total", "error", "error_stmt")}


def _schema(db: str) -> set[str]:
    return set(_psql(_dsn(db), FINGERPRINT))


class _Reader:
    """A session that holds ACCESS SHARE on one table until released."""

    def __init__(self, db: str, table: str):
        self.dsn, self.table = _dsn(db), table
        self.p = subprocess.Popen(["psql", "-X", "-q", "-d", self.dsn], stdin=subprocess.PIPE,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        self.p.stdin.write('BEGIN;\nLOCK TABLE "public"."%s" IN ACCESS SHARE MODE;\n' % table)
        self.p.stdin.flush()
        held = ("select count(*) from pg_locks l join pg_class c on c.oid = l.relation "
                "where c.relname = '%s' and l.mode = 'AccessShareLock' and l.granted "
                "and l.pid <> pg_backend_pid()" % table)
        deadline = time.monotonic() + 30
        while _psql(self.dsn, held) != ["1"]:
            assert self.p.poll() is None, "the reader session ended: %s" % self.p.stderr.read()[-400:]
            assert time.monotonic() < deadline, "the reader's lock on %s is not held after 30 s" % table
            time.sleep(0.5)

    def release(self) -> None:
        if self.p.poll() is None:
            self.p.stdin.write("ROLLBACK;\n\\q\n")
            self.p.stdin.close()
            self.p.wait(timeout=30)


def _summary(lines: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    print("\n".join(lines))
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n\n")


@pytest.fixture
def fresh_db(request):
    _need("ATLAS_IMAGE")
    assert shutil.which("psql"), "psql is not on PATH; this test does not skip"
    assert shutil.which("docker"), "docker is not on PATH; this test does not skip"
    db = "atlas_retry_%s_%d" % (request.node.callspec.id, os.getpid())
    admin = _need("OPENDDIL_TEST_PG_DSN")
    _psql(admin, 'drop database if exists "%s"' % db)
    _psql(admin, 'create database "%s"' % db)
    yield db
    _psql(admin, 'drop database if exists "%s" with (force)' % db)


def test_the_file_names_17_tables():
    assert len(TABLES) == 17 and len(set(TABLES)) == 17


@pytest.mark.parametrize("held", ["inventory_items", "asset_fielding"], ids=["first", "last"])
def test_a_failed_apply_leaves_nothing_and_the_retry_completes(fresh_db, held):
    """`held` is the first or the last of the 17 tables the file alters."""
    before = sorted(p.name for p in MIGRATIONS.glob("*.sql") if p.name < TARGET)
    rc, out, _ = _atlas(fresh_db, len(before))
    assert rc == 0, "applying the %d files before %s failed:\n%s" % (len(before), TARGET, out[-1500:])
    assert _revision(fresh_db) is None
    base = _schema(fresh_db)
    log = ["### Atlas %s, %s held, %s" % (_need("ATLAS_IMAGE"), held, TARGET_FILE.name), ""]

    runs = []
    reader = _Reader(fresh_db, held)
    try:
        for attempt in (1, 2):
            rc, out, secs = _atlas(fresh_db, 1)
            runs.append((attempt, "lock held", rc, out, secs, _revision(fresh_db), _schema(fresh_db)))
    finally:
        reader.release()
    rc, out, secs = _atlas(fresh_db, 1)
    runs.append((3, "lock released", rc, out, secs, _revision(fresh_db), _schema(fresh_db)))
    # Files that sort after this one are not this test's subject. When there are any, the
    # further apply runs them and must neither fail nor undo what the retry made, and one more
    # apply after that must find nothing pending.
    later = sorted(p.name for p in MIGRATIONS.glob("*.sql") if p.name > TARGET_FILE.name)
    if later:
        rc, out, secs = _atlas(fresh_db)
        runs.append((4, "%d later files" % len(later), rc, out, secs, _revision(fresh_db), _schema(fresh_db)))
    rc, out, secs = _atlas(fresh_db)
    runs.append((len(runs) + 1, "nothing pending", rc, out, secs, _revision(fresh_db), _schema(fresh_db)))

    for attempt, what, rc, out, secs, rev, now in runs:
        tail = [l for l in out.splitlines() if l.strip()][-2:]
        log.append("- attempt %d, %s: rc %d after %.1f s; revision row `%s`; schema %s; last output `%s`" % (
            attempt, what, rc, secs, json.dumps(rev),
            "unchanged" if now == base else "+%d -%d" % (len(now - base), len(base - now)),
            " | ".join(tail)[-300:]))
    _summary(log)

    for attempt, what, rc, out, secs, rev, now in runs[:2]:
        assert rc != 0, "attempt %d applied with the lock held:\n%s" % (attempt, out[-1500:])
        assert "lock timeout" in out, "attempt %d failed, but not on the lock:\n%s" % (attempt, out[-1500:])
        assert secs >= 5, "attempt %d failed before lock_timeout could pass (%.1f s)" % (attempt, secs)
        # The file is one transaction: nothing of it may be left, whichever table was held.
        assert now == base, "attempt %d left part of the file: added %s, removed %s" % (
            attempt, sorted(now - base)[:12], sorted(base - now)[:12])
        # What Atlas leaves: a started row with nothing counted as applied and no error text.
        # (Its later writes run inside the file's transaction and are rolled back with it.)
        assert rev is not None and rev["applied"] == 0 and not rev["error"], (
            "attempt %d left revision row %s" % (attempt, json.dumps(rev)))

    _, _, rc, out, _, rev, after = runs[2]
    assert rc == 0, "the retry after the lock was released failed:\n%s" % out[-1500:]
    assert rev is not None and rev["applied"] == rev["total"] and not rev["error"], json.dumps(rev)
    assert not base - after, "the retry removed %s" % sorted(base - after)[:12]
    for t in TABLES:
        for want in ("col %s.label_key" % t, "col %s.label" % t,
                     "idx idx_%s_label_key" % t, "trg %s.trg_label_key_stamp" % t):
            assert want in after, "missing after the retry: %s" % want
    for t in NEW_TABLES:
        assert "tab " + t in after, "missing after the retry: table %s" % t
    for f in NEW_FUNCTIONS:
        assert "fn " + f in after, "missing after the retry: function %s" % f
    if later:
        _, _, rc4, out4, _, rev4, now4 = runs[3]
        assert rc4 == 0, "applying the %d later files failed:\n%s" % (len(later), out4[-1500:])
        replaced = {k: v for k, v in REPLACED_LATER.items() if v[0] in later}
        assert after - now4 == set(replaced), "the later files removed %s; expected only %s" % (
            sorted(after - now4)[:12], sorted(replaced))
        for gone, (_, instead) in replaced.items():
            assert instead in now4, "%s was removed but %s is not there" % (gone, instead)
        assert rev4 == rev, "the later files changed %s's revision row: %s" % (TARGET, json.dumps(rev4))
        after = now4
    _, _, rc5, out5, _, _, now5 = runs[-1]
    assert rc5 == 0 and now5 == after, "a further apply changed something:\n%s" % out5[-1500:]
