"""C# language extractor for ImpactGuard.

Provides signature and call-site extraction for C# (``.cs``) source files.

Extraction uses tree-sitter (``tree-sitter-c-sharp``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_c_sharp as _csharp_lang
from tree_sitter import Language as _CSharpLanguage

from .lib.shared import (
    child_of_type,
    extract_calls_with_tree_sitter,
    has_ignore_comment,
    iter_preorder,
    make_parser,
    node_text,
    register_extractor,
)

# ── Tree-sitter grammar ───────────────────────────────────────────────────────

_CSHARP_LANGUAGE = _CSharpLanguage(_csharp_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _class_name_for_member(node: Any, source: bytes) -> str | None:
    """Walk up the tree to find the enclosing class/struct/interface name."""
    parent = node.parent
    while parent is not None:
        if parent.type in (
            "class_declaration",
            "struct_declaration",
            "interface_declaration",
            "record_declaration",
        ):
            name_node = child_of_type(parent, "identifier")
            if name_node is not None:
                return node_text(name_node, source)
        parent = parent.parent
    return None


def _has_modifier(node: Any, source: bytes, modifier: str) -> bool:
    """Return True if the node has the given modifier."""
    for child in node.children:
        if child.type == "modifier_list":
            for mod in child.children:
                if node_text(mod, source).strip() == modifier:
                    return True
        elif child.type in ("modifier",):
            if node_text(child, source).strip() == modifier:
                return True
    # Also check direct children for modifier keywords
    for child in node.children:
        txt = node_text(child, source).strip()
        if txt == modifier:
            return True
    return False


def _parse_params(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a C# parameter list node."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        if child.type in ("(", ")", ","):
            continue
        if child.type == "parameter":
            name: str | None = None
            type_str: str | None = None
            has_default = False
            is_params = False
            for c in child.children:
                if c.type == "identifier":
                    name = node_text(c, source)
                elif c.type in (
                    "predefined_type",
                    "identifier",
                    "generic_name",
                    "nullable_type",
                    "array_type",
                    "qualified_name",
                ):
                    if type_str is None:
                        type_str = node_text(c, source).strip()
                elif c.type in ("=", "equals_value_clause"):
                    has_default = True
                elif node_text(c, source).strip() == "params":
                    is_params = True
            if is_params:
                has_vararg = True
            positional.append(
                {"name": name or "_", "has_default": has_default, "type": type_str}
            )

    return positional, has_vararg


def _process_method(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a C# method/constructor/local function."""
    if node.type in ("method_declaration", "local_function_statement"):
        name_node = child_of_type(node, "identifier")
        if name_node is None:
            return
        name = node_text(name_node, source)

        # Return type is the type before the identifier
        return_type: str | None = None
        for c in node.children:
            if c == name_node:
                break
            txt = node_text(c, source).strip()
            if c.type not in ("modifier",) and txt not in (
                "public",
                "private",
                "protected",
                "internal",
                "static",
                "virtual",
                "override",
                "abstract",
                "sealed",
                "async",
                "new",
                "extern",
                "readonly",
                "unsafe",
                "volatile",
            ):
                if txt:
                    return_type = txt

    elif node.type == "constructor_declaration":
        name_node = child_of_type(node, "identifier")
        if name_node is None:
            return
        name = node_text(name_node, source)
        return_type = None
    else:
        return

    params_node = child_of_type(node, "parameter_list")
    positional, has_vararg = _parse_params(params_node, source)
    is_async = _has_modifier(node, source, "async")
    exported = _has_modifier(node, source, "public")
    class_name = _class_name_for_member(node, source)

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
            "exported": exported,
        }
    )


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract C# signatures using tree-sitter."""
    parser = make_parser("csharp", _CSHARP_LANGUAGE)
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
                "method_declaration",
                "constructor_declaration",
                "local_function_statement",
            ):
                _process_method(node, source, fq_file, funcs)
        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "csharp",
        _CSHARP_LANGUAGE,
        call_type="invocation_expression",
        member_map={"member_access_expression": None},
        count_args="include",
        count_types={"argument"},
    )


# ── Public extractor class ────────────────────────────────────────────────────


class CSharpExtractor:
    """Language extractor for C# (``.cs``) files."""

    language: str = "csharp"
    extensions: list[str] = [".cs"]
    supports_overloads: bool = True

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from C# files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a C# file."""
        return _extract_calls_with_tree_sitter(path)

    def async_breaks_callers(
        self, _old_sig: dict[str, Any], _new_sig: dict[str, Any]
    ) -> bool:
        """``async`` is an implementation detail; the return type is the contract."""
        return False

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a C# type string.

        C# does not have traditional union types; returns a singleton frozenset.
        """
        return frozenset({type_str.strip()})


# ── Self-registration ─────────────────────────────────

register_extractor(CSharpExtractor())
