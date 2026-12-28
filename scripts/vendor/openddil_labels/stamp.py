"""The stamp, with no default (ADR-0055 sections 1a and 2).

A label is stamped from what the row declares. Nothing is filled in: an absent
dimension is a NoKey, an empty list is a value.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from . import admission
from .admission import VALUE_MALFORMED
from .lk2 import NO_POLICY, NoKey, compile_label, verify_label


@dataclass(frozen=True)
class Stamped:
    label_key: str
    body: dict


def declared_from_row(originator_nation, releasable_to, dims):
    """Copy the declared values into the label mapping. Never fills a value."""
    try:
        if dims is None:
            dims = {}
        if not isinstance(dims, Mapping):
            return NoKey("dims_malformed", None)
        if "nation" in dims:
            return NoKey(admission.DIMENSION_UNDECLARED, "nation")
        rel = list(releasable_to) if isinstance(releasable_to, (list, tuple)) else releasable_to
        out = {"nation": {"author": originator_nation, "release": rel}}
        out.update(dims)
        return out
    except Exception:
        return NoKey(VALUE_MALFORMED, None)


def stamp(declared, policy, *, life):
    """Stamped, or a NoKey. Never raises."""
    try:
        if policy is None:
            return NoKey(NO_POLICY, None)
        if isinstance(declared, NoKey):
            return declared
        decl = policy.declaration
        valid = admission.validate(declared, decl)
        if isinstance(valid, admission.Refused):
            return NoKey(valid.reason, valid.dimension)
        res = compile_label(valid.label, decl, life=life)
        if isinstance(res, NoKey):
            return res
        key, body = res
        if not verify_label(key, body, declaration=decl):
            return NoKey(VALUE_MALFORMED, None)
        return Stamped(key, body)
    except Exception:
        return NoKey(VALUE_MALFORMED, None)
