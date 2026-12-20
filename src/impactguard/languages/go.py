"""Go language extractor for ImpactGuard.

Provides signature and call-site extraction for Go (``.go``) source files.

Extraction uses tree-sitter (``tree-sitter-go``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_go as _go_lang
from tree_sitter import Language as _GoLanguage

from .lib.shared import (
    extract_calls_with_tree_sitter,
    has_ignore_comment,
    make_parser,
    node_text,
    register_extractor,
    split_pipe_union_members,
)

# ── Tree-sitter grammar ───────────────────────────────────────────────────────

_GO_LANGUAGE = _GoLanguage(_go_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _parse_parameter_list(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a Go ``parameter_list`` node into positional args and variadic flag."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        if child.type == "parameter_declaration":
            # May have one or more identifiers followed by a type
            names: list[str] = []
            type_node = None
            for c in child.children:
                if c.type == "identifier":
                    names.append(node_text(c, source))
                elif c.type not in (",", "(", ")"):
                    type_node = c
            type_str = node_text(type_node, source).strip() if type_node else None
            for name in names:
                positional.append(
                    {"name": name, "has_default": False, "type": type_str}
                )
            if not names and type_node is not None:
                # Unnamed parameter
                positional.append({"name": "_", "has_default": False, "type": type_str})

        elif child.type == "variadic_parameter_declaration":
            has_vararg = True
            # Don't add to positional; just mark the flag

    return positional, has_vararg


def _receiver_type(receiver_node: Any, source: bytes) -> str | None:
    """Extract the receiver type name from a receiver parameter list."""
    for child in receiver_node.children:
        if child.type == "parameter_declaration":
            for c in child.children:
                if c.type in ("type_identifier", "pointer_type"):
                    text = node_text(c, source)
                    return text.lstrip("*").strip()
    return None


def _process_function(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a ``function_declaration`` node."""
    name: str | None = None
    params_node = None
    result_node = None

    for child in node.children:
        if child.type == "identifier" and name is None:
            name = node_text(child, source)
        elif child.type == "parameter_list" and params_node is None:
            params_node = child
        elif (
            child.type
            in (
                "type_identifier",
                "pointer_type",
                "parameter_list",
                "map_type",
                "slice_type",
                "array_type",
                "interface_type",
                "qualified_type",
                "generic_type",
            )
            and result_node is None
        ):
            # Result type — appears after the parameter list
            if params_node is not None:
                result_node = child

    if name is None:
        return

    positional, has_vararg = _parse_parameter_list(params_node, source)
    return_type: str | None = None
    if result_node is not None:
        return_type = node_text(result_node, source).strip()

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
            "return_type": return_type,
            "decorators": [],
            "is_async": False,
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": bool(name and name[0].isupper()),
        }
    )


def _classify_method_child(child: Any, source: bytes, state: dict[str, Any]) -> None:
    ct = child.type
    if ct == "parameter_list":
        if state["receiver_node"] is None and state["name"] is None:
            state["receiver_node"] = child
        elif len(state["params_nodes"]) == 0:
            state["params_nodes"].append(child)
        else:
            state["result_node"] = child
    elif ct == "field_identifier" and state["name"] is None:
        state["name"] = node_text(child, source)
    elif (
        ct
        in (
            "type_identifier",
            "pointer_type",
            "map_type",
            "slice_type",
            "qualified_type",
        )
        and state["result_node"] is None
    ):
        if state["params_nodes"]:
            state["result_node"] = child


def _process_method(
    node: Any,
    source: bytes,
    fq_file: str,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a ``method_declaration`` node."""
    state: dict[str, Any] = {
        "receiver_node": None,
        "name": None,
        "params_nodes": [],
        "result_node": None,
    }
    for child in node.children:
        _classify_method_child(child, source, state)

    name = state["name"]
    if name is None:
        return

    receiver_node = state["receiver_node"]
    params_nodes = state["params_nodes"]
    result_node = state["result_node"]

    receiver_type = _receiver_type(receiver_node, source) if receiver_node else None
    params_node = params_nodes[0] if params_nodes else None
    positional, has_vararg = _parse_parameter_list(params_node, source)
    return_type = (
        node_text(result_node, source).strip() if result_node is not None else None
    )

    if receiver_type:
        fqname = f"{fq_file}:{receiver_type}.{name}"
        display_name = f"{receiver_type}.{name}"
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
            "class_name": receiver_type,
            "return_type": return_type,
            "decorators": [],
            "is_async": False,
            "ignored": has_ignore_comment(source, node.start_point[0]),
            "exported": bool(name and name[0].isupper()),
        }
    )


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract Go signatures using tree-sitter."""
    parser = make_parser("Go", _GO_LANGUAGE)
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

        for child in tree.root_node.children:
            if child.type == "function_declaration":
                _process_function(child, source, fq_file, funcs)
            elif child.type == "method_declaration":
                _process_method(child, source, fq_file, funcs)

        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "Go",
        _GO_LANGUAGE,
        member_map={"selector_expression": "field_identifier"},
    )


# ── Public extractor class ────────────────────────────────────────────────────


class GoExtractor:
    """Language extractor for Go (``.go``) files."""

    language: str = "go"
    extensions: list[str] = [".go"]

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from Go files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a Go file."""
        return _extract_calls_with_tree_sitter(path)

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a Go type string into member types.

        Go does not have union types; returns a singleton frozenset.
        Interface unions (``A | B``) introduced in Go 1.18 generics are handled
        by splitting on ``|``.
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────────────

register_extractor(GoExtractor())
