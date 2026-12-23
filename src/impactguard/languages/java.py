"""Java language extractor for ImpactGuard.

Provides signature and call-site extraction for Java (``.java``) source files.

Extraction uses tree-sitter (``tree-sitter-java``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_java as _java_lang
from tree_sitter import Language as _JavaLanguage

from .lib.shared import (
    child_of_type,
    extract_calls_with_tree_sitter,
    has_ignore_comment,
    make_parser,
    make_signature_dict,
    node_text,
    register_extractor,
    split_pipe_union_members,
)

# ── Tree-sitter grammar ───────────────────────────────────────────────────────

_JAVA_LANGUAGE = _JavaLanguage(_java_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _parse_formal_params(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a ``formal_parameters`` node into positional args and vararg flag."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        if child.type == "formal_parameter":
            name_node = None
            type_node = None
            for c in child.children:
                if c.type == "identifier":
                    name_node = c
                elif c.type not in ("variable_modifier", ",", ";"):
                    if type_node is None:
                        type_node = c
            name = node_text(name_node, source) if name_node else "unknown"
            type_str = node_text(type_node, source).strip() if type_node else None
            positional.append({"name": name, "has_default": False, "type": type_str})

        elif child.type == "spread_parameter":
            # vararg: int... args
            has_vararg = True
            name_node = child_of_type(child, "variable_declarator")
            if name_node is None:
                # last child is usually the identifier
                for c in reversed(child.children):
                    if c.type == "identifier":
                        name_node = c
                        break
            # Don't add as positional; just mark vararg

    return positional, has_vararg


def _extract_class_methods(
    class_body: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Walk a class_body and extract method_declaration nodes."""
    for child in class_body.children:
        if child.type == "method_declaration":
            _process_method(child, source, fq_file, class_name, funcs)
        elif child.type == "constructor_declaration":
            _process_method(child, source, fq_file, class_name, funcs)
        elif child.type in (
            "class_declaration",
            "interface_declaration",
            "enum_declaration",
        ):
            # Nested types — recurse
            _process_type_decl(child, source, fq_file, funcs)


def _is_public_method(node: Any, source: bytes) -> bool:
    """Check if a method declaration has the 'public' modifier."""
    for child in node.children:
        if child.type == "modifiers":
            text = node_text(child, source)
            return "public" in text.split()
    return False


def _process_method(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a method_declaration or constructor_declaration."""
    name: str | None = None
    params_node = None
    return_type_node = None
    is_constructor = node.type == "constructor_declaration"

    # Check if method is public
    is_public = _is_public_method(node, source)

    for child in node.children:
        if child.type == "identifier" and name is None:
            name = node_text(child, source)
        elif child.type == "formal_parameters":
            params_node = child
        elif (
            child.type
            not in (
                "modifiers",
                "identifier",
                "formal_parameters",
                "block",
                "throws",
                "type_parameters",
                ";",
                "{",
                "}",
            )
            and return_type_node is None
            and not is_constructor
        ):
            # The return type is the first non-modifier, non-name child
            return_type_node = child

    if name is None:
        return

    positional, has_vararg = _parse_formal_params(params_node, source)
    return_type: str | None = None
    if return_type_node is not None:
        return_type = node_text(return_type_node, source).strip()

    if class_name:
        fqname = f"{fq_file}:{class_name}.{name}"
        display_name = f"{class_name}.{name}"
    else:
        fqname = f"{fq_file}:{name}"
        display_name = name

    funcs.append(
        make_signature_dict(
            fqname=fqname,
            display_name=display_name,
            file=fq_file,
            lineno=node.start_point[0] + 1,
            end_lineno=node.end_point[0] + 1,
            positional=positional,
            has_vararg=has_vararg,
            class_name=class_name,
            return_type=return_type,
            is_async=False,
            ignored=has_ignore_comment(source, node.start_point[0]),
            exported=is_public,
        )
    )


def _process_type_decl(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract methods from a class/interface/enum declaration."""
    class_name: str | None = None
    for child in node.children:
        if child.type in ("identifier", "type_identifier") and class_name is None:
            class_name = node_text(child, source)

    body = child_of_type(node, "class_body", "interface_body", "enum_body")
    if body is not None:
        _extract_class_methods(body, source, fq_file, class_name, funcs)


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract Java signatures using tree-sitter."""
    parser = make_parser("Java", _JAVA_LANGUAGE)
    all_funcs: list[dict[str, Any]] = []

    for f in files:
        path = Path(f)
        try:
            source = path.read_bytes()
        except OSError:
            continue

        tree = parser.parse(source)
        fq_file = path.name
        funcs: list[dict[str, Any]] = []

        for child in tree.root_node.children:
            if child.type in (
                "class_declaration",
                "interface_declaration",
                "enum_declaration",
            ):
                _process_type_decl(child, source, fq_file, funcs)

        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "Java",
        _JAVA_LANGUAGE,
        call_type="method_invocation",
        name_on_call=True,
    )


# ── Public extractor class ────────────────────────────────────────────────────


class JavaExtractor:
    """Language extractor for Java (``.java``) files."""

    language: str = "java"
    extensions: list[str] = [".java"]
    supports_overloads: bool = True

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Java files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Java file."""
        return _extract_calls_with_tree_sitter(path)

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Java type string into member types.

        Java does not have union types natively; returns a singleton frozenset
        unless the type contains ``|`` (as used in multi-catch clauses).
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────────────────────────────

register_extractor(JavaExtractor())
