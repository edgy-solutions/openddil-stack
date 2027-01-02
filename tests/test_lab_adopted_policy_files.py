"""Three review policy files a lab runs, byte copies, read by the stack's own reader.

The holder-scoped file is the one the lab adopted on 19 December. It carries
`widen_roles` and `holder_widen_roles`; the labels library accepted `widen_roles` from
contracts #74 and accepts `holder_widen_roles` from contracts ee5bd3b. A vendored
library older than ee5bd3b fails this file. The copies sit in tests/policies/lab-adopted/
and are pinned by sha256. Their policy identifiers are the lab's own and stay as written.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
SCRIPTS = TESTS.parent / "scripts"
LAB = TESTS / "policies" / "lab-adopted"
_spec = importlib.util.spec_from_file_location("label_policy_files", SCRIPTS / "label_policy_files.py")
lpf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lpf)

NATION_ONLY = "policy-nation-only.json"
FIRST_DIM = "policy-first-dimension.json"
HOLDER_SCOPED = "policy-first-dimension.holder-scoped.json"

PINS = {
    NATION_ONLY: "b1c59f1ada0cf1980eae821c7de03ebbf6988357fcd1dc32632acddf5e5858c4",
    FIRST_DIM: "d174a1d15425b1e2854320309d40ad5fcd8074059709e94625ead77cbe6bbe44",
    HOLDER_SCOPED: "d021844ac3a40513dda1a7e586f4a240374ea61c3b0b93d4fb80b7b50f5f98d6",
}


def _policy_id(name):
    return json.loads((LAB / name).read_text(encoding="utf-8"))["policy"]["id"]


@pytest.mark.parametrize("name", sorted(PINS))
def test_the_copy_is_pinned_and_loads(name):
    assert hashlib.sha256((LAB / name).read_bytes()).hexdigest() == PINS[name]
    policy, digest = lpf.load_policy_file(LAB / name)
    assert digest == PINS[name]
    assert policy.policy_id == _policy_id(name)


def test_policy_ids_are_those_of_the_files():
    ids = {n: lpf.load_policy_file(LAB / n)[0].policy_id for n in PINS}
    assert ids[NATION_ONLY] == "urn:oid:2.25.116019009156311775364909311110877016344"
    assert ids[FIRST_DIM] == ids[HOLDER_SCOPED] == "urn:oid:2.25.202596141409218652962742680103443204499"


def test_widening_roles_are_not_part_of_the_declaration():
    first, _ = lpf.load_policy_file(LAB / FIRST_DIM)
    scoped, _ = lpf.load_policy_file(LAB / HOLDER_SCOPED)
    assert first.holder_widen_roles != scoped.holder_widen_roles
    assert first.declaration == scoped.declaration
    assert first.policy_id == scoped.policy_id


def test_an_unknown_dimension_member_is_still_refused(tmp_path):
    data = json.loads((LAB / FIRST_DIM).read_text(encoding="utf-8"))
    data["policy"]["dimensions"][0]["surprise"] = 1
    p = tmp_path / "unknown.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(lpf.PolicyFileError, match="member_unknown"):
        lpf.load_policy_file(p)


def test_the_adopted_file_carries_both_role_sets():
    pol, _ = lpf.load_policy_file(LAB / HOLDER_SCOPED)
    assert pol.policy_id == "urn:oid:2.25.202596141409218652962742680103443204499"
    assert dict(pol.widen_roles).get("data_rights_holder") == ("rights-steward",)
    assert not dict(pol.widen_roles).get("nation")
    assert dict(pol.holder_widen_roles).get("data_rights_holder") == ("holder-steward",)
    assert not dict(pol.holder_widen_roles).get("nation")
