"""Overload groups: several signatures sharing one ``fqname``.

Signature maps are keyed by ``fqname``.  In languages whose extractor sets
``supports_overloads``, the map entry for an overloaded name carries every
signature under :data:`OVERLOADS`; elsewhere a redefinition replaces the
previous one.
"""

from __future__ import annotations

from itertools import zip_longest
from typing import Any

#: Internal key holding all signatures of an overloaded name.
OVERLOADS = "overloads"

Signature = dict[str, Any]


def _language_flag(fqname: object, flag: str) -> bool:
    """Return an optional boolean *flag* of the extractor for *fqname*'s file."""
    if not isinstance(fqname, str):
        return False
    from .languages.lib.registry import get_extractor

    extractor = get_extractor(fqname.rpartition(":")[0])
    return bool(getattr(extractor, flag, False))


def add_signature(index: dict[str, Signature], sig: Signature) -> None:
    """Add *sig* to *index*, grouping overloads instead of replacing them."""
    fqname = sig["fqname"]
    sig.pop(OVERLOADS, None)  # internal key: never trusted from input
    previous = index.get(fqname)
    if previous is None or not _language_flag(fqname, "supports_overloads"):
        index[fqname] = sig
        return
    members = overloads_of(previous)
    members.append(sig)
    index[fqname] = {
        **sig,
        OVERLOADS: members,
        "ignored": bool(previous.get("ignored") and sig.get("ignored")),
    }


def overloads_of(sig: Signature) -> list[Signature]:
    """Return every overload of a map entry (just itself when not overloaded)."""
    members: list[Signature] = sig.get(OVERLOADS) or [sig]
    return members


def group_overloads(members: list[Signature]) -> Signature | None:
    """Build the map entry for *members*; *None* when there are none."""
    if not members:
        return None
    if len(members) == 1:
        return members[0]
    ignored = all(m.get("ignored") for m in members)
    return {**members[-1], OVERLOADS: members, "ignored": ignored}


def _type_text(arg: dict[str, Any]) -> str:
    return " ".join(str(arg.get("type") or arg["name"]).split())


def _result_text(sig: Signature) -> str:
    """Render what follows the parameters, e.g. `` async -> Int``."""
    effect = " async" if sig.get("is_async") else ""
    result = sig.get("return_type")
    return f"{effect} -> {' '.join(result.split())}" if result else effect


def _overload_key(sig: Signature) -> tuple[tuple[str, ...], bool, str]:
    """Identify an overload by whatever its language tells overloads apart by."""
    args = sig["positional"]
    if not _language_flag(sig["fqname"], "labelled_overloads"):
        return tuple(_type_text(a) for a in args), sig["vararg"], ""
    labelled = tuple(f"{a['name']}: {_type_text(a)}" for a in args)
    return labelled, sig["vararg"], _result_text(sig)


def overload_label(sig: Signature) -> str:
    """Render an overload's key, e.g. ``(int, String)``."""
    params, vararg, result = _overload_key(sig)
    return f"({', '.join((*params, '...') if vararg else params)}){result}"


def pair_overloads(
    old: list[Signature], new: list[Signature]
) -> list[tuple[Signature | None, Signature | None]]:
    """Match two overload sets; an unmatched side is *None*.

    Identical overloads match first.  What is left is treated as edited:
    same arity first, then declaration order.
    """
    if len(old) == len(new) == 1:
        return [(old[0], new[0])]

    old_by_key = {_overload_key(s): s for s in old}
    new_by_key = {_overload_key(s): s for s in new}
    pairs: list[tuple[Signature | None, Signature | None]] = [
        (s, new_by_key[k]) for k, s in old_by_key.items() if k in new_by_key
    ]

    by_arity: dict[int, list[Signature]] = {}
    for key, sig in reversed(new_by_key.items()):
        if key not in old_by_key:
            by_arity.setdefault(len(sig["positional"]), []).append(sig)

    unmatched: list[Signature] = []
    for key, sig in old_by_key.items():
        if key in new_by_key:
            continue
        same_arity = by_arity.get(len(sig["positional"]))
        if same_arity:
            pairs.append((sig, same_arity.pop()))
        else:
            unmatched.append(sig)

    added = [s for sigs in by_arity.values() for s in reversed(sigs)]
    pairs.extend(zip_longest(unmatched, added))
    return pairs
