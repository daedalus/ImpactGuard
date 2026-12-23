"""Kotlin language extractor for ImpactGuard.

Provides signature and call-site extraction for Kotlin (``.kt``, ``.kts``)
source files.

Extraction uses tree-sitter (``tree-sitter-kotlin``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_kotlin as _kotlin_lang
from tree_sitter import Language as _KotlinLanguage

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

_KOTLIN_LANGUAGE = _KotlinLanguage(_kotlin_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _has_modifier(node: Any, source: bytes, modifier: str) -> bool:
    """Return True if the node has the given modifier."""
    for child in node.children:
        if child.type == "modifiers":
            for mod in child.children:
                if node_text(mod, source).strip() == modifier:
                    return True
        elif child.type in (
            "modifier",
            "visibility_modifier",
            "function_modifier",
            "parameter_modifier",
        ):
            if node_text(child, source).strip() == modifier:
                return True
    return False


def _class_name_for_method(node: Any, source: bytes) -> str | None:
    """Walk up the tree to find the enclosing class name."""
    parent = node.parent
    while parent is not None:
        if parent.type == "class_declaration":
            name_node = child_of_type(parent, "type_identifier", "identifier")
            if name_node is not None:
                return node_text(name_node, source)
        parent = parent.parent
    return None


def _parse_function_params(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a Kotlin ``function_value_parameters`` node."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    is_vararg = False
    for child in params_node.children:
        # Modifiers and defaults are siblings of the parameter they belong to.
        if child.type == "parameter_modifiers":
            is_vararg = _has_modifier(child, source, "vararg")
        elif child.type == "=" and positional:
            positional[-1]["has_default"] = True
        elif child.type == "parameter":
            name_node = child_of_type(child, "identifier")
            name = node_text(name_node, source) if name_node else "_"
            type_node = child_of_type(
                child, "type_reference", "nullable_type", "user_type"
            )
            type_str: str | None = None
            if type_node is not None:
                type_str = node_text(type_node, source).strip()
            has_vararg = has_vararg or is_vararg
            positional.append(
                {
                    "name": name,
                    "has_default": is_vararg,  # a vararg may be left empty
                    "type": type_str,
                    "variadic": is_vararg,
                }
            )
            is_vararg = False

    return positional, has_vararg


def _process_function(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a Kotlin function declaration."""
    name_node = child_of_type(node, "identifier")
    if name_node is None:
        return

    name = node_text(name_node, source)
    params_node = child_of_type(node, "function_value_parameters")
    positional, has_vararg = _parse_function_params(params_node, source)

    # Return type
    return_type: str | None = None
    colon_seen = False
    for child in node.children:
        if child.type == ":":
            colon_seen = True
        elif colon_seen and child.type in (
            "type_reference",
            "nullable_type",
            "user_type",
            "function_type",
        ):
            return_type = node_text(child, source).strip()
            break

    is_async = _has_modifier(node, source, "suspend")

    # Kotlin is public by default; private/internal/protected → not exported
    not_exported = any(
        _has_modifier(node, source, m) for m in ("private", "internal", "protected")
    )
    exported = not not_exported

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
            "exported": exported,
        }
    )


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract Kotlin signatures using tree-sitter."""
    parser = make_parser("kotlin", _KOTLIN_LANGUAGE)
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
            if node.type in ("function_declaration", "anonymous_function"):
                _process_function(node, source, fq_file, funcs)
        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "kotlin",
        _KOTLIN_LANGUAGE,
        args_type="call_suffix",
        member_map={"navigation_expression": None},
        count_args="include",
        count_types={"value_argument"},
    )


# ── Public extractor class ────────────────────────────────────────────────────


class KotlinExtractor:
    """Language extractor for Kotlin (``.kt``, ``.kts``) files."""

    language: str = "kotlin"
    extensions: list[str] = [".kt", ".kts"]
    supports_overloads: bool = True

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Kotlin files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Kotlin file."""
        return _extract_calls_with_tree_sitter(path)

    def async_breaks_callers(
        self, _old_sig: dict[str, Any], new_sig: dict[str, Any]
    ) -> bool:
        """Only gaining ``suspend`` breaks: async code can call a plain function."""
        return bool(new_sig["is_async"])

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Kotlin type string into member types.

        Splits on ``|`` (nullable ``T?`` becomes ``T | null``).
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────────────────────

register_extractor(KotlinExtractor())
