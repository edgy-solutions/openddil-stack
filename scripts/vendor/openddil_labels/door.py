"""The check a declaration door runs on an asset's dims (ADR-0055).

Admission of the declared dims against the held policies, and the widening
rule: a change that can widen an audience needs a role the policy names for
that dimension. Never raises, and no refusal carries a value.
"""

import datetime
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction

from .admission import DIMENSION_MISSING, DIMENSION_UNDECLARED, VALUE_OUT_OF_VOCABULARY
from .model import EXCLUSIONARY, HIERARCHICAL, RESTRICTIVE, normalise_name
from .policy import _AT_RE

DIMS_MALFORMED = "dims_malformed"
ROLE_NOT_NAMED_FOR_DIMENSION = "role_not_named_for_dimension"


@dataclass(frozen=True)
class DoorRefused:
    reason: str
    dimension: "str | None"


@dataclass(frozen=True)
class DoorAccepted:
    declared_under: str
    dims: dict
    widened: "tuple[str, ...]"


def _time_of(policy):
    m = _AT_RE.fullmatch(policy.declared_at)
    base = datetime.datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    return (base, Fraction("0" + (m.group(2) or ".0")))


def _newest(policies):
    """The policy with the latest declared_at (a time, not text); ties by policy id."""
    best = None
    for p in policies:
        k = (_time_of(p), p.policy_id)
        if best is None or k > best[0]:
            best = (k, p)
    return None if best is None else best[1]


def _is_list_of_str(x):
    return isinstance(x, list) and all(isinstance(v, str) for v in x) and len(set(x)) == len(x)


def _declaring(held, name):
    return _newest(p for p in held.values() if p.declaration.get(name) is not None)


def _widens(type_, in_new, new, in_old, old):
    """Whether old to new can widen the audience of a dimension of this type."""
    if type_ == HIERARCHICAL:
        return not in_new or not in_old or not isinstance(old, str) or new != old
    if in_old and not _is_list_of_str(old):
        return True
    if type_ in (RESTRICTIVE, EXCLUSIONARY):
        if not in_new:
            return old != []
        if new == [] and (not in_old or old != []):
            return True
        return in_old and any(x not in new for x in old)
    # Permissive: adding a value can widen, so any difference counts.
    return in_new != in_old or (in_new and new != sorted(old))


def check_dims(dims, held, active_id, *, stored, role):
    """DoorAccepted or DoorRefused. Never raises."""
    try:
        return _check(dims, held, active_id, stored, role)
    except Exception:
        return DoorRefused(DIMS_MALFORMED, None)


def _check(dims, held, active_id, stored, role):
    if not isinstance(held, Mapping) or active_id not in held:
        return DoorRefused(DIMS_MALFORMED, None)
    if dims is None:
        dims = {}
    if not isinstance(dims, Mapping) or not all(isinstance(k, str) for k in dims):
        return DoorRefused(DIMS_MALFORMED, None)
    if stored is None:
        stored = {}
    if not isinstance(stored, Mapping):
        return DoorRefused(DIMS_MALFORMED, None)
    if "nation" in dims:
        return DoorRefused(DIMENSION_UNDECLARED, "nation")
    for k in dims:
        try:
            ok = normalise_name(k) == k
        except ValueError:
            ok = False
        if not ok:
            return DoorRefused(DIMENSION_UNDECLARED, None)
    keys = sorted(dims)

    active = held[active_id]
    if all(active.declaration.get(k) is not None for k in keys):
        chosen = active
    else:
        chosen = _newest(p for p in held.values() if all(p.declaration.get(k) is not None for k in keys))
        if chosen is None:
            first = next(k for k in keys if active.declaration.get(k) is None)
            return DoorRefused(DIMENSION_UNDECLARED, first)

    accepted = {}
    for k in keys:
        dim = chosen.declaration.get(k)
        v = dims[k]
        if dim.type == HIERARCHICAL:
            if not isinstance(v, str) or not v:
                return DoorRefused(DIMS_MALFORMED, None)
            if v not in dim.vocabulary:
                return DoorRefused(VALUE_OUT_OF_VOCABULARY, k)
            accepted[k] = v
        else:
            if not _is_list_of_str(v):
                return DoorRefused(DIMS_MALFORMED, None)
            if any(x not in dim.vocabulary for x in v):
                return DoorRefused(VALUE_OUT_OF_VOCABULARY, k)
            accepted[k] = sorted(v)

    for d in active.declaration.dimensions:
        if d.name != "nation" and d.name not in dims:
            return DoorRefused(DIMENSION_MISSING, d.name)

    widened = []
    old_all = {k: v for k, v in stored.items() if k != "nation"}
    for k in sorted(set(accepted) | set(old_all)):
        # The active policy binds as well as the chosen one: a key that only a
        # pending policy declares must not bring that policy's roles to a
        # dimension the active policy governs.
        judges = [p for p in (chosen, active) if p.declaration.get(k) is not None]
        if not judges:
            judges = [p for p in (_declaring(held, k),) if p is not None]
        in_new, in_old = k in accepted, k in old_all
        if judges and not any(
            _widens(p.declaration.get(k).type, in_new, accepted.get(k), in_old, old_all.get(k)) for p in judges
        ):
            continue
        if role is None or not judges or not all(role in p.widen_roles.get(k, ()) for p in judges):
            return DoorRefused(ROLE_NOT_NAMED_FOR_DIMENSION, k)
        widened.append(k)
    return DoorAccepted(chosen.policy_id, accepted, tuple(widened))
