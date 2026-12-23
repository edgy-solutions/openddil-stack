"""The label policy files, read as the PEP reads them (shared by the label
scripts; not run by itself).

A policy file is JSON, validated by the vendored contracts library. The index is
{"policy_set": {"active": f, "no_body": f, "files": [f, ...]}}, each f a plain
file name beside the index. All of it loads or none of it does. The refusals and
their names are those of `_load_label_policy_set` in openddil-demo
gateway/pep.py. They carry member paths and reason codes, never a value from a
file.

Standard library only.
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys
from typing import NamedTuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent / "vendor"))
from openddil_labels.policy import Policy, PolicyError, policy_from_data  # noqa: E402


class PolicyFileError(Exception):
    """A policy file or index that did not load; str() is the reason."""


class PolicySet(NamedTuple):
    policies: dict   # policy id -> Policy, in index order
    active: str      # the active policy's id
    no_body: str     # the nation-only policy's id
    sha256: dict     # policy id -> sha256 of its file's bytes


def _no_duplicate_keys(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ValueError("duplicate_key")
        out[k] = v
    return out


def _read_json(path: pathlib.Path) -> tuple:
    try:
        raw = path.read_bytes()
    except OSError:
        raise PolicyFileError("file_unreadable") from None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_no_duplicate_keys)
    except UnicodeDecodeError:
        raise PolicyFileError("file_not_utf8") from None
    except ValueError as exc:
        raise PolicyFileError("duplicate_key" if str(exc) == "duplicate_key" else "json_malformed") from None
    return data, hashlib.sha256(raw).hexdigest()


def load_policy_file(path) -> tuple[Policy, str]:
    """(the policy, the sha256 of the bytes it was read from)."""
    data, digest = _read_json(pathlib.Path(path))
    try:
        return policy_from_data(data), digest
    except PolicyError as exc:
        raise PolicyFileError("; ".join(f"{p.member}: {p.reason}" for p in exc.problems)) from None


def _plain_name(x) -> bool:
    return isinstance(x, str) and x not in ("", ".", "..") and not any(c in x for c in "/\\:\0")


def load_policy_set(path) -> PolicySet:
    path = pathlib.Path(path)
    data, _ = _read_json(path)
    idx = data.get("policy_set") if isinstance(data, dict) and len(data) == 1 else None
    if not isinstance(idx, dict) or set(idx) != {"active", "no_body", "files"}:
        raise PolicyFileError("policy_set_malformed")
    files = idx["files"]
    if (not isinstance(files, list) or not files or not all(_plain_name(f) for f in files)
            or len(set(files)) != len(files)):
        raise PolicyFileError("policy_set_files_malformed")
    for role in ("active", "no_body"):
        if not isinstance(idx[role], str) or idx[role] not in files:
            raise PolicyFileError(f"policy_set_{role}_not_in_files")
    by_file = {}
    for i, name in enumerate(files):
        try:
            by_file[name] = load_policy_file(path.parent / name)
        except PolicyFileError as exc:
            raise PolicyFileError(f"policy_set.files[{i}]: {exc}") from None
    policies = {p.policy_id: p for p, _ in by_file.values()}
    if len(policies) != len(files):
        raise PolicyFileError("policy_set_duplicate_policy_id")
    no_body = by_file[idx["no_body"]][0]
    if [d.name for d in no_body.declaration.dimensions] != ["nation"]:
        raise PolicyFileError("policy_set_no_body_not_nation_only")
    return PolicySet(policies, by_file[idx["active"]][0].policy_id, no_body.policy_id,
                     {p.policy_id: d for p, d in by_file.values()})
