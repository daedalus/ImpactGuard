import json
import os
import re
import sys
from typing import TYPE_CHECKING, Any

from ._logging import get_logger
from .overloads import (
    add_signature,
    group_overloads,
    overload_label,
    overloads_of,
    pair_overloads,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

_log = get_logger(__name__)

# Signature entries are a few levels deep (entry -> params -> param). A
# malformed entry deeper than this is rejected before it is repr()'d for the
# warning: repr() recurses, so the outcome would depend on the stack size.
# Only malformed entries are checked; walking every entry slows load() ~17%.
_MAX_JSON_DEPTH = 64


def _exceeds_depth(data: Any, limit: int) -> bool:
    """Return True if *data* nests lists/dicts deeper than *limit* (iterative)."""
    stack: list[tuple[Any, int]] = [(data, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            return True
        children: Iterable[Any]
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, list):
            children = node
        else:  # scalar entry, e.g. a malformed `1` or `true`
            continue
        stack.extend((c, depth + 1) for c in children if isinstance(c, (list, dict)))
    return False


def load(path: str) -> dict[str, dict[str, Any]]:
    """Load signatures from a JSON file.

    Also validates the payload format and emits a warning to stderr for any
    structural issues found (validation errors are non-fatal).
    """
    from .schema import validate_signatures

    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in signatures file '{path}': {exc}") from exc
    except RecursionError as exc:
        raise ValueError(
            f"Invalid JSON in signatures file '{path}': nesting too deep"
        ) from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"Signatures file '{path}' is not valid UTF-8: {exc}") from exc

    if not isinstance(data, list):
        raise ValueError(
            f"Signatures file '{path}': expected a JSON array, got {type(data).__name__}"
        )

    valid, errors = validate_signatures(data)
    if not valid:
        for err in errors:
            _log.warning("Signatures file '%s': %s", path, err)
            print(f"Warning: signatures file '{path}': {err}", file=sys.stderr)

    result: dict[str, dict[str, Any]] = {}
    for entry in data:
        normalized, problem = _normalize_signature(entry)
        if normalized is None:
            if _exceeds_depth(entry, _MAX_JSON_DEPTH):
                raise ValueError(
                    f"Invalid JSON in signatures file '{path}': nesting too deep"
                )
            _log.warning(
                "Signatures file '%s': skipping malformed entry (%s): %.200r",
                path,
                problem,
                entry,
            )
            print(
                f"Warning: signatures file '{path}': skipping malformed entry "
                f"({problem}): {entry!r:.200}",
                file=sys.stderr,
            )
            continue
        add_signature(result, normalized)
    return result


def _as_flag(value: object) -> bool:
    """Coerce a JSON boolean flag; strings such as ``"false"`` count as False."""
    return bool(value) if isinstance(value, (bool, int)) else False


def _normalize_arg(arg: object) -> dict[str, Any] | None:
    """Return a sanitised copy of a single argument dict, or *None* if unusable."""
    if not isinstance(arg, dict):
        return None
    name = arg.get("name")
    if not isinstance(name, str) or not name:
        return None
    out = dict(arg)
    # A missing/garbled ``has_default`` is treated as *required*: that errs
    # on the side of reporting a breaking change rather than hiding one.
    out["has_default"] = _as_flag(arg.get("has_default"))
    out["variadic"] = _as_flag(arg.get("variadic"))
    if not isinstance(out.get("type"), str):
        out["type"] = None
    return out


def _normalize_arg_list(value: object) -> list[dict[str, Any]] | None:
    """Normalise a ``positional``/``kwonly`` list; *None* means unusable."""
    if not isinstance(value, list):
        return None
    out: list[dict[str, Any]] = []
    for arg in value:
        norm = _normalize_arg(arg)
        if norm is None:
            return None
        out.append(norm)
    return out


def _normalize_signature(
    entry: object,
) -> tuple[dict[str, Any] | None, str]:
    """Validate and sanitise a raw signature entry before comparison.

    Signature JSON can come from older ImpactGuard versions, third-party
    extractor plugins or hand-edited baselines, so the comparison layer must
    not trust its shape.  Unrecoverable entries (no usable ``fqname``, or
    argument lists that are not lists of named dicts) are rejected; minor
    problems (non-string types, ``null`` decorators, non-bool flags) are
    coerced.

    Returns:
        ``(normalized_copy, "")`` on success, or ``(None, reason)`` when the
        entry must be skipped.  The input is never mutated.
    """
    if not isinstance(entry, dict):
        return None, f"expected an object, got {type(entry).__name__}"
    fqname = entry.get("fqname")
    if not isinstance(fqname, str) or not fqname:
        return None, "missing or non-string 'fqname'"

    out = dict(entry)
    for key in ("positional", "kwonly"):
        args = _normalize_arg_list(entry.get(key))
        if args is None:
            return None, f"'{key}' must be a list of objects with a string 'name'"
        out[key] = args

    out["vararg"] = bool(entry.get("vararg", False))
    out["kwarg"] = bool(entry.get("kwarg", False))
    if not isinstance(entry.get("return_type"), str):
        out["return_type"] = None
    decorators = entry.get("decorators")
    out["decorators"] = (
        [d for d in decorators if isinstance(d, str)]
        if isinstance(decorators, list)
        else []
    )
    if not isinstance(entry.get("name"), str):
        out["name"] = fqname.split(":")[-1]
    out["ignored"] = _as_flag(entry.get("ignored", False))
    if not isinstance(entry.get("is_async"), bool):
        out["is_async"] = None  # unknown: no sync/async claim is made
    exported = entry.get("exported")
    if exported is not None and not isinstance(exported, bool):
        out["exported"] = None
    return out, ""


def is_required(arg: dict[str, Any]) -> bool:
    """Check if a function argument has a default value."""
    return not arg["has_default"]


def _is_public(fqname: str) -> bool:
    """Return True if the function name (last segment) is public (no leading _)."""
    name_part = fqname.split(":")[-1]
    # For class methods like ClassName.method, check the method part
    leaf = name_part.split(".")[-1]
    return not leaf.startswith("_")


def _is_effectively_public(fqname: str, sig: dict[str, Any]) -> bool:
    """Return *True* when *sig* represents a symbol that counts as public API.

    The decision order is:

    1. If the module defines ``__all__`` (``exported`` is *True* or *False*):
       only symbols with ``exported == True`` are public.
    2. Otherwise fall back to the underscore-prefix heuristic.
    """
    exported = sig.get("exported")
    if exported is not None:
        # __all__ is defined in this module
        return bool(exported)
    # No __all__ — use name-prefix heuristic
    return _is_public(fqname)


def _is_ignored(fqname: str, sig: dict[str, Any], suppress_list: list[str]) -> bool:
    """Return *True* when the function should be skipped in comparison.

    A function is suppressed when:

    * Its signature was extracted with ``ignored=True`` (inline
      ``# impactguard: ignore`` comment), **or**
    * Its *fqname* (or bare *name*) appears in *suppress_list*.
    """
    if sig.get("ignored", False):
        return True
    name = sig.get("name", "")
    return fqname in suppress_list or name in suppress_list


# ── Name-based type inference heuristic ───────────────────────────────────────
# When a parameter has a type annotation on only one side of the comparison,
# infer a possible type from its name.  This catches e.g. ``user_id``
# (likely ``int``) changing to ``str`` in a partially-typed codebase.

_NAME_TYPE_HINTS: dict[str, str] = {
    "id": "int",
    "pk": "int",
    "count": "int",
    "limit": "int",
    "offset": "int",
    "index": "int",
    "size": "int",
    "year": "int",
    "age": "int",
    "port": "int",
    "status_code": "int",
    "max_size": "int",
    "min_size": "int",
    "page": "int",
    "retries": "int",
    "timeout": "int",
    "ttl": "int",
    "name": "str",
    "title": "str",
    "label": "str",
    "email": "str",
    "description": "str",
    "text": "str",
    "path": "str",
    "url": "str",
    "slug": "str",
    "prefix": "str",
    "suffix": "str",
    "address": "str",
    "message": "str",
    "price": "float",
    "amount": "float",
    "rate": "float",
    "tax": "float",
    "score": "float",
    "probability": "float",
    "latency": "float",
    "threshold": "float",
    "enabled": "bool",
    "active": "bool",
    "debug": "bool",
    "verbose": "bool",
    "flag": "bool",
    "dry_run": "bool",
    "items": "list",
    "results": "list",
    "collection": "list",
    "entries": "list",
    "config": "dict",
    "options": "dict",
    "settings": "dict",
    "mapping": "dict",
    "headers": "dict",
}


def _infer_possible_type(name: str) -> str | None:
    """Return a likely type for *name* based on naming conventions.

    Checks exact name matches, ``is_`` / ``has_`` prefix (→ ``bool``),
    and ``_id`` suffix (→ ``int``).
    """
    if name in _NAME_TYPE_HINTS:
        return _NAME_TYPE_HINTS[name]
    if name.startswith(("is_", "has_", "should_")):
        return "bool"
    if name.endswith("_id") or name.endswith("_ids"):
        return "int"
    return None


# ── Type-compatibility helpers ────────────────────────────────────────────────


def _split_top_level(s: str, sep: str) -> list[str]:
    """Split *s* on *sep* only at the top level (not inside brackets).

    >>> _split_top_level("List[int], str", ",")
    ['List[int]', ' str']
    >>> _split_top_level("Dict[str, int] | None", "|")
    ['Dict[str, int] ', ' None']
    """
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in s:
        if ch in "([{":
            depth += 1
            current.append(ch)
        elif ch in ")]}":
            depth -= 1
            current.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def _parse_union_members(type_str: str) -> frozenset[str]:
    """Break a type annotation string into its constituent member types.

    Handles:

    * PEP 604 ``X | Y | Z``
    * ``Optional[X]`` → ``{X, None}``
    * ``Union[X, Y]`` → ``{X, Y}``
    * Nested generics like ``Dict[str, int] | None``
    * Everything else → ``{type_str}``
    """
    s = type_str.strip()

    # Optional[X]  → X | None
    m = re.fullmatch(r"Optional\[(.+)\]", s)
    if m:
        inner = m.group(1).strip()
        return frozenset({inner, "None"})

    # Union[X, Y, ...]  — use bracket-aware split
    m2 = re.fullmatch(r"Union\[(.+)\]", s)
    if m2:
        parts = [p.strip() for p in _split_top_level(m2.group(1), ",")]
        return frozenset(parts)

    # PEP 604: X | Y | Z — use bracket-aware split
    if "|" in s:
        parts = [p.strip() for p in _split_top_level(s, "|")]
        return frozenset(parts)

    return frozenset({s})


def _type_change_kind(
    old_type: str,
    new_type: str,
    union_parser: Any = None,
) -> str | None:
    """Classify the relationship between two type annotation strings.

    Args:
        old_type: Previous type annotation string.
        new_type: New type annotation string.
        union_parser: Optional callable ``(type_str) -> frozenset[str]``
            used to decompose union types.  Defaults to the built-in
            Python-syntax parser when *None*.

    Returns:
        ``None``       – types are identical (no change).
        ``"widening"``  – new_type is a strict superset of old_type (safe for
            callers; *non-breaking*).
        ``"narrowing"`` – new_type is a strict subset of old_type (breaking).
        ``"changed"``   – types overlap or differ with no clear direction
            (treated as breaking).
    """
    if old_type == new_type or "".join(old_type.split()) == "".join(new_type.split()):
        return None

    # ── Z3-backed proof (Python types only) ─────────────────────────────
    # Z3's type model uses Python-specific names (str, int, None).
    # When a language-specific union_parser is provided, the type names
    # are not Python types and Z3 cannot reason about them, so skip it.
    if union_parser is None:
        try:
            from .constraint_check import classify_type_change

            z3_result = classify_type_change(old_type, new_type)
            if z3_result is not None and z3_result != "unknown":
                return z3_result
        except ImportError:
            _log.debug("Z3 constraint checker not available; using heuristic fallback")

    # ── Heuristic fallback (set-based union parsing) ────────────────────
    parse = union_parser if union_parser is not None else _parse_union_members
    old_members = parse(old_type)
    new_members = parse(new_type)
    if new_members == old_members:
        # e.g. ``Optional[int]`` vs ``int | None`` — same type, different spelling
        return None
    if new_members > old_members:
        return "widening"
    if new_members < old_members:
        return "narrowing"
    return "changed"


# ── Deprecation helper ────────────────────────────────────────────────────────


def _has_deprecated_decorator(sig: dict[str, Any]) -> bool:
    """Return *True* when the signature has a ``@deprecated``-style decorator."""
    for dec in sig.get("decorators", []):
        if "deprecated" in dec.lower():
            return True
    return False


def _load_signatures(arg: str | list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Load signatures from a file path or use the provided signature list.

    Args:
        arg: Either a path to a JSON file (str) or an already-loaded
            signature list (list[dict]).

    Returns:
        Dict mapping fqname to signature dict.
    """
    if isinstance(arg, str):
        return load(arg)
    # Assume it's already a signature list
    if not isinstance(arg, list):
        raise ValueError(f"Expected a list of signatures, got {type(arg).__name__}")
    result: dict[str, dict[str, Any]] = {}
    for entry in arg:
        normalized, problem = _normalize_signature(entry)
        if normalized is None:
            if _exceeds_depth(entry, _MAX_JSON_DEPTH):
                raise ValueError("In-memory signatures: nesting too deep")
            _log.warning(
                "In-memory signatures: skipping malformed entry (%s): %.200r",
                problem,
                entry,
            )
            continue
        add_signature(result, normalized)
    return result


def _resolve_union_parser(language: str | None) -> Any:
    """Resolve the union parser for the requested language, if any."""
    if language is None:
        return None

    from .languages.lib.registry import get_extractor_by_language

    extractor = get_extractor_by_language(language)
    if extractor is None:
        return None
    return extractor.parse_union_members


def _filter_effective_public(
    signatures: dict[str, dict[str, Any]], include_private: bool
) -> dict[str, dict[str, Any]]:
    """Filter out private signatures unless explicitly requested."""
    if include_private:
        return signatures
    result: dict[str, dict[str, Any]] = {}
    for fqname, sig in signatures.items():
        public = group_overloads(
            [s for s in overloads_of(sig) if _is_effectively_public(fqname, s)]
        )
        if public is not None:
            result[fqname] = public
    return result


def _split_fqname(fqname: str) -> tuple[str, str]:
    """Split ``path:qualname`` into ``(path, qualname)``."""
    path, _, qualname = fqname.rpartition(":")
    return path, qualname


def _move_candidates(
    old_sigs: dict[str, dict[str, Any]],
    new_sigs: dict[str, dict[str, Any]],
) -> dict[str, list[str]]:
    """Map each removed fqname to added fqnames with the same qualname.

    A candidate must sit in the same directory but a different file.
    """
    added: dict[tuple[str, str], list[str]] = {}
    for fqname in new_sigs:
        if fqname in old_sigs:
            continue
        path, qualname = _split_fqname(fqname)
        added.setdefault((os.path.dirname(path), qualname), []).append(fqname)

    result: dict[str, list[str]] = {}
    for fqname in old_sigs:
        if fqname in new_sigs:
            continue
        path, qualname = _split_fqname(fqname)
        found = added.get((os.path.dirname(path), qualname), [])
        found = [c for c in found if _split_fqname(c)[0] != path]
        if found:
            result[fqname] = found
    return result


def _pair_moved_symbols(
    old_sigs: dict[str, dict[str, Any]],
    new_sigs: dict[str, dict[str, Any]],
) -> list[tuple[str, str]]:
    """Return unambiguous ``(old_fqname, new_fqname)`` move pairs.

    A removal that is re-added elsewhere is a move, not a removal.  Pairs
    are kept only when both sides match exactly one counterpart.
    """
    candidates = _move_candidates(old_sigs, new_sigs)
    claims: dict[str, int] = {}
    for found in candidates.values():
        for new_fq in found:
            claims[new_fq] = claims.get(new_fq, 0) + 1
    return [
        (old_fq, found[0])
        for old_fq, found in candidates.items()
        if len(found) == 1 and claims[found[0]] == 1
    ]


def _collect_added_removed_changes(
    old_sigs: dict[str, dict[str, Any]],
    new_sigs: dict[str, dict[str, Any]],
    is_suppressed: Any,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Collect added and removed symbol changes."""
    for fqname, old_sig in old_sigs.items():
        if fqname in new_sigs:
            continue
        if is_suppressed(fqname, old_sig):
            continue
        if all(_has_deprecated_decorator(s) for s in overloads_of(old_sig)):
            nonbreaking.append(f"DEPRECATED_REMOVED: {fqname}")
        else:
            breaking.append(f"REMOVED: {fqname}")

    for fqname, new_sig in new_sigs.items():
        if fqname in old_sigs or is_suppressed(fqname, new_sig):
            continue
        nonbreaking.append(f"ADDED: {fqname}")


def _successor(
    index: int,
    old_arg: dict[str, Any],
    new_pos: list[dict[str, Any]],
    old_names: set[str],
    new_by_name: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Return what became of positional *old_arg*, or *None* if it is gone.

    A parameter is followed by name; an unknown name in its slot is a rename.
    The slot goes first because placeholder names (``_``) can repeat.
    """
    slot = new_pos[index] if index < len(new_pos) else None
    name = old_arg["name"]
    if slot is not None and slot["name"] == name:
        return slot
    if name in new_by_name:
        return new_by_name[name]
    if slot is not None and slot["name"] not in old_names:
        return slot
    return None


def _compare_defaults(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    breaking: list[str],
) -> None:
    """Report positional parameters that lost their default value."""
    old_pos, new_pos = old_sig["positional"], new_sig["positional"]
    old_names = {arg["name"] for arg in old_pos}
    new_by_name = {arg["name"]: arg for arg in new_pos}
    for index, old_arg in enumerate(old_pos):
        if is_required(old_arg):
            continue
        if old_arg["variadic"] and not new_sig["vararg"]:
            continue  # already reported as *args_REMOVED
        new_arg = _successor(index, old_arg, new_pos, old_names, new_by_name)
        if new_arg is not None and is_required(new_arg):
            breaking.append(f"DEFAULT_REMOVED: {fqname} '{old_arg['name']}'")


def _compare_positional_args(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare positional argument compatibility."""
    old_pos = old_sig["positional"]
    new_pos = new_sig["positional"]
    if len(new_pos) < len(old_pos):
        breaking.append(f"POSITIONAL_REMOVED: {fqname}")

    for old_arg, new_arg in zip(old_pos, new_pos):
        if old_arg["name"] != new_arg["name"]:
            breaking.append(f"POSITIONAL_REORDER/RENAME: {fqname}")
            break

    if len(new_pos) <= len(old_pos):
        return

    added = new_pos[len(old_pos) :]
    if any(is_required(arg) for arg in added):
        breaking.append(f"REQUIRED_POSITIONAL_ADDED: {fqname}")
    else:
        nonbreaking.append(f"OPTIONAL_POSITIONAL_ADDED: {fqname}")


def _compare_kwonly_args(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    breaking: list[str],
    nonbreaking: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Compare keyword-only arguments and return their lookup tables."""
    old_kw = {arg["name"]: arg for arg in old_sig["kwonly"]}
    new_kw = {arg["name"]: arg for arg in new_sig["kwonly"]}

    for name, old_arg in old_kw.items():
        if name not in new_kw:
            breaking.append(f"KWONLY_REMOVED: {fqname} '{name}'")
        elif not is_required(old_arg) and is_required(new_kw[name]):
            breaking.append(f"DEFAULT_REMOVED: {fqname} '{name}'")

    for name, new_arg in new_kw.items():
        if name in old_kw:
            continue
        if is_required(new_arg):
            breaking.append(f"REQUIRED_KWONLY_ADDED: {fqname}")
        else:
            nonbreaking.append(f"OPTIONAL_KWONLY_ADDED: {fqname}")

    return old_kw, new_kw


def _compare_varargs(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    breaking: list[str],
) -> None:
    """Compare varargs and kwargs compatibility."""
    if old_sig["vararg"] and not new_sig["vararg"]:
        breaking.append(f"*args_REMOVED: {fqname}")
    if old_sig["kwarg"] and not new_sig["kwarg"]:
        breaking.append(f"**kwargs_REMOVED: {fqname}")


def _append_type_change(
    kind: str | None,
    widened_msg: str,
    changed_msg: str,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Append the appropriate message for a detected type change."""
    if kind == "widening":
        nonbreaking.append(widened_msg)
    elif kind is not None:
        breaking.append(changed_msg)


def _heuristic_type(
    fqname: str,
    arg_name: str,
    actual_type: str | None,
    side: str,
) -> str | None:
    """Resolve a type, using name-based heuristic when annotation is missing."""
    if actual_type is not None:
        return actual_type
    inferred = _infer_possible_type(arg_name)
    if inferred is not None:
        _log.debug(
            "Inferred type '%s' for %s arg '%s' in %s (name-based heuristic)",
            inferred,
            side,
            arg_name,
            fqname,
        )
    return inferred


def _compare_positional_types(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    union_parser: Any,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare positional argument type annotations."""
    for old_arg, new_arg in zip(old_sig["positional"], new_sig["positional"]):
        old_type = _heuristic_type(fqname, old_arg["name"], old_arg.get("type"), "old")
        new_type = _heuristic_type(fqname, new_arg["name"], new_arg.get("type"), "new")
        if old_type is None or new_type is None or old_type == new_type:
            continue
        kind = _type_change_kind(old_type, new_type, union_parser)
        _append_type_change(
            kind,
            f"TYPE_WIDENED: {fqname} arg '{old_arg['name']}' {old_type} -> {new_type}",
            f"TYPE_CHANGED: {fqname} arg '{old_arg['name']}' {old_type} -> {new_type}",
            breaking,
            nonbreaking,
        )


def _compare_kwonly_types(
    fqname: str,
    old_kw: dict[str, Any],
    new_kw: dict[str, Any],
    union_parser: Any,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare keyword-only argument type annotations."""
    for arg_name, old_arg in old_kw.items():
        if arg_name not in new_kw:
            continue
        old_type = _heuristic_type(fqname, arg_name, old_arg.get("type"), "old")
        new_type = _heuristic_type(
            fqname, arg_name, new_kw[arg_name].get("type"), "new"
        )
        if old_type is None or new_type is None or old_type == new_type:
            continue
        kind = _type_change_kind(old_type, new_type, union_parser)
        _append_type_change(
            kind,
            f"TYPE_WIDENED: {fqname} kwarg '{arg_name}' {old_type} -> {new_type}",
            f"TYPE_CHANGED: {fqname} kwarg '{arg_name}' {old_type} -> {new_type}",
            breaking,
            nonbreaking,
        )


def _compare_argument_types(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    old_kw: dict[str, Any],
    new_kw: dict[str, Any],
    union_parser: Any,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare positional and kw-only argument type annotations.

    When a type annotation is present on only one side of the comparison,
    a name-based heuristic (:func:`_infer_possible_type`) is used to
    fill in the missing side so that ``None → "int"`` or ``"str" → None``
    changes in partially-typed codebases are flagged.
    """
    _compare_positional_types(
        fqname, old_sig, new_sig, union_parser, breaking, nonbreaking
    )
    _compare_kwonly_types(fqname, old_kw, new_kw, union_parser, breaking, nonbreaking)


def _compare_return_type(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    union_parser: Any,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare return type compatibility."""
    old_ret = old_sig.get("return_type")
    new_ret = new_sig.get("return_type")
    if old_ret is None or new_ret is None or old_ret == new_ret:
        return
    kind = _type_change_kind(old_ret, new_ret, union_parser)
    _append_type_change(
        kind,
        f"RETURN_TYPE_WIDENED: {fqname} {old_ret} -> {new_ret}",
        f"RETURN_TYPE_CHANGED: {fqname} {old_ret} -> {new_ret}",
        breaking,
        nonbreaking,
    )


def _compare_decorators(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare decorator lists between two signatures."""
    old_decorators = set(old_sig.get("decorators", []))
    new_decorators = set(new_sig.get("decorators", []))
    for decorator in old_decorators - new_decorators:
        breaking.append(f"DECORATOR_REMOVED: {fqname} @{decorator}")
    for decorator in new_decorators - old_decorators:
        nonbreaking.append(f"DECORATOR_ADDED: {fqname} @{decorator}")


def _async_breaks_callers(
    fqname: str, old_sig: dict[str, Any], new_sig: dict[str, Any]
) -> bool:
    """Ask the language whether a sync/async switch breaks callers."""
    from .languages.lib.registry import get_extractor

    extractor = get_extractor(_split_fqname(fqname)[0])
    rule = getattr(extractor, "async_breaks_callers", None)
    return True if rule is None else bool(rule(old_sig, new_sig))


def _compare_async(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    breaking: list[str],
) -> None:
    """Compare the sync/async calling convention."""
    old_async, new_async = old_sig["is_async"], new_sig["is_async"]
    if old_async is None or new_async is None or old_async == new_async:
        return
    if not _async_breaks_callers(fqname, old_sig, new_sig):
        return
    direction = "sync→async" if new_async else "async→sync"
    breaking.append(f"ASYNC_CHANGED: {fqname} ({direction})")


def _compare_signature(
    fqname: str,
    old_sig: dict[str, Any],
    new_sig: dict[str, Any],
    union_parser: Any,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare two versions of one signature."""
    _compare_positional_args(fqname, old_sig, new_sig, breaking, nonbreaking)
    _compare_defaults(fqname, old_sig, new_sig, breaking)
    old_kw, new_kw = _compare_kwonly_args(
        fqname, old_sig, new_sig, breaking, nonbreaking
    )
    _compare_varargs(fqname, old_sig, new_sig, breaking)
    _compare_argument_types(
        fqname,
        old_sig,
        new_sig,
        old_kw,
        new_kw,
        union_parser,
        breaking,
        nonbreaking,
    )
    _compare_return_type(fqname, old_sig, new_sig, union_parser, breaking, nonbreaking)
    _compare_decorators(fqname, old_sig, new_sig, breaking, nonbreaking)
    _compare_async(fqname, old_sig, new_sig, breaking)


def _compare_shared_signatures(
    old_sigs: dict[str, dict[str, Any]],
    new_sigs: dict[str, dict[str, Any]],
    is_suppressed: Any,
    union_parser: Any,
    breaking: list[str],
    nonbreaking: list[str],
) -> None:
    """Compare signatures that exist in both snapshots."""
    for fqname, old_sig in old_sigs.items():
        if fqname not in new_sigs:
            continue
        new_sig = new_sigs[fqname]
        # An ignore comment on either side suppresses the comparison —
        # in particular one added in the new version alongside the change.
        if is_suppressed(fqname, old_sig) or is_suppressed(fqname, new_sig):
            continue

        for old_one, new_one in pair_overloads(
            overloads_of(old_sig), overloads_of(new_sig)
        ):
            if any(s and is_suppressed(fqname, s) for s in (old_one, new_one)):
                continue
            if old_one and new_one:
                _compare_signature(
                    fqname, old_one, new_one, union_parser, breaking, nonbreaking
                )
            elif old_one:
                removed = f"{fqname} {overload_label(old_one)}"
                if _has_deprecated_decorator(old_one):
                    nonbreaking.append(f"DEPRECATED_REMOVED: {removed}")
                else:
                    breaking.append(f"OVERLOAD_REMOVED: {removed}")
            elif new_one:
                nonbreaking.append(
                    f"OVERLOAD_ADDED: {fqname} {overload_label(new_one)}"
                )


def compare(  # noqa: MC0001
    old: str | list[dict[str, Any]],
    new: str | list[dict[str, Any]],
    include_private: bool | None = None,
    language: str | None = None,
    suppress: list[str] | None = None,
    hierarchy: dict[str, Any] | None = None,
    implementations: dict[str, Any] | None = None,
) -> dict[str, list[str]]:
    """Compare two signature snapshots.

    Args:
        old: Path to old signatures JSON file (str) OR already-loaded
            signature list (list[dict]).
        new: Path to new signatures JSON file (str) OR already-loaded
            signature list (list[dict]).
        include_private: When *False* (default from config), functions whose
            leaf name starts with ``_`` (or that are not in ``__all__`` when
            the module defines it) are excluded from comparison.  Pass *True*
            to include them.
        language: Optional language name (e.g. ``"typescript"``) used to
            select a language-specific union-type parser for the
            type-compatibility comparison.  When *None* the built-in Python
            parser is used (backward-compatible default).

    Returns:
        Dictionary with ``'breaking'``, ``'nonbreaking'``, and
        ``'suppressed'`` lists.  ``'suppressed'`` contains the fqnames of
        functions that were skipped due to an inline ignore comment or the
        config suppress list.
    """
    # quadfix false positive: old_sigs is a dict; .pop(key) is O(1).
    include_private, suppress_list, union_parser = _resolve_compare_config(
        include_private, suppress, language
    )

    old_sigs: dict[str, dict[str, Any]] = _load_signatures(old)
    new_sigs: dict[str, dict[str, Any]] = _load_signatures(new)

    _log.debug(
        "Comparing signatures: %d old, %d new",
        len(old_sigs),
        len(new_sigs),
    )

    old_sigs = _filter_effective_public(old_sigs, include_private)
    new_sigs = _filter_effective_public(new_sigs, include_private)

    breaking: list[str] = []
    nonbreaking: list[str] = []
    suppressed: list[str] = []

    def _suppressed(k: str, sig: dict[str, Any]) -> bool:
        if _is_ignored(k, sig, suppress_list):
            suppressed.append(k)
            return True
        return False

    for old_fq, new_fq in _pair_moved_symbols(old_sigs, new_sigs):
        nonbreaking.append(f"MOVED: {old_fq} -> {new_fq}")
        # Compare the moved symbol under its new name; drop both originals.
        old_sigs[new_fq] = old_sigs.pop(old_fq)

    _collect_added_removed_changes(
        old_sigs, new_sigs, _suppressed, breaking, nonbreaking
    )
    _compare_shared_signatures(
        old_sigs,
        new_sigs,
        _suppressed,
        union_parser,
        breaking,
        nonbreaking,
    )

    # ── Cascade impact from class hierarchy ──────────────────────────────
    if hierarchy:
        from .class_hierarchy import get_cascade_changes

        cascade = get_cascade_changes(
            {"breaking": breaking, "nonbreaking": nonbreaking},
            hierarchy,
            implementations,
        )
        breaking.extend(cascade)

    breaking_sorted = sorted(set(breaking))
    nonbreaking_sorted = sorted(set(nonbreaking))
    suppressed_sorted = sorted(set(suppressed))

    _log.debug(
        "Comparison result: %d breaking, %d non-breaking, %d suppressed",
        len(breaking_sorted),
        len(nonbreaking_sorted),
        len(suppressed_sorted),
    )
    return {
        "breaking": breaking_sorted,
        "nonbreaking": nonbreaking_sorted,
        "suppressed": suppressed_sorted,
    }


def _resolve_compare_config(
    include_private: bool | None,
    suppress: list[str] | None,
    language: str | None,
) -> tuple[bool, list[str], Any]:
    """Resolve comparison configuration from params and global config."""
    from .config import get as cfg_get

    if include_private is None:
        include_private = bool(cfg_get("analysis", "include_private", False))

    suppress_list: list[str] = list(cfg_get("analysis", "suppress", [])) or []
    if suppress:
        suppress_list.extend(suppress)

    union_parser = _resolve_union_parser(language)

    return include_private, suppress_list, union_parser
