"""
scripts/read_schema_revisions.py: the verdicts, the exit codes, the output; then one
database test that applies the tree's migrations with Atlas and reads them back.

The pure tests build TSV fixtures from the real schema/migrations/atlas.sum. No container.

The database test (test_against_a_real_store) starts postgres:15 in a container with no host
port (Atlas and psql reach it through the container), applies schema/migrations with
arigaio/atlas as tests-atlas/ does, and runs the tool's live mode through a stand-in
`kubectl` that maps `exec <pod> -- <cmd>` to `docker exec -i <container> <cmd>`. It needs
docker only (no service, no psql, no port). It starts containers, so it is opt-in: it runs
only when OPENDDIL_TEST_DOCKER=1, which the tests job of schema-checks.yml sets (a skip
there fails the job). Overrides: ATLAS_IMAGE, REVISIONS_TEST_PG_IMAGE, and
REVISIONS_TEST_PG_NAME for the container name (default revisions-test-pg-<pid>).

tests/fixtures/require-cluster.sh is a copy of the chart's scripts/lib/require-cluster.sh
(openddil-helm), the guard the tool runs first. Refresh it from the chart when that changes.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "read_schema_revisions.py"
SUM = ROOT / "schema" / "migrations" / "atlas.sum"
MIGRATIONS = ROOT / "schema" / "migrations"
GUARD = Path(__file__).parent / "fixtures" / "require-cluster.sh"


def _load():
    spec = importlib.util.spec_from_file_location("read_schema_revisions_t", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rsr = _load()
TOTAL, FILES = rsr.parse_sum(SUM.read_text(encoding="utf-8"))
NAMES = sorted(FILES)


def _row(name, hash_=None, type_=2, applied=1, total=1, error=""):
    stem = name[:-4]
    version, desc = stem.split("_", 1)
    return "\t".join([version, desc, str(type_), str(applied), str(total),
                      hash_ if hash_ is not None else FILES[name], error])


def _tsv(tmp_path, lines, header=False):
    p = tmp_path / "revisions.tsv"
    p.write_text(("version\tdescription\ttype\tapplied\ttotal\thash\terror\n" if header else "")
                 + "\n".join(lines) + "\n", encoding="utf-8")
    return p


def _run(tmp_path, lines, *extra):
    import io
    buf = io.StringIO()
    rc = rsr.main(["--from-tsv", str(_tsv(tmp_path, lines)), "--sum", str(SUM), *extra], out=buf)
    return rc, buf.getvalue()


def _verdicts(text):
    return {ln.split("\t")[1].split()[0]: ln.split("\t")[0]
            for ln in text.splitlines() if "\t" in ln and ln.split("\t")[1].endswith(".sql")
            or ("\t" in ln and ".sql " in ln)}


# --- verdicts ----------------------------------------------------------------

def test_all_match(tmp_path):
    rc, out = _run(tmp_path, [_row(n) for n in NAMES])
    assert rc == 0
    assert "SCHEMA-REVISIONS: MATCH (%d files)" % len(NAMES) in out
    assert "atlas.sum total: h1:" + TOTAL in out


def test_one_case_per_verdict(tmp_path):
    a, b, c, d, e = NAMES[:5]
    lines = [
        _row(a),                                               # MATCH
        _row(b, hash_="AAAA"),                                 # HASH-DIFFERS
        _row(c, applied=1, total=3),                           # PARTIAL (applied < total)
        _row(d, error="syntax error"),                         # PARTIAL (error)
        "29990101000000\tnot_here\t2\t1\t1\tZZZZ\t",           # NOT-IN-TREE
        "20200101000000\tbase\t1\t0\t0\tQQQQ\t",              # BASELINE
    ]
    rc, out = _run(tmp_path, lines)
    assert rc == 1
    v = _verdicts(out)
    assert v[a] == "MATCH" and v[b] == "HASH-DIFFERS" and v[c] == "PARTIAL" and v[d] == "PARTIAL"
    assert v["29990101000000_not_here.sql"] == "NOT-IN-TREE"
    assert v["20200101000000_base.sql"] == "BASELINE"
    assert v[e] == "NOT-APPLIED"  # a tree file with no row
    assert "SCHEMA-REVISIONS: DIFFERS (" in out
    assert "HASH-DIFFERS=1" in out and "PARTIAL=2" in out and "NOT-IN-TREE=1" in out


def test_baseline_is_not_compared_and_does_not_fail(tmp_path):
    lines = [_row(NAMES[0], hash_="junk", type_=1)] + [_row(n) for n in NAMES[1:]]
    rc, out = _run(tmp_path, lines)
    assert rc == 0
    assert "BASELINE\t" + NAMES[0] in out
    assert "MATCH (%d files)" % (len(NAMES) - 1) in out


def test_baseline_row_as_atlas_writes_it_has_an_empty_hash(tmp_path):
    v = NAMES[0].split("_")[0]
    rc, out = _run(tmp_path, [v + "\t\t1\t0\t0\t\t"])
    assert "\nBASELINE\t" in out


def test_partial_wins_over_hash_differs(tmp_path):
    rc, out = _run(tmp_path, [_row(NAMES[0], hash_="AAAA", applied=0, total=2)])
    assert _verdicts(out)[NAMES[0]] == "PARTIAL"


def test_hash_is_compared_without_the_h1_prefix(tmp_path):
    # a row holding "h1:..." is not equal to the tree's value
    rc, out = _run(tmp_path, [_row(NAMES[0], hash_="h1:" + FILES[NAMES[0]])])
    assert _verdicts(out)[NAMES[0]] == "HASH-DIFFERS"


def test_header_line_is_skipped(tmp_path):
    p = _tsv(tmp_path, [_row(n) for n in NAMES], header=True)
    assert rsr.main(["--from-tsv", str(p), "--sum", str(SUM)], out=open(os.devnull, "w")) == 0


def test_json_is_sorted_with_indent_2(tmp_path):
    j = tmp_path / "out.json"
    rc, _ = _run(tmp_path, [_row(NAMES[0], hash_="AAAA")], "--json", str(j))
    text = j.read_text(encoding="utf-8")
    doc = json.loads(text)
    assert set(doc) == {"sum_sha256", "sum_total", "rows", "counts", "verdict"}
    assert text == json.dumps(doc, indent=2, sort_keys=True) + "\n"
    assert doc["sum_total"] == "h1:" + TOTAL and len(doc["sum_sha256"]) == 64
    assert doc["counts"]["HASH-DIFFERS"] == 1 and doc["verdict"].startswith("SCHEMA-REVISIONS: DIFFERS")


# --- bad input -----------------------------------------------------------------

@pytest.mark.parametrize("bad", [
    "20260101000000\tx\t2\t1\t1\thash",                 # six columns
    "20260101000000\tx\ttwo\t1\t1\thash\t",             # type not an integer
    "20260101000000\tx\t2\t1\t1\t\t",                   # empty hash
])
def test_bad_tsv_is_exit_2(tmp_path, bad, capsys):
    rc, _ = _run(tmp_path, [bad])
    assert rc == 2
    assert "BAD INPUT" in capsys.readouterr().err


def test_bad_sum_is_exit_2(tmp_path):
    s = tmp_path / "atlas.sum"
    s.write_text("not a sum\n", encoding="utf-8")
    p = _tsv(tmp_path, [_row(NAMES[0])])
    assert rsr.main(["--from-tsv", str(p), "--sum", str(s)]) == 2
    assert rsr.main(["--from-tsv", str(p), "--sum", str(tmp_path / "missing")]) == 2
    assert rsr.main(["--from-tsv", str(tmp_path / "missing"), "--sum", str(SUM)]) == 2


def test_mode_mixups_are_exit_2(tmp_path):
    p = _tsv(tmp_path, [_row(NAMES[0])])
    assert rsr.main(["--sum", str(SUM)]) == 2                                   # neither mode
    assert rsr.main(["--sum", str(SUM), "--helm-dir", str(tmp_path)]) == 2      # half a live mode
    assert rsr.main(["--sum", str(SUM), "--from-tsv", str(p), "--pod", "x"]) == 2


# --- live mode with a faked runner -----------------------------------------------

def _cp(stdout="", rc=0, stderr=""):
    return subprocess.CompletedProcess([], rc, stdout, stderr)


def _helm(tmp_path):
    g = tmp_path / "helm" / "scripts" / "lib"
    g.mkdir(parents=True)
    (g / "require-cluster.sh").write_text("echo 'cluster: ctx-a (asserted)'\n", encoding="utf-8")
    return tmp_path / "helm"


LIVE = ["--sum", str(SUM), "--context", "ctx-a", "-n", "ns-a", "--pod", "pod-0"]


def test_live_runs_guard_first_then_one_read_only_exec(tmp_path):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        if argv[0] == "bash":
            return _cp("cluster: ctx-a (asserted)\n")
        return _cp("\n".join(_row(n) for n in NAMES) + "\n")
    import io
    rc = rsr.main(["--helm-dir", str(_helm(tmp_path))] + LIVE, run=run, out=io.StringIO())
    assert rc == 0 and calls[0][0] == "bash" and len(calls) == 2
    k = calls[1]
    assert k[:9] == ["kubectl", "--context", "ctx-a", "-n", "ns-a", "exec", "pod-0", "--", "psql"]
    cs = [k[i + 1] for i, a in enumerate(k) if a == "-c"]
    assert cs[0] == "START TRANSACTION READ ONLY" and cs[-1] == "COMMIT" and len(cs) == 3
    assert cs[1].lstrip().startswith("SELECT")


def test_live_guard_refusal_is_78_and_nothing_runs(tmp_path):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return _cp("", 78, "REFUSING TO RUN\n")
    assert rsr.main(["--helm-dir", str(_helm(tmp_path))] + LIVE, run=run) == 78
    assert len(calls) == 1


def test_live_context_not_the_asserted_one_is_exit_2(tmp_path):
    def run(argv, **kw):
        return _cp("cluster: ctx-b (asserted)\n")
    assert rsr.main(["--helm-dir", str(_helm(tmp_path))] + LIVE, run=run) == 2


def test_live_psql_failure_is_exit_2(tmp_path):
    def run(argv, **kw):
        return _cp("cluster: ctx-a (asserted)\n") if argv[0] == "bash" else _cp("", 1, "no relation")
    assert rsr.main(["--helm-dir", str(_helm(tmp_path))] + LIVE, run=run) == 2


# --- the database test ------------------------------------------------------------

PG = os.environ.get("REVISIONS_TEST_PG_NAME", "revisions-test-pg-%d" % os.getpid())
PG_IMAGE = os.environ.get("REVISIONS_TEST_PG_IMAGE", "postgres:15")
ATLAS_IMAGE = os.environ.get("ATLAS_IMAGE", "arigaio/atlas:0.32.0")
STAND_IN = """#!/bin/sh
# kubectl stand-in: answers the guard's `config current-context`, maps
# `exec <pod> -- <cmd...>` to `docker exec -i <container> <cmd...>`. Nothing else.
if [ "$1" = "config" ] && [ "$2" = "current-context" ]; then echo test-ctx; exit 0; fi
while [ $# -gt 0 ] && [ "$1" != "exec" ]; do shift; done
[ "$1" = "exec" ] || { echo "stand-in kubectl: unsupported" >&2; exit 2; }
shift 2
[ "$1" = "--" ] && shift
exec docker exec -i %s "$@"
""" % PG


def _docker(*args, timeout=300, check=True):
    p = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
    if check:
        assert p.returncode == 0, "docker %s: %s" % (args[0], p.stderr.strip()[-400:])
    return p


def _psql(*sql, db="openddil"):
    cmd = ["exec", "-i", PG, "psql", "-q", "-U", "openddil", "-d", db, "-v", "ON_ERROR_STOP=1",
           "-tA", "-F", "\t"]
    for s in sql:
        cmd += ["-c", s]
    return _docker(*cmd, timeout=60).stdout


def _atlas(*args, mount=None, ro=False):
    cmd = ["run", "--rm", "--network", "container:" + PG, "-u", "%d:%d" % (os.getuid(), os.getgid())]
    if mount:
        cmd += ["-v", "%s:/migrations%s" % (mount, ":ro" if ro else "")]
    return _docker(*cmd, ATLAS_IMAGE, *args, timeout=300)


@pytest.mark.skipif(os.environ.get("OPENDDIL_TEST_DOCKER") != "1" or shutil.which("docker") is None,
                    reason="starts containers: set OPENDDIL_TEST_DOCKER=1 (needs docker)")
def test_against_a_real_store(tmp_path):
    _docker("rm", "-f", "-v", PG, check=False)
    try:
        _docker("run", "-d", "--name", PG, "-e", "POSTGRES_USER=openddil", "-e", "POSTGRES_PASSWORD=pw",
                "-e", "POSTGRES_DB=openddil", PG_IMAGE)
        for _ in range(60):  # the image restarts the server once after init
            if _docker("exec", PG, "psql", "-U", "openddil", "-d", "openddil", "-tA", "-c", "select 1",
                       check=False).returncode == 0:
                break
            time.sleep(1)
        else:
            pytest.fail("postgres did not come up")
        time.sleep(2)
        url = "postgres://openddil:pw@127.0.0.1:5432/%s?sslmode=disable"
        base = ["migrate", "apply", "--dir", "file:///migrations", "--tx-mode", "none", "--url"]
        # a baselined store: the last file is taken as the baseline, nothing is applied after it
        _psql("CREATE DATABASE bl")
        _atlas(*base, url % "bl", "--baseline", NAMES[-1].split("_")[0], mount=str(MIGRATIONS), ro=True)
        _atlas(*base, url % "openddil", mount=str(MIGRATIONS), ro=True)

        # the hash column is the atlas.sum value without "h1:", for every file
        got = {f"{v}_{d}.sql": h for v, d, h in
               (ln.split("\t") for ln in _psql("SELECT version, description, hash FROM "
                                              "atlas_schema_revisions.atlas_schema_revisions").splitlines())}
        assert got == FILES

        # stand-in kubectl first on PATH; the guard is the chart's, asked for a named context
        bindir = tmp_path / "bin"
        bindir.mkdir()
        k = bindir / "kubectl"
        k.write_text(STAND_IN, encoding="utf-8")
        k.chmod(k.stat().st_mode | stat.S_IXUSR)
        helm = tmp_path / "helm"
        (helm / "scripts" / "lib").mkdir(parents=True)
        shutil.copy(GUARD, helm / "scripts" / "lib" / "require-cluster.sh")
        env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ["PATH"],
                   OPENDDIL_EXPECT_CONTEXT="test-ctx")
        live = ["python3", str(SCRIPT), "--helm-dir", str(helm), "--context", "test-ctx", "-n", "ns",
                "--pod", "store-0", "--sum", str(SUM)]

        p = subprocess.run(live, capture_output=True, text=True, env=env, timeout=120)
        assert p.returncode == 0, p.stdout[-800:] + p.stderr[-800:]
        assert "SCHEMA-REVISIONS: MATCH (%d files)" % len(NAMES) in p.stdout

        # the guard is live: a context the stand-in does not answer as is refused
        bad = subprocess.run(live, capture_output=True, text=True, timeout=120,
                             env=dict(env, OPENDDIL_EXPECT_CONTEXT="some-other-ctx"))
        assert bad.returncode == 78

        # the baselined store: one row of type 1, listed BASELINE and not compared; the tree's
        # other files have no row
        assert _psql("SELECT type FROM atlas_schema_revisions.atlas_schema_revisions",
                     db="bl").split() == [str(rsr.BASELINE_TYPE)]
        pb = subprocess.run(live + ["--db", "bl"], capture_output=True, text=True, env=env, timeout=120)
        assert pb.returncode == 1, pb.stdout[-800:] + pb.stderr[-800:]
        assert "\nBASELINE\t" + NAMES[-1] in pb.stdout
        assert "NOT-APPLIED=%d" % (len(NAMES) - 1) in pb.stdout

        # the store's rows, saved as a reader would save them
        tsv = tmp_path / "revisions.tsv"
        tsv.write_text(_psql(*rsr.TXN), encoding="utf-8")

        # edit one migration in a copy of the tree, rehash, read the same rows against it
        tree = tmp_path / "tree"
        shutil.copytree(MIGRATIONS, tree)
        edited = NAMES[5]
        with open(tree / edited, "a", encoding="utf-8") as f:
            f.write("\n-- edited after the store applied it\n")
        _atlas("migrate", "hash", "--dir", "file:///migrations", mount=str(tree))
        assert (tree / "atlas.sum").read_text() != SUM.read_text()
        q = subprocess.run(["python3", str(SCRIPT), "--from-tsv", str(tsv), "--sum", str(tree / "atlas.sum")],
                           capture_output=True, text=True, timeout=60)
        assert q.returncode == 1, q.stdout[-800:]
        v = _verdicts(q.stdout)
        # atlas.sum hashes chain: a file's line covers the files before it, so an edit moves the
        # edited file's hash and every later one. Files before it still MATCH.
        i = NAMES.index(edited)
        assert {n for n in NAMES if v[n] == "MATCH"} == set(NAMES[:i])
        assert {n for n in NAMES if v[n] == "HASH-DIFFERS"} == set(NAMES[i:])
        assert "SCHEMA-REVISIONS: DIFFERS (%d: HASH-DIFFERS=%d)" % (len(NAMES) - i, len(NAMES) - i) in q.stdout
    finally:
        _docker("rm", "-f", "-v", PG, check=False)
