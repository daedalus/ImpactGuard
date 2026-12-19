"""Ruby language extractor for ImpactGuard.

Provides signature and call-site extraction for Ruby (``.rb``) source files.

Extraction uses tree-sitter (``tree-sitter-ruby``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_ruby as _ruby_lang
from tree_sitter import Language as _RubyLanguage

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

_RUBY_LANGUAGE = _RubyLanguage(_ruby_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _parse_method_parameters(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a Ruby ``method_parameters`` node into positional args and splat flag."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        t = child.type
        if t == "identifier":
            positional.append(
                {
                    "name": node_text(child, source),
                    "has_default": False,
                    "type": None,
                }
            )
        elif t == "optional_parameter":
            name_node = child_of_type(child, "identifier")
            name = node_text(name_node, source) if name_node else "unknown"
            positional.append({"name": name, "has_default": True, "type": None})
        elif t == "splat_parameter":
            has_vararg = True
        elif t == "hash_splat_parameter":
            # **kwargs equivalent — not vararg in Python sense but we flag it
            pass
        elif t == "block_parameter":
            # &block — skip
            pass
        elif t == "keyword_parameter":
            # name: or name: default
            name_node = child_of_type(child, "identifier")
            name = node_text(name_node, source) if name_node else "unknown"
            has_default = any(
                c.type not in ("identifier", ":", ",") for c in child.children
            )
            positional.append({"name": name, "has_default": has_default, "type": None})

    return positional, has_vararg


def _process_method(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a ``method`` node."""
    name: str | None = None
    params_node = None

    for child in node.children:
        if child.type == "identifier" and name is None:
            name = node_text(child, source)
        elif child.type == "method_parameters":
            params_node = child

    if name is None:
        return

    positional, has_vararg = _parse_method_parameters(params_node, source)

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
            "return_type": None,  # Ruby has no type annotations in standard syntax
            "decorators": [],
            "is_async": False,
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": True,
        }
    )


def _process_singleton_method(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a ``singleton_method`` (``def self.name``) node."""
    name: str | None = None
    params_node = None

    for child in node.children:
        if child.type == "identifier" and name is None:
            # The first identifier after '.' is the method name
            # We skip 'self' node (type "self"), then '.', then get the name
            pass
        elif child.type == "method_parameters":
            params_node = child

    # Walk children specifically: self . name params body end
    children_types = [(c.type, c) for c in node.children]
    dot_seen = False
    for ctype, child in children_types:
        if ctype == ".":
            dot_seen = True
        elif dot_seen and ctype == "identifier" and name is None:
            name = node_text(child, source)

    if name is None:
        return

    positional, has_vararg = _parse_method_parameters(params_node, source)
    prefix = f"{class_name}." if class_name else ""

    funcs.append(
        {
            "fqname": f"{fq_file}:{prefix}{name}",
            "name": f"{prefix}{name}",
            "file": fq_file,
            "lineno": node.start_point[0] + 1,
            "end_lineno": node.end_point[0] + 1,
            "positional": positional,
            "kwonly": [],
            "vararg": has_vararg,
            "kwarg": False,
            "class_name": class_name,
            "return_type": None,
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
    """Extract Ruby signatures using tree-sitter."""
    parser = make_parser("ruby", _RUBY_LANGUAGE)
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

        def visit(node: Any, class_name: str | None = None) -> None:
            t = node.type
            if t == "method":
                _process_method(node, source, fq_file, class_name, funcs)
            elif t == "singleton_method":
                _process_singleton_method(node, source, fq_file, class_name, funcs)
            elif t == "class":
                # Extract class name
                cn: str | None = None
                for child in node.children:
                    if child.type == "constant":
                        cn = node_text(child, source)
                        break
                body = child_of_type(node, "body_statement")
                if body is not None:
                    for child in body.children:
                        visit(child, cn)
            elif t == "module":
                mn: str | None = None
                for child in node.children:
                    if child.type == "constant":
                        mn = node_text(child, source)
                        break
                body = child_of_type(node, "body_statement")
                if body is not None:
                    for child in body.children:
                        visit(child, mn)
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
        "ruby",
        _RUBY_LANGUAGE,
        call_type="call",
        name_on_call=True,
        fallback_ident=True,
    )


# ── Public extractor class ────────────────────────────────────────────────────


class RubyExtractor:
    """Language extractor for Ruby (``.rb``) files."""

    language: str = "ruby"
    extensions: list[str] = [".rb"]

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Ruby files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Ruby file."""
        return _extract_calls_with_tree_sitter(path)

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Ruby type string into member types.

        Ruby does not have union types; returns a singleton frozenset.
        Type unions written with ``|`` (e.g. in Sorbet/RBS annotations) are
        split by ``|``.
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────────────

register_extractor(RubyExtractor())
