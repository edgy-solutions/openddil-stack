"""scripts/label_policy_files.py: the refusals the PEP has, and the vendored library's pins."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import shutil
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
SCRIPTS = TESTS.parent / "scripts"
POLICIES = TESTS / "policies"
_spec = importlib.util.spec_from_file_location("label_policy_files", SCRIPTS / "label_policy_files.py")
lpf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lpf)

OLD = "urn:oid:1.3.6.1.4.1.32473.1"
NEW = "urn:oid:1.3.6.1.4.1.32473.2"


def test_vendored_files_match_source_md_and_the_set_is_the_listed_set():
    text = (SCRIPTS / "vendor" / "SOURCE.md").read_text(encoding="utf-8")
    listed = dict(re.findall(r"^- (\S+\.py) ([0-9a-f]{64})$", text, re.M))
    vendor = SCRIPTS / "vendor" / "openddil_labels"
    assert listed and sorted(p.name for p in vendor.glob("*.py")) == sorted(listed)
    for name, digest in listed.items():
        assert hashlib.sha256((vendor / name).read_bytes()).hexdigest() == digest, name


def test_the_set_loads():
    s = lpf.load_policy_set(POLICIES / "index.json")
    assert (list(s.policies), s.active, s.no_body) == ([OLD, NEW], NEW, OLD)
    raw = (POLICIES / "policy-nation-only.json").read_bytes()
    assert s.sha256[OLD] == hashlib.sha256(raw).hexdigest()


N, F = "policy-nation-only.json", "policy-first-dimension.json"


@pytest.mark.parametrize("index,reason", [
    ({"active": N, "no_body": N}, "policy_set_malformed"),
    ({"active": N, "no_body": N, "files": [N], "x": 1}, "policy_set_malformed"),
    ({"active": N, "no_body": N, "files": []}, "policy_set_files_malformed"),
    ({"active": N, "no_body": N, "files": [N, N]}, "policy_set_files_malformed"),
    ({"active": N, "no_body": N, "files": [N, "../" + F]}, "policy_set_files_malformed"),
    ({"active": N, "no_body": N, "files": [N, "d\\" + F]}, "policy_set_files_malformed"),
    ({"active": F, "no_body": N, "files": [N]}, "policy_set_active_not_in_files"),
    ({"active": N, "no_body": F, "files": [N]}, "policy_set_no_body_not_in_files"),
    ({"active": N, "no_body": N, "files": [N, "absent.json"]}, "policy_set.files[1]: file_unreadable"),
    ({"active": N, "no_body": N, "files": [N, "copy.json"]}, "policy_set_duplicate_policy_id"),
    ({"active": F, "no_body": F, "files": [N, F]}, "policy_set_no_body_not_nation_only"),
])
def test_each_index_refusal(tmp_path, index, reason):
    for f in (N, F):
        shutil.copy(POLICIES / f, tmp_path / f)
    shutil.copy(POLICIES / N, tmp_path / "copy.json")
    (tmp_path / "index.json").write_text(json.dumps({"policy_set": index}), encoding="utf-8")
    with pytest.raises(lpf.PolicyFileError) as exc:
        lpf.load_policy_set(tmp_path / "index.json")
    assert str(exc.value) == reason


@pytest.mark.parametrize("raw,reason", [
    (b"{", "json_malformed"), (b"\xff", "file_not_utf8"), (b'{"policy": 1, "policy": 2}', "duplicate_key"),
])
def test_each_file_refusal_names_no_value(tmp_path, raw, reason):
    (tmp_path / "p.json").write_bytes(raw)
    with pytest.raises(lpf.PolicyFileError) as exc:
        lpf.load_policy_file(tmp_path / "p.json")
    assert str(exc.value) == reason
