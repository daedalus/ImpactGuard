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

# What may stand between a member and its type; ERROR: a recovered body.
_TYPE_BODIES = frozenset({"class_body", "enum_class_body", "protocol_body", "ERROR"})

_PUBLIC_ACCESS = frozenset({"public", "open"})

# ``extension [Int]`` extends ``Array``; likewise ``[K: V]`` and ``T?``.
_SUGARED_TYPES = {
    "array_type": "Array",
    "dictionary_type": "Dictionary",
    "optional_type": "Optional",
}

_COMMENTS = ("comment", "multiline_comment")

# Parameter modifiers the grammar reads as the type, leaving the type in an
# ERROR node after the parameter.
_UNPARSED_MODIFIERS = ("isolated", "sending")

# Return type of a function that declares none; ``()`` is its other spelling.
_VOID = "Void"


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


def _access_level(node: Any, source: bytes) -> str | None:
    """Return the access modifier written on *node*, if any."""
    modifiers = child_of_type(node, "modifiers")
    access = child_of_type(modifiers, "visibility_modifier") if modifiers else None
    return node_text(access, source) if access else None


def _lends_access(declaration: Any) -> bool:
    """Return True if members default to the access of *declaration*."""
    return child_of_type(declaration, "extension", "protocol") is not None


def _is_exported(node: Any, source: bytes) -> bool:
    """Return True if *node* is public, by itself or through its type.

    Members of an extension or protocol default to its access level; those of
    any other type, and local functions, default to internal.
    """
    declaration = node
    while (access := _access_level(declaration, source)) is None:
        declaration = declaration.parent
        while declaration is not None and declaration.type in _TYPE_BODIES:
            declaration = declaration.parent
        if declaration is None or not _lends_access(declaration):
            return False
    return access in _PUBLIC_ACCESS


def _parse_param(node: Any, source: bytes) -> tuple[dict[str, Any], bool]:
    """Parse a ``parameter`` node into an argument dict and variadic flag."""
    # Callers write the external label, so that is the name to compare.
    label = node.child_by_field_name("external_name") or node.child_by_field_name(
        "name"
    )
    after_colon = False
    is_variadic = False
    type_nodes: list[Any] = []
    for child in node.children:
        if child.type == ":":
            after_colon = True
        elif child.type == "...":
            is_variadic = True
        elif after_colon and child.type not in _COMMENTS:
            type_nodes.append(child)

    type_str: str | None = None
    if type_nodes:
        span = source[type_nodes[0].start_byte : type_nodes[-1].end_byte]
        type_str = span.decode("utf-8", errors="replace")
    arg = {
        "name": (node_text(label, source).strip("`") if label else "") or "_",
        "has_default": is_variadic,  # a variadic accepts zero arguments
        "type": type_str,
        "variadic": is_variadic,
    }
    return arg, is_variadic


def _parse_params(node: Any, source: bytes) -> tuple[list[dict[str, Any]], bool]:
    """Parse the parameters of a Swift function declaration.

    The grammar has no parameter-list node: each ``parameter``, and the ``=``
    of its default value, is a direct child of the declaration.
    """
    positional: list[dict[str, Any]] = []
    has_vararg = False

    for child in node.children:
        if child.type == ")":
            break
        if child.type == "parameter":
            arg, is_variadic = _parse_param(child, source)
            has_vararg = has_vararg or is_variadic
            positional.append(arg)
        elif not positional:
            continue
        elif child.type == "=":
            positional[-1]["has_default"] = True
        elif child.type == "ERROR" and positional[-1]["type"] in _UNPARSED_MODIFIERS:
            positional[-1]["type"] += f" {node_text(child, source)}"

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
    is_init = node.type == "init_declaration"
    # An init may have an identifier child too: a default value.
    name_node = None if is_init else child_of_type(node, "simple_identifier")
    if is_init:
        name = "init"
    elif name_node is not None:
        name = node_text(name_node, source)
    else:
        return

    positional, has_vararg = _parse_params(node, source)
    return_type = _arrow_return_type(node, source)
    if not is_init and return_type in (None, "()"):
        return_type = _VOID

    is_async = _has_modifier(node, source, "async") or _lookahead_async(node, source)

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
            "return_type": return_type,
            "decorators": [],
            "is_async": is_async,
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": _is_exported(node, source),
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


def _call_args(node: Any, source: bytes) -> dict[str, Any]:
    """Return the argument fields of a call: labels are its keywords."""
    suffix = child_of_type(node, "call_suffix")
    arg_list = child_of_type(suffix, "value_arguments") if suffix else None
    values = [
        c for c in (arg_list.children if arg_list else []) if c.type == "value_argument"
    ]
    labels = [child_of_type(v, "value_argument_label") for v in values]
    keywords = [node_text(label, source).strip("`") for label in labels if label]
    unlabelled = len(values) - len(keywords)
    if keywords and unlabelled:
        # ``f(a: 1, 2)``: the bare value fills a ``_`` parameter after ``a``.
        keywords.append("_")
    # A trailing closure fills a parameter it does not name: arity unknown.
    trailing = suffix is not None and child_of_type(suffix, "lambda_literal")
    return {"args": unlabelled, "kwargs": keywords, "has_starargs": bool(trailing)}


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "swift",
        _SWIFT_LANGUAGE,
        ident_type="simple_identifier",
        member_map={"navigation_expression": None},
        call_args=_call_args,
    )


# ── Public extractor class ────────────────────────────────────────────────────


class SwiftExtractor:
    """Language extractor for Swift (``.swift``) files."""

    language: str = "swift"
    extensions: list[str] = [".swift"]
    supports_overloads: bool = True
    labelled_overloads: bool = True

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
