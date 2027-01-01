"""scripts/retest_reads.py against four real Postgres stores, through a stand-in kubectl.

SKIPPED UNLESS RETEST_MIGRATIONS_DIR IS SET. This file is outside tests/ on purpose:
the "Run tests (no skips allowed)" step of schema-checks.yml runs `pytest tests/` and fails on
any skip, so a test that skips without its inputs must not be collected there. Nothing runs
this in CI. Run it by hand, under the lab lock because it starts containers:

    RETEST_MIGRATIONS_DIR=<tree>/schema/migrations RETEST_HELM_DIR=<chart checkout> \\
        flock -w 14400 -E 75 /srv/openddil/test.lock pytest tests-retest/ -v

RETEST_HELM_DIR is a chart checkout whose scripts/check-releasability-completeness.sh prints the
`held by reason:` and `HELD-ROWS:` lines (the held-rows gate). Only scripts/lib/require-cluster.sh
and that gate are copied from it.

What it does: four postgres:15 containers l03rt-pg-<tier> (fresh volumes, no published port),
every migration applied with the chart's Atlas image, a stand-in `kubectl` first on PATH that
maps `exec <pod> -- <cmd>` to `docker exec -i l03rt-pg-<tier> <cmd>`, answers `config
current-context` and the gate's pep Deployment reads, and refuses every other verb. The script
runs `before`, the rows a passing retest leaves are inserted, `after` must PASS, one held row
at edge-01 is added, and `after` must FAIL naming `A-held edge-01`. Containers are removed with
`docker rm -f -v`, volumes with them.

Fixtures use invented values only.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "retest_reads.py"
MIGRATIONS = os.environ.get("RETEST_MIGRATIONS_DIR")
HELM = os.environ.get("RETEST_HELM_DIR")

pytestmark = pytest.mark.skipif(
    not (MIGRATIONS and HELM),
    reason="RETEST_MIGRATIONS_DIR and RETEST_HELM_DIR are not set: this test starts containers "
           "and runs only by hand under the lab lock (see the module docstring)",
)

TIERS = ("edge-01", "edge-02", "region-east", "hq")
IMAGE = "postgres:15"
ATLAS = os.environ.get("RETEST_ATLAS_IMAGE", "arigaio/atlas:0.32.0")
CONTEXT = "l03rt-context"
ASSET = "dis:2:1:1011"
APPROVER = "acct-approver"
EV = "11111111-1111-4111-8111-111111111111"
EP = "22222222-2222-4222-8222-222222222222"
PW = "l03rt-throwaway"

STAND_IN = r'''#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
while a and a[0] in ("--context", "-n", "--namespace"):
    a = a[2:]
def tier_of(pod):
    if pod == "openddil-postgres-hq-0":
        return "hq"
    if pod.startswith("openddil-tier-pg-") and pod.endswith("-0"):
        return pod[len("openddil-tier-pg-"):-2]
    sys.exit("stand-in kubectl: unknown pod " + pod)
if a[:2] == ["config", "current-context"]:
    print(os.environ["OPENDDIL_EXPECT_CONTEXT"]); sys.exit(0)
if a and a[0] == "exec":
    rest = a[1:]
    i = 0
    while rest[i] in ("-n", "--namespace"):
        rest = rest[:i] + rest[i + 2:]
    pod = rest[0]
    if rest[1] != "--":
        sys.exit("stand-in kubectl: unexpected exec form")
    os.execvp("docker", ["docker", "exec", "-i", "l03rt-pg-" + tier_of(pod)] + rest[2:])
if a and a[0] == "get":
    spec = next((x for x in a if x.startswith("jsonpath=")), "")
    if spec:
        if "containers[*].name" in spec:
            print("pep")
        elif 'OPENDDIL_LABEL_KEY_FILTER")].name' in spec:
            print("OPENDDIL_LABEL_KEY_FILTER")
        elif spec.endswith('OPENDDIL_LABEL_KEY_FILTER")].value}'):
            print("true")
        sys.exit(0)
    if a[1] == "pods":
        print("\n".join("pod/openddil-tier-pg-%s-0" % t for t in ("edge-01", "edge-02", "region-east")))
        print("pod/openddil-postgres-hq-0"); sys.exit(0)
    if a[1] == "deploy":
        print("deployment.apps/openddil-pep"); sys.exit(0)
sys.exit("stand-in kubectl refuses: " + " ".join(a[:2]))
'''


def cname(t):
    return f"l03rt-pg-{t}"


def user(t):
    return "postgres" if t == "hq" else "openddil"


def sh(*cmd, timeout=240, check=True, **kw):
    p = subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout, **kw)
    if check and p.returncode != 0:
        raise AssertionError(f"{cmd[:3]} failed: {(p.stdout + p.stderr)[-600:]}")
    return p


def psql(t, sql, check=True):
    return sh("docker", "exec", "-i", cname(t), "psql", "-q", "-U", user(t), "-d", "openddil",
              "-v", "ON_ERROR_STOP=1", "-tA", "-c", sql, check=check)


def teardown():
    names = sh("docker", "ps", "-a", "--filter", "name=l03rt-", "--format", "{{.Names}}").stdout.split()
    if names:
        sh("docker", "rm", "-f", "-v", *names, check=False)


@pytest.fixture(scope="module")
def stores():
    teardown()
    try:
        for t in TIERS:
            sh("docker", "run", "-d", "--name", cname(t), "-e", f"POSTGRES_USER={user(t)}",
               "-e", f"POSTGRES_PASSWORD={PW}", "-e", "POSTGRES_DB=openddil", IMAGE)
        for t in TIERS:
            for _ in range(90):
                if sh("docker", "exec", cname(t), "pg_isready", "-U", user(t), "-d", "openddil",
                      check=False).returncode == 0 and \
                        psql(t, "SELECT 1", check=False).returncode == 0:
                    break
                time.sleep(1)
            else:
                raise AssertionError(f"{cname(t)} did not come up")
            url = f"postgres://{user(t)}:{PW}@localhost:5432/openddil?sslmode=disable"
            sh("docker", "run", "--rm", "--name", f"l03rt-atlas-{t}", "--network",
               f"container:{cname(t)}", "-v", f"{Path(MIGRATIONS).resolve()}:/migrations:ro",
               ATLAS, "migrate", "apply", "--dir", "file:///migrations", "--tx-mode", "none",
               "--url", url, timeout=600)
        yield
    finally:
        teardown()


@pytest.fixture(scope="module")
def rig(tmp_path_factory, stores):
    base = tmp_path_factory.mktemp("rig")
    bindir = base / "bin"
    bindir.mkdir()
    (bindir / "kubectl").write_text(STAND_IN)
    (bindir / "kubectl").chmod(0o755)
    helm = base / "helm"
    (helm / "scripts" / "lib").mkdir(parents=True)
    shutil.copy(Path(HELM) / "scripts" / "lib" / "require-cluster.sh", helm / "scripts" / "lib")
    shutil.copy(Path(HELM) / "scripts" / "check-releasability-completeness.sh", helm / "scripts")
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}", OPENDDIL_EXPECT_CONTEXT=CONTEXT)
    return base, helm, env


def run(rig, mode, *extra):
    base, helm, env = rig
    cmd = [sys.executable, "-I", str(SCRIPT), mode, "--helm-dir", str(helm), "--context", CONTEXT,
           "-n", "l03rt", "--asset", ASSET]
    if mode == "before":
        cmd += ["--out", str(base / "B.json")]
    else:
        cmd += ["--before", str(base / "B.json"), "--approver", APPROVER, "--out", str(base / "A.json")]
    p = subprocess.run(cmd + list(extra), capture_output=True, text=True, timeout=1200, env=env)
    return p.returncode, p.stdout, p.stderr


DECL = ("INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, "
        "declared_by, declared_at, source, edge_id, region_id, owning_tier, dims) VALUES "
        f"('{ASSET}', 'unit-1', 'ATL', '{{ATL}}', 'declarer', now() - interval '1 day', 'declare', "
        "'edge-02', 'region-east', 'edge-02', '{\"data_rights_holder\": []}');")
BODY = ('{"policy": "p1", "v": 1, "dims": {"data_rights_holder": [], '
        '"nation": {"release": ["ATL"], "rollup": true}}}')


def seed_before(stores):
    for t in TIERS:
        psql(t, DECL)
    psql("hq", "INSERT INTO egress_delivered_events (route, event_id, outcome, http_status, case_id, "
               "topic, partition, kafka_offset, first_recorded_at, recorded_at, episode_id, asset_id) "
               f"VALUES ('r', 'old-event', 'delivered', 200, 'old-event', 't', 0, 1, "
               f"now() - interval '2 days', now() - interval '2 days', 'old-ep', '{ASSET}');")
    psql("region-east",
         "SET session_replication_role = replica; INSERT INTO region_fleet_summary (region_id, "
         "releasability_class, nominal, asset_count, observed_at, label_key, label) VALUES "
         f"('region-east', 'lk2:{'a' * 64}', 2, 2, now() - interval '1 hour', 'lk2:{'a' * 64}', "
         f"'{BODY}');")


def seed_after(stores):
    psql("hq", "INSERT INTO egress_delivered_events (route, event_id, outcome, http_status, case_id, "
               "topic, partition, kafka_offset, first_recorded_at, recorded_at, episode_id, asset_id) "
               f"VALUES ('r', '{EV}', 'delivered', 200, '{EV}', 't', 0, 2, now(), now(), '{EP}', '{ASSET}');")
    psql("hq", "INSERT INTO intake_records (kind, key, owning_tier, body, body_sha256, decision, "
               "decided_at) VALUES ('k', 'key-1', 'hq', '{}', 'sha', "
               f"'{{\"allowed\": true, \"approvers\": [\"{APPROVER}\"], \"on_behalf_of\": null}}', now());")
    for t in ("edge-02", "region-east", "hq"):
        label = "" if t != "edge-02" else f", 'lk2:{'b' * 64}', '{BODY}'"
        cols = "" if t != "edge-02" else ", label_key, label"
        psql(t, "SET session_replication_role = replica; INSERT INTO failure_episodes (episode_id, "
                "detected_at, asset_id, cleared_at, cleared_by, originator_nation, releasable_to, "
                f"body_sha256, edge_id{cols}) VALUES ('{EP}', timestamptz '2027-01-01 09:55:00+00', "
                f"'{ASSET}', timestamptz '2027-01-01 10:05:00+00', '{APPROVER}', 'ATL', '{{ATL}}', "
                f"'sha', 'edge-02'{label});")
    psql("region-east", "SET session_replication_role = replica; UPDATE region_fleet_summary SET nominal = 3, asset_count = 3, "
                        "observed_at = now() + interval '1 minute' WHERE region_id = 'region-east';")


def test_before_after_pass_then_a_held_row_at_edge_01_fails(rig, stores):
    seed_before(stores)
    rc, out, err = run(rig, "before")
    assert rc == 0, out + err
    assert "RETEST-BEFORE: PASS" in out
    for cid in ("B-open", "B-base", "B-held", "B-refused", "B-holder", "B-rollup"):
        assert cid in out
    assert "UNREAD" not in out.replace("UNREAD (no verdict)", "").split("RETEST-BEFORE")[0], out

    seed_after(stores)
    rc, out, err = run(rig, "after")
    assert rc == 0, out + err
    assert "RETEST-AFTER: PASS" in out
    assert EV in out

    psql("edge-01", "SET session_replication_role = replica; INSERT INTO asset_declaration "
                    "(asset_id, unit, originator_nation, releasable_to, declared_by, declared_at, "
                    "source, edge_id, owning_tier, label_key) VALUES ('dis:2:1:9999', 'u', 'ATL', "
                    "'{ATL}', 'd', now(), 'declare', 'edge-01', 'edge-01', 'refused:hold_test');")
    rc, out, err = run(rig, "after")
    assert rc == 1, out + err
    assert "RETEST-AFTER: FAIL (A-held edge-01)" in out
    assert "hold_test" in out
    d = json.loads((rig[0] / "A.json").read_text())
    assert [c["id"] + " " + c["tier"] for c in d["checks"] if c["verdict"] == "FAIL"] == ["A-held edge-01"]
