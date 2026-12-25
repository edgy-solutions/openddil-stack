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


def _unlisted(folder: Path, listed) -> list:
    """Every entry under `folder` that SOURCE.md does not list, whatever its
    kind: a file of any type, a folder, a link. A listed name passes only as
    a file that is not a link. One exception, because an ordinary test run
    makes it: the interpreter's cache folder, holding nothing but compiled
    files of listed modules."""
    out = []
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder).as_posix()
        parts = rel.split("/")
        if (len(parts) == 1 and rel in listed and p.is_file()
                and not p.is_symlink()):
            continue
        if parts[0] == "__pycache__" and not p.is_symlink():
            if len(parts) == 1 and p.is_dir():
                continue
            if (len(parts) == 2 and p.is_file() and parts[1].endswith(".pyc")
                    and parts[1].split(".", 1)[0] + ".py" in listed):
                continue
        out.append(rel)
    return out


def test_vendored_files_match_source_md_and_the_set_is_the_listed_set():
    text = (SCRIPTS / "vendor" / "SOURCE.md").read_text(encoding="utf-8")
    listed = dict(re.findall(r"^- (\S+\.py) ([0-9a-f]{64})$", text, re.M))
    vendor = SCRIPTS / "vendor" / "openddil_labels"
    assert listed and sorted(p.name for p in vendor.glob("*.py")) == sorted(listed)
    assert _unlisted(vendor, listed) == []
    for name, digest in listed.items():
        assert hashlib.sha256((vendor / name).read_bytes()).hexdigest() == digest, name


def _file(rel):
    def make(d):
        (d / rel).parent.mkdir(parents=True, exist_ok=True)
        (d / rel).write_bytes(b"")
    return make


def _folder(rel):
    return lambda d: (d / rel).mkdir(parents=True)


def _folder_in_place_of(rel):
    def make(d):
        (d / rel).unlink()
        (d / rel).mkdir()
    return make


def _link(rel, target):
    return lambda d: (d / rel).symlink_to(d / target)


def _link_in_place_of(rel):
    def make(d):
        elsewhere = d.parent / "same-bytes"
        elsewhere.write_bytes((d / rel).read_bytes())
        (d / rel).unlink()
        (d / rel).symlink_to(elsewhere)
    return make


def _cache_link(d):
    elsewhere = d.parent / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "policy.cpython-311.pyc").write_bytes(b"")
    (d / "__pycache__").symlink_to(elsewhere)


UNLISTED_CASES = {
    "nothing added": (lambda d: None, []),
    "a text file": (_file("notes.txt"), ["notes.txt"]),
    "a module the note does not list": (_file("extra.py"), ["extra.py"]),
    "a compiled file beside the sources": (_file("policy.pyc"), ["policy.pyc"]),
    "a compiled file of no listed module, beside the sources": (_file("extra.pyc"), ["extra.pyc"]),
    "a shared object": (_file("fast.so"), ["fast.so"]),
    "a hidden file": (_file(".hidden"), [".hidden"]),
    "a data folder": (_file("vectors/chain.json"), ["vectors", "vectors/chain.json"]),
    "a package in a subfolder": (_file("sub/__init__.py"), ["sub", "sub/__init__.py"]),
    "a listed name in a subfolder": (_file("sub/policy.py"), ["sub", "sub/policy.py"]),
    "an empty folder": (_folder("empty"), ["empty"]),
    "a folder in place of a listed file": (_folder_in_place_of("policy.py"), ["policy.py"]),
    "a link to a listed file": (_link("link.py", "policy.py"), ["link.py"]),
    "a listed name as a link to the same bytes": (
        _link_in_place_of("policy.py"), ["policy.py"]),
    "the cache of a listed module": (_file("__pycache__/policy.cpython-311.pyc"), []),
    "the optimised cache of a listed module": (_file("__pycache__/__init__.cpython-312.opt-1.pyc"), []),
    "an empty cache folder": (_folder("__pycache__"), []),
    "the cache of a module the note does not list": (
        _file("__pycache__/extra.cpython-311.pyc"), ["__pycache__/extra.cpython-311.pyc"]),
    "a text file in the cache folder": (_file("__pycache__/notes.txt"), ["__pycache__/notes.txt"]),
    "a source file in the cache folder": (_file("__pycache__/policy.py"), ["__pycache__/policy.py"]),
    "a folder in the cache folder": (
        _file("__pycache__/sub/policy.cpython-311.pyc"),
        ["__pycache__/sub", "__pycache__/sub/policy.cpython-311.pyc"]),
    "a folder named as the cache file of a listed module": (
        _file("__pycache__/policy.cpython-311.pyc/inner"),
        ["__pycache__/policy.cpython-311.pyc", "__pycache__/policy.cpython-311.pyc/inner"]),
    "a file named as the cache folder": (_file("__pycache__"), ["__pycache__"]),
    "a link named as the cache folder": (_cache_link, ["__pycache__"]),
}


@pytest.mark.parametrize("case", sorted(UNLISTED_CASES))
def test_any_entry_the_note_does_not_list_is_found_whatever_its_kind(tmp_path, case):
    make, expected = UNLISTED_CASES[case]
    listed = {"__init__.py": "", "policy.py": ""}
    folder = tmp_path / "openddil_labels"
    folder.mkdir()
    for name in listed:
        (folder / name).write_bytes(b"")
    make(folder)
    assert _unlisted(folder, listed) == expected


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
