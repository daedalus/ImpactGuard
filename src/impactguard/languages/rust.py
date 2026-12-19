"""Rust language extractor for ImpactGuard.

Provides signature and call-site extraction for Rust (``.rs``) source files.

Extraction uses tree-sitter (``tree-sitter-rust``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_rust as _rust_lang
from tree_sitter import Language as _RustLanguage

from .lib.shared import (
    child_of_type,
    extract_calls_with_tree_sitter,
    has_ignore_comment,
    make_parser,
    node_text,
    register_extractor,
    split_pipe_union_members,
)

# ── Tree-sitter grammar ───────────────────────────────────────────────────────

_RUST_LANGUAGE = _RustLanguage(_rust_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _is_pub(node: Any, source: bytes) -> bool:
    """Return True if the node has a ``pub`` visibility modifier."""
    vis = child_of_type(node, "visibility_modifier")
    if vis is None:
        return False
    return node_text(vis, source).startswith("pub")


def _parse_parameters(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a Rust ``parameters`` node into positional args and vararg flag."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        if child.type == "parameter":
            name: str | None = None
            type_node = None
            colon_seen = False
            for c in child.children:
                if c.type == "identifier" and not colon_seen:
                    name = node_text(c, source)
                elif c.type == ":":
                    colon_seen = True
                elif colon_seen and type_node is None:
                    type_node = c
            type_str = node_text(type_node, source).strip() if type_node else None
            positional.append(
                {
                    "name": name or "unknown",
                    "has_default": False,
                    "type": type_str,
                }
            )
        elif child.type == "self_parameter":
            # &self, &mut self, self — skip as a positional but don't count as vararg
            pass
        elif child.type == "variadic_parameter":
            has_vararg = True

    return positional, has_vararg


def _return_type_text(node: Any, source: bytes) -> str | None:
    """Extract the return type from a function_item or function_signature_item."""
    # The return type appears after the '->' token
    arrow_seen = False
    for child in node.children:
        if child.type == "->":
            arrow_seen = True
        elif arrow_seen and child.type not in ("block", ";"):
            return node_text(child, source).strip()
    return None


def _process_function(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a ``function_item`` or ``function_signature_item``."""
    name_node = child_of_type(node, "identifier")
    if name_node is None:
        return

    name = node_text(name_node, source)
    params_node = child_of_type(node, "parameters")
    positional, has_vararg = _parse_parameters(params_node, source)
    return_type = _return_type_text(node, source)
    is_pub = _is_pub(node, source)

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
            "is_async": False,
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": is_pub,
        }
    )


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract Rust signatures using tree-sitter."""
    parser = make_parser("rust", _RUST_LANGUAGE)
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

        def visit(
            node: Any,
            class_name: str | None = None,
            _source: bytes = source,
            _fq_file: str = fq_file,
            _funcs: list[dict[str, Any]] = funcs,
        ) -> None:
            t = node.type
            if t == "function_item":
                _process_function(node, _source, _fq_file, class_name, _funcs)
            elif t == "function_signature_item":
                _process_function(node, _source, _fq_file, class_name, _funcs)
            elif t in ("impl_item", "trait_item"):
                # Determine the type name for impl/trait
                type_name: str | None = None
                for child in node.children:
                    if child.type in ("type_identifier",) and type_name is None:
                        type_name = node_text(child, _source)
                decl_list = child_of_type(node, "declaration_list")
                if decl_list is not None:
                    for child in decl_list.children:
                        visit(child, type_name)
            else:
                for child in node.children:
                    visit(child, class_name)

        visit(tree.root_node)
        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "rust",
        _RUST_LANGUAGE,
        args_type="arguments",
        member_map={
            "field_expression": "field_identifier",
            "scoped_identifier": None,
        },
    )


# ── Public extractor class ────────────────────────────────────────────────────


class RustExtractor:
    """Language extractor for Rust (``.rs``) files."""

    language: str = "rust"
    extensions: list[str] = [".rs"]

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Rust files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Rust file."""
        return _extract_calls_with_tree_sitter(path)

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Rust type string into member types.

        Rust does not have union types in the traditional sense; returns a
        singleton frozenset.  If ``|`` appears (e.g. in pattern matching
        contexts), each branch is returned as a separate member.
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────

register_extractor(RustExtractor())
