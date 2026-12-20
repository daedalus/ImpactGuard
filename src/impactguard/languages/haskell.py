"""Haskell language extractor for ImpactGuard.

Provides signature and call-site extraction for Haskell (``.hs``, ``.lhs``)
source files.

Extraction uses tree-sitter (``tree-sitter-haskell``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_haskell as _haskell_lang
from tree_sitter import Language as _HaskellLanguage

from .lib.shared import (
    extract_calls_with_tree_sitter,
    has_ignore_comment,
    iter_preorder,
    make_parser,
    node_text,
    register_extractor,
)

# ── Tree-sitter grammar ───────────────────────────────────────────────────────

_HASKELL_LANGUAGE = _HaskellLanguage(_haskell_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _process_function(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
    type_sigs: dict[str, str],
) -> None:
    """Extract a signature from a Haskell function binding."""
    name_node = node.children[0] if node.children else None
    if name_node is None:
        return

    if name_node.type not in ("variable", "operator"):
        return

    name = node_text(name_node, source)
    return_type = type_sigs.get(name)

    positional: list[dict[str, Any]] = []
    # Patterns after the name are positional parameters
    for c in node.children[1:]:
        if c.type in ("=", "where", "guards"):
            break
        if c.type not in ("|",):
            txt = node_text(c, source).strip()
            if txt:
                positional.append({"name": txt, "has_default": False, "type": None})

    funcs.append(
        {
            "fqname": f"{fq_file}:{name}",
            "name": name,
            "file": fq_file,
            "lineno": node.start_point[0] + 1,
            "end_lineno": node.end_point[0] + 1,
            "positional": positional,
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
            "class_name": None,
            "return_type": return_type,
            "decorators": [],
            "is_async": False,
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": True,
        }
    )


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract Haskell signatures using tree-sitter."""
    parser = make_parser("haskell", _HASKELL_LANGUAGE)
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

        # First pass: collect type signatures
        type_sigs: dict[str, str] = {}

        # Iterative walks (not recursion): deeply nested expressions in
        # generated code would otherwise overflow the Python stack.
        for node in iter_preorder(tree.root_node):
            if node.type == "type_signature":
                # name :: Type
                parts = node_text(node, source).split("::", 1)
                if len(parts) == 2:
                    type_sigs[parts[0].strip()] = parts[1].strip()

        seen: set[str] = set()

        for node in iter_preorder(tree.root_node):
            if node.type in ("function", "bind", "top_splice"):
                _process_function(node, source, fq_file, funcs, type_sigs)

        # Deduplicate (multiple equations for same function)
        for sig in funcs:
            if sig["fqname"] not in seen:
                seen.add(sig["fqname"])
                all_funcs.append(sig)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "haskell",
        _HASKELL_LANGUAGE,
        call_type="apply",
        ident_type="variable",
        count_args="arithmetic",
    )


# ── Public extractor class ────────────────────────────────────────────────────


class HaskellExtractor:
    """Language extractor for Haskell (``.hs``, ``.lhs``) files."""

    language: str = "haskell"
    extensions: list[str] = [".hs", ".lhs"]

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Haskell files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Haskell file."""
        return _extract_calls_with_tree_sitter(path)

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Haskell type string into member types.

        Splits on ``->`` for function types or ``|`` for sum types.
        """
        s = type_str.strip()
        if "|" in s:
            return frozenset(p.strip() for p in s.split("|"))
        if "->" in s:
            return frozenset(p.strip() for p in s.split("->"))
        return frozenset({s})


# ── Self-registration ─────────────────────────

register_extractor(HaskellExtractor())
