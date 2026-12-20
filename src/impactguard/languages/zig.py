"""Zig language extractor for ImpactGuard.

Provides signature and call-site extraction for Zig (``.zig``) source files.

Extraction uses tree-sitter (``tree-sitter-zig``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_zig as _zig_lang
from tree_sitter import Language as _ZigLanguage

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

_ZIG_LANGUAGE = _ZigLanguage(_zig_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _parse_params(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a Zig parameter list node."""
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
            colon_seen = False
            for c in child.children:
                if c.type == "identifier" and not colon_seen:
                    name = node_text(c, source)
                elif c.type == ":":
                    colon_seen = True
                elif colon_seen and type_str is None:
                    type_str = node_text(c, source).strip()
            positional.append(
                {"name": name or "_", "has_default": False, "type": type_str}
            )
        elif child.type == "varargs_parameter":
            has_vararg = True

    return positional, has_vararg


def _node_has_text(node: Any, source: bytes, text: str) -> bool:
    return node_text(node, source).strip() == text


def _is_pub(node: Any, source: bytes) -> bool:
    parent = node.parent
    if parent is not None:
        for c in parent.children:
            if c.type == "pub" or _node_has_text(c, source, "pub"):
                return True
    for c in node.children:
        if _node_has_text(c, source, "pub"):
            return True
    return False


def _has_async(node: Any, source: bytes) -> bool:
    for c in node.children:
        if _node_has_text(c, source, "async"):
            return True
    return False


def _return_type(node: Any, source: bytes) -> str | None:
    params_done = False
    for c in node.children:
        if c.type in ("fn_params", "param_list"):
            params_done = True
        elif params_done and c.type not in ("fn", "identifier", "{", ";"):
            txt = node_text(c, source).strip()
            if txt and txt not in (
                "pub",
                "async",
                "extern",
                "export",
                "inline",
                "noinline",
            ):
                return txt
    return None


def _process_function(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a Zig function declaration."""
    name_node = child_of_type(node, "identifier")
    if name_node is None:
        return

    name = node_text(name_node, source)
    params_node = child_of_type(node, "fn_params", "param_list")
    positional, has_vararg = _parse_params(params_node, source)

    funcs.append(
        {
            "fqname": f"{fq_file}:{name}",
            "name": name,
            "file": fq_file,
            "lineno": node.start_point[0] + 1,
            "end_lineno": node.end_point[0] + 1,
            "positional": positional,
            "kwonly": [],
            "vararg": has_vararg,
            "kwarg": False,
            "class_name": None,
            "return_type": _return_type(node, source),
            "decorators": [],
            "is_async": _has_async(node, source),
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": _is_pub(node, source),
        }
    )


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract Zig signatures using tree-sitter."""
    parser = make_parser("zig", _ZIG_LANGUAGE)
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
            if node.type in ("fn_decl", "function_declaration", "function_definition"):
                _process_function(node, source, fq_file, funcs)
        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "zig",
        _ZIG_LANGUAGE,
        member_map={"field_access": None},
    )


# ── Public extractor class ────────────────────────────────────────────────────


class ZigExtractor:
    """Language extractor for Zig (``.zig``) files."""

    language: str = "zig"
    extensions: list[str] = [".zig"]

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Zig files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Zig file."""
        return _extract_calls_with_tree_sitter(path)

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Zig type string into member types.

        Splits on `` | `` for tagged union types.
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────────────

register_extractor(ZigExtractor())
