"""Swift language extractor for ImpactGuard.

Provides signature and call-site extraction for Swift (``.swift``) source
files.

Extraction uses tree-sitter (``tree-sitter-swift``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_swift as _swift_lang
from tree_sitter import Language as _SwiftLanguage

from .lib.shared import (
    child_of_type,
    extract_calls_with_tree_sitter,
    has_ignore_comment,
    iter_preorder,
    make_parser,
    node_text,
    register_extractor,
    split_pipe_union_members,
)

# ── Tree-sitter grammar ───────────────────────────────────────────────────────

_SWIFT_LANGUAGE = _SwiftLanguage(_swift_lang.language())

# The grammar parses class, struct, enum, actor and extension alike.
_TYPE_DECLARATIONS = frozenset({"class_declaration", "protocol_declaration"})

# ``extension [Int]`` extends ``Array``; likewise ``[K: V]`` and ``T?``.
_SUGARED_TYPES = {
    "array_type": "Array",
    "dictionary_type": "Dictionary",
    "optional_type": "Optional",
}


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _type_name(declaration: Any, source: bytes) -> str | None:
    """Return the declared type's name, without generic arguments or backticks."""
    name_node = declaration.child_by_field_name("name")
    if name_node is None:
        return None
    if name_node.type in _SUGARED_TYPES:
        return _SUGARED_TYPES[name_node.type]
    # An extension's name is a ``user_type`` holding one identifier per segment.
    parts = [name_node] if name_node.type == "type_identifier" else name_node.children
    return ".".join(
        node_text(part, source).strip("`")
        for part in parts
        if part.type == "type_identifier"
    )


def _class_name_for_method(node: Any, source: bytes) -> str | None:
    """Return the dotted path of the enclosing types, outermost first."""
    names: list[str] = []
    parent = node.parent
    while parent is not None:
        if parent.type in _TYPE_DECLARATIONS:
            name = _type_name(parent, source)
            if name:
                names.append(name)
        parent = parent.parent
    return ".".join(reversed(names)) or None


def _has_modifier(node: Any, source: bytes, modifier: str) -> bool:
    """Return True if the node has the given modifier keyword."""
    for child in node.children:
        if node_text(child, source).strip() == modifier:
            return True
        if child.type in ("modifiers", "access_level_modifier", "mutation_modifier"):
            for mod in child.children:
                if node_text(mod, source).strip() == modifier:
                    return True
    return False


def _parse_parameter_child(c: Any, source: bytes, acc: dict[str, Any]) -> None:
    ct = c.type
    if ct in ("simple_identifier", "wildcard_pattern") and acc["name"] is None:
        acc["name"] = node_text(c, source)
    elif ct == ":":
        acc["colon_seen"] = True
    elif acc["colon_seen"] and ct not in ("=",) and acc["type_str"] is None:
        acc["type_str"] = node_text(c, source).strip()
    elif ct == "=":
        acc["has_default"] = True
    elif ct == "...":
        acc["is_variadic"] = True


def _parse_params(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a Swift parameter list node."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        if child.type in ("(", ")", ","):
            continue
        if child.type == "parameter":
            acc: dict[str, Any] = {
                "name": None,
                "type_str": None,
                "has_default": False,
                "is_variadic": False,
                "colon_seen": False,
            }
            for c in child.children:
                _parse_parameter_child(c, source, acc)
            if acc["is_variadic"]:
                has_vararg = True
            positional.append(
                {
                    "name": acc["name"] or "_",
                    "has_default": acc["has_default"],
                    "type": acc["type_str"],
                }
            )

    return positional, has_vararg


def _arrow_return_type(node: Any, source: bytes) -> str | None:
    arrow_seen = False
    for child in node.children:
        if child.type == "->":
            arrow_seen = True
        elif arrow_seen and child.type not in ("{", ";"):
            return node_text(child, source).strip()
    return None


def _lookahead_async(node: Any, source: bytes) -> bool:
    parent = node.parent
    if parent is None:
        return False
    found_self = False
    for child in parent.children:
        if found_self:
            break
        if child == node:
            found_self = True
        elif child.type == "async" or (
            child.type == "ERROR" and node_text(child, source).strip() == "async"
        ):
            return True
    return False


def _process_function(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a Swift function declaration."""
    name_node = child_of_type(node, "simple_identifier")
    if name_node is None and node.type == "init_declaration":
        name = "init"
    elif name_node is not None:
        name = node_text(name_node, source)
    else:
        return

    params_node = child_of_type(node, "parameter_clause", "function_value_parameters")
    positional, has_vararg = _parse_params(params_node, source)

    is_async = _has_modifier(node, source, "async") or _lookahead_async(node, source)

    exported = _has_modifier(node, source, "public") or _has_modifier(
        node, source, "open"
    )
    class_name = _class_name_for_method(node, source)

    if class_name:
        fqname = f"{fq_file}:{class_name}.{name}"
        display_name = f"{class_name}.{name}"
    else:
        fqname = f"{fq_file}:{name}"
        display_name = name

    funcs.append(
        {
            "fqname": fqname,
            "name": display_name,
            "file": fq_file,
            "lineno": node.start_point[0] + 1,
            "end_lineno": node.end_point[0] + 1,
            "positional": positional,
            "kwonly": [],
            "vararg": has_vararg,
            "kwarg": False,
            "class_name": class_name,
            "return_type": _arrow_return_type(node, source),
            "decorators": [],
            "is_async": is_async,
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": exported,
        }
    )


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract Swift signatures using tree-sitter."""
    parser = make_parser("swift", _SWIFT_LANGUAGE)
    all_funcs: list[dict[str, Any]] = []

    for f in files:
        path = Path(f)
        try:
            source = path.read_bytes()
        except OSError:
            continue

        tree = parser.parse(source)
        if _base_path is not None:
            try:
                fq_file = str(path.relative_to(_base_path))
            except ValueError:
                fq_file = path.name
        else:
            fq_file = path.name
        funcs: list[dict[str, Any]] = []

        for node in iter_preorder(tree.root_node):
            if node.type in (
                "function_declaration",
                "protocol_function_declaration",
                "init_declaration",
            ):
                _process_function(node, source, fq_file, funcs)
        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "swift",
        _SWIFT_LANGUAGE,
        args_type="call_suffix",
        ident_type="simple_identifier",
        member_map={"navigation_expression": None},
        count_args="include",
        count_types={"value_argument"},
    )


# ── Public extractor class ────────────────────────────────────────────────────


class SwiftExtractor:
    """Language extractor for Swift (``.swift``) files."""

    language: str = "swift"
    extensions: list[str] = [".swift"]

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Swift files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Swift file."""
        return _extract_calls_with_tree_sitter(path)

    def async_breaks_callers(
        self, _old_sig: dict[str, Any], new_sig: dict[str, Any]
    ) -> bool:
        """Only gaining ``async`` breaks: async code can call a plain function."""
        return bool(new_sig["is_async"])

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Swift type string into member types.

        Splits on ``|`` for union/enum types.
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────────────

register_extractor(SwiftExtractor())
