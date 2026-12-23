"""TypeScript language extractor for ImpactGuard.

Provides signature and call-site extraction for TypeScript (``.ts``) and
TSX (``.tsx``) source files.

Extraction uses tree-sitter (``tree-sitter-typescript``).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import tree_sitter_typescript as _ts_lang
from tree_sitter import Language as _TsLanguage

from .lib.shared import (
    child_of_type,
    extract_calls_with_tree_sitter,
    make_parser,
    node_text,
    register_extractor,
    split_pipe_union_members,
)

# ── Tree-sitter grammar ───────────────────────────────────────────────────────

_TS_LANGUAGE = _TsLanguage(_ts_lang.language_typescript())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _decorator_text(decorator_node: Any, source: bytes) -> str:
    """Return the decorator name/call without the leading ``@``."""
    parts = [
        node_text(child, source)
        for child in decorator_node.children
        if child.type != "@"
    ]
    return "".join(parts)


def _extract_type_annotation(type_annotation_node: Any, source: bytes) -> str | None:
    """Return the text of a ``type_annotation`` node (skipping the ``:`` token)."""
    for child in type_annotation_node.children:
        if child.type != ":":
            return node_text(child, source).strip()
    return None


_IGNORE_RE_TS = re.compile(rb"impactguard\s*:\s*ignore", re.IGNORECASE)


def _has_ignore_comment_ts(source_bytes: bytes, lineno_0based: int) -> bool:
    """Return *True* if a ``// impactguard: ignore`` comment appears on or before the node."""
    lines = source_bytes.split(b"\n")
    for idx in (lineno_0based - 1, lineno_0based):
        if 0 <= idx < len(lines) and _IGNORE_RE_TS.search(lines[idx]):
            return True
    return False


def _parse_formal_params_ts(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a ``formal_parameters`` node into positional args and vararg flag.

    Args:
        params_node: Tree-sitter ``formal_parameters`` node, or *None*.
        source: Raw source bytes of the file.

    Returns:
        ``(positional, has_vararg)`` where each positional arg is a dict with
        ``name``, ``has_default``, and ``type`` keys.
    """
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        if child.type == "required_parameter":
            # Check for rest pattern (...name)
            if child_of_type(child, "rest_pattern") is not None:
                has_vararg = True
                continue
            # Check for default value (= token present)
            has_default = any(c.type == "=" for c in child.children)
            name, type_ = _extract_param_info_ts(child, source)
            positional.append({"name": name, "has_default": has_default, "type": type_})

        elif child.type == "optional_parameter":
            name, type_ = _extract_param_info_ts(child, source)
            positional.append({"name": name, "has_default": True, "type": type_})

    return positional, has_vararg


def _extract_param_info_ts(
    param_node: Any,
    source: bytes,
) -> tuple[str, str | None]:
    """Extract name and type from a parameter node.

    Handles both ``required_parameter`` and ``optional_parameter`` nodes.
    """
    name: str | None = None
    type_: str | None = None

    for child in param_node.children:
        if child.type == "identifier" and name is None:
            name = node_text(child, source)
        elif child.type == "type_annotation":
            type_ = _extract_type_annotation(child, source)

    return name or "unknown", type_


def _build_sig(
    name: str,
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    exported: bool,
    decorators: list[str],
    is_async: bool,
    params_node: Any | None,
    return_type_node: Any | None,
) -> dict[str, Any]:
    """Build a signature dict from parsed components."""
    positional, has_vararg = _parse_formal_params_ts(params_node, source)

    return_type: str | None = None
    if return_type_node is not None:
        return_type = _extract_type_annotation(return_type_node, source)

    if class_name:
        fqname = f"{fq_file}:{class_name}.{name}"
        display_name = f"{class_name}.{name}"
    else:
        fqname = f"{fq_file}:{name}"
        display_name = name

    return {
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
        "decorators": decorators,
        "is_async": is_async,
        "ignored": _has_ignore_comment_ts(source, node.start_point[0]),
        "exported": exported,
    }


def _process_function_declaration(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    exported: bool,
    decorators: list[str],
    funcs: list[dict[str, Any]],
) -> None:
    """Extract signature from a ``function_declaration`` node."""
    name: str | None = None
    is_async = False
    params_node = None
    return_type_node = None

    for child in node.children:
        if child.type == "identifier" and name is None:
            name = node_text(child, source)
        elif child.type == "async":
            is_async = True
        elif child.type == "formal_parameters":
            params_node = child
        elif child.type == "type_annotation":
            return_type_node = child

    if name is None:
        return

    funcs.append(
        _build_sig(
            name,
            node,
            source,
            fq_file,
            class_name,
            exported,
            decorators,
            is_async,
            params_node,
            return_type_node,
        )
    )


def _process_method_definition(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    exported: bool,
    decorators: list[str],
    funcs: list[dict[str, Any]],
) -> None:
    """Extract signature from a ``method_definition`` node."""
    name: str | None = None
    is_async = False
    params_node = None
    return_type_node = None

    for child in node.children:
        if child.type == "property_identifier" and name is None:
            name = node_text(child, source)
        elif child.type == "async":
            is_async = True
        elif child.type == "formal_parameters":
            params_node = child
        elif child.type == "type_annotation":
            return_type_node = child

    if name is None:
        return

    funcs.append(
        _build_sig(
            name,
            node,
            source,
            fq_file,
            class_name,
            exported,
            decorators,
            is_async,
            params_node,
            return_type_node,
        )
    )


def _process_arrow_function(
    arrow_node: Any,
    var_name: str,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    exported: bool,
    decorators: list[str],
    funcs: list[dict[str, Any]],
) -> None:
    """Extract signature from an ``arrow_function`` node assigned to a variable."""
    is_async = False
    params_node: Any = None
    return_type_node: Any = None
    single_param_name: str | None = None  # set for single-identifier arrow: x => expr

    for child in arrow_node.children:
        if child.type == "async":
            is_async = True
        elif child.type == "formal_parameters":
            params_node = child
        elif child.type == "type_annotation":
            return_type_node = child
        elif (
            child.type == "identifier"
            and params_node is None
            and return_type_node is None
        ):
            # Single-param arrow without parens: x => expr
            single_param_name = node_text(child, source)

    if single_param_name is not None:
        # Single identifier param path: build the signature directly
        return_type: str | None = None
        if return_type_node is not None:
            return_type = _extract_type_annotation(return_type_node, source)

        if class_name:
            fqname = f"{fq_file}:{class_name}.{var_name}"
            display_name = f"{class_name}.{var_name}"
        else:
            fqname = f"{fq_file}:{var_name}"
            display_name = var_name

        funcs.append(
            {
                "fqname": fqname,
                "name": display_name,
                "file": fq_file,
                "lineno": arrow_node.start_point[0] + 1,
                "end_lineno": arrow_node.end_point[0] + 1,
                "positional": [
                    {"name": single_param_name, "has_default": False, "type": None}
                ],
                "kwonly": [],
                "vararg": False,
                "kwarg": False,
                "class_name": class_name,
                "return_type": return_type,
                "decorators": decorators,
                "is_async": is_async,
                "ignored": _has_ignore_comment_ts(source, arrow_node.start_point[0]),
                "exported": exported,
            }
        )
    else:
        # Normal path: formal_parameters or no params at all
        funcs.append(
            _build_sig(
                var_name,
                arrow_node,
                source,
                fq_file,
                class_name,
                exported,
                decorators,
                is_async,
                params_node,
                return_type_node,
            )
        )


def _process_class_declaration(
    node: Any,
    source: bytes,
    fq_file: str,
    exported: bool,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract signatures from all methods inside a ``class_declaration`` node."""
    class_name: str | None = None
    for child in node.children:
        if child.type == "type_identifier":
            class_name = node_text(child, source)
            break

    class_body = child_of_type(node, "class_body")
    if class_body is None:
        return

    pending_decorators: list[str] = []
    for child in class_body.children:
        if child.type == "decorator":
            pending_decorators.append(_decorator_text(child, source))
        elif child.type == "method_definition":
            _process_method_definition(
                child,
                source,
                fq_file,
                class_name,
                exported,
                pending_decorators,
                funcs,
            )
            pending_decorators = []
        else:
            pending_decorators = []


def _process_variable_declarator(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    exported: bool,
    decorators: list[str],
    funcs: list[dict[str, Any]],
) -> None:
    """Extract an arrow-function or function expression from a ``variable_declarator``."""
    var_name: str | None = None
    for child in node.children:
        if child.type == "identifier" and var_name is None:
            var_name = node_text(child, source)
        elif child.type in ("arrow_function", "function"):
            if var_name is not None:
                _process_arrow_function(
                    child,
                    var_name,
                    source,
                    fq_file,
                    class_name,
                    exported,
                    decorators,
                    funcs,
                )


def _visit_node(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    exported: bool,
    pending_decorators: list[str],
    funcs: list[dict[str, Any]],
) -> None:
    """Recursively visit a tree-sitter node and collect function signatures."""
    t = node.type

    if t == "export_statement":
        # Everything inside an export_statement is exported
        for child in node.children:
            if child.type in (
                "function_declaration",
                "class_declaration",
                "lexical_declaration",
            ):
                _visit_node(
                    child,
                    source,
                    fq_file,
                    class_name,
                    True,
                    pending_decorators,
                    funcs,
                )
        return

    if t == "class_declaration":
        _process_class_declaration(node, source, fq_file, exported, funcs)
        return

    if t == "function_declaration":
        _process_function_declaration(
            node,
            source,
            fq_file,
            class_name,
            exported,
            pending_decorators,
            funcs,
        )
        return

    if t == "lexical_declaration":
        for child in node.children:
            if child.type == "variable_declarator":
                _process_variable_declarator(
                    child,
                    source,
                    fq_file,
                    class_name,
                    exported,
                    pending_decorators,
                    funcs,
                )
        return

    # Top-level program — gather pending decorators before declarations
    if t == "program":
        top_decs: list[str] = []
        for child in node.children:
            if child.type == "decorator":
                top_decs.append(_decorator_text(child, source))
            elif child.type in (
                "export_statement",
                "function_declaration",
                "class_declaration",
                "lexical_declaration",
            ):
                _visit_node(child, source, fq_file, None, False, top_decs, funcs)
                top_decs = []
            else:
                # Other nodes don't consume pending decorators, but we
                # recurse to catch nested definitions
                _visit_node(child, source, fq_file, class_name, exported, [], funcs)
                top_decs = []
        return

    # Default: recurse
    for child in node.children:
        _visit_node(child, source, fq_file, class_name, exported, [], funcs)


def _extract_with_tree_sitter(
    files: list[str],
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract TypeScript signatures using tree-sitter."""
    parser = make_parser("typescript", _TS_LANGUAGE)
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
        _visit_node(tree.root_node, source, fq_file, None, False, [], funcs)
        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(path: Path) -> list[dict[str, Any]]:
    return extract_calls_with_tree_sitter(
        path,
        "typescript",
        _TS_LANGUAGE,
        args_type="arguments",
        member_map={"member_expression": "property_identifier"},
    )


# ── Public extractor class ────────────────────────────────────────────────────


class TypeScriptExtractor:
    """Language extractor for TypeScript (``.ts``) and TSX (``.tsx``) files."""

    language: str = "typescript"
    extensions: list[str] = [".ts", ".tsx"]

    # ── LanguageExtractor protocol ────────────────────────────────────

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from TypeScript/TSX files."""
        return _extract_with_tree_sitter(files, _base_path)

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a TypeScript/TSX file."""
        return _extract_calls_with_tree_sitter(path)

    def async_breaks_callers(
        self, old_sig: dict[str, Any], new_sig: dict[str, Any]
    ) -> bool:
        """Typed on both sides, the declared ``Promise`` is the contract."""
        return not (old_sig.get("return_type") and new_sig.get("return_type"))

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse TypeScript union type syntax into member types.

        Handles ``X | Y | null | undefined`` syntax.  Each member is
        returned as-is (whitespace-stripped).
        """
        return split_pipe_union_members(type_str)


# ── Self-registration ─────────────────────────

register_extractor(TypeScriptExtractor())
