"""C and C++ language extractor for ImpactGuard.

Provides signature and call-site extraction for C (``.c``, ``.h``) and
C++ (``.cpp``, ``.hpp``, ``.cc``, ``.cxx``, ``.hxx``) source files.

Extraction uses tree-sitter (``tree-sitter-c`` and ``tree-sitter-cpp``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import tree_sitter_c as _c_lang
import tree_sitter_cpp as _cpp_lang
from tree_sitter import Language as _TsLanguage

from .lib.shared import (
    child_of_type,
    extract_calls_with_tree_sitter,
    has_ignore_comment,
    make_parser,
    node_text,
    register_extractor,
)

# ── Tree-sitter grammars ─────────────────────────────────────────────────────

_C_LANGUAGE = _TsLanguage(_c_lang.language())
_CPP_LANGUAGE = _TsLanguage(_cpp_lang.language())


# ── Tree-sitter helpers ───────────────────────────────────────────────────────


def _parse_parameter_list(
    params_node: Any | None,
    source: bytes,
) -> tuple[list[dict[str, Any]], bool]:
    """Parse a C/C++ ``parameter_list`` node into positional args and vararg flag."""
    positional: list[dict[str, Any]] = []
    has_vararg = False

    if params_node is None:
        return positional, has_vararg

    for child in params_node.children:
        if child.type == "parameter_declaration":
            # Find the declarator (name) and type
            name: str | None = None
            type_parts: list[str] = []
            for c in child.children:
                if c.type in ("identifier",):
                    name = node_text(c, source)
                elif c.type == "pointer_declarator":
                    # *name
                    inner = child_of_type(c, "identifier")
                    if inner is not None:
                        name = node_text(inner, source)
                    type_parts.append("*")
                elif c.type not in (",", "(", ")", ";"):
                    type_parts.append(node_text(c, source).strip())
            type_str = " ".join(t for t in type_parts if t) or None
            positional.append(
                {
                    "name": name or "_",
                    "has_default": False,
                    "type": type_str,
                }
            )
        elif child.type == "variadic_parameter":
            has_vararg = True

    return positional, has_vararg


def _extract_return_type(node: Any, source: bytes) -> str | None:
    """Extract return type from a function_definition or declaration node."""
    # In C/C++ AST: the type specifier(s) appear before the function_declarator
    type_parts: list[str] = []
    for child in node.children:
        if child.type == "function_declarator":
            break
        if child.type not in ("{", "}", ";", "template_declaration"):
            text = node_text(child, source).strip()
            if text:
                type_parts.append(text)
    return " ".join(type_parts) or None


def _process_function_def(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a signature from a ``function_definition`` node (C/C++)."""
    func_decl = child_of_type(node, "function_declarator")
    if func_decl is None:
        return

    name_node = child_of_type(
        func_decl,
        "identifier",
        "field_identifier",
        "qualified_identifier",
        "destructor_name",
    )
    if name_node is None:
        return

    # For qualified names (A::B), take the last component
    name_text = node_text(name_node, source)
    if "::" in name_text:
        name_text = name_text.rsplit("::", 1)[-1]

    params_node = child_of_type(func_decl, "parameter_list")
    positional, has_vararg = _parse_parameter_list(params_node, source)
    return_type = _extract_return_type(node, source)

    if class_name:
        fqname = f"{fq_file}:{class_name}.{name_text}"
        display_name = f"{class_name}.{name_text}"
    else:
        fqname = f"{fq_file}:{name_text}"
        display_name = name_text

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
            "exported": True,
        }
    )


def _process_declaration(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Extract a function signature from a C/C++ declaration (prototype) node."""
    func_decl = child_of_type(node, "function_declarator")
    if func_decl is None:
        return

    name_node = child_of_type(func_decl, "identifier", "field_identifier")
    if name_node is None:
        return

    name_text = node_text(name_node, source)
    params_node = child_of_type(func_decl, "parameter_list")
    positional, has_vararg = _parse_parameter_list(params_node, source)
    return_type = _extract_return_type(node, source)

    if class_name:
        fqname = f"{fq_file}:{class_name}.{name_text}"
        display_name = f"{class_name}.{name_text}"
    else:
        fqname = f"{fq_file}:{name_text}"
        display_name = name_text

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
            "exported": True,
        }
    )


def _visit_node(
    node: Any,
    source: bytes,
    fq_file: str,
    class_name: str | None,
    funcs: list[dict[str, Any]],
) -> None:
    """Recursively visit a C/C++ tree-sitter node and collect signatures."""
    t = node.type

    if t == "function_definition":
        _process_function_def(node, source, fq_file, class_name, funcs)
        return

    if t == "declaration":
        _process_declaration(node, source, fq_file, class_name, funcs)
        return

    if t == "class_specifier":
        # Extract class name
        cn: str | None = None
        for child in node.children:
            if child.type == "type_identifier":
                cn = node_text(child, source)
                break
        body = child_of_type(node, "field_declaration_list")
        if body is not None:
            for child in body.children:
                _visit_node(child, source, fq_file, cn, funcs)
        return

    if t == "field_declaration":
        # C++ method declarations inside class body
        func_decl = child_of_type(node, "function_declarator")
        if func_decl is not None:
            _process_declaration(node, source, fq_file, class_name, funcs)
        return

    if t == "template_declaration":
        # Unwrap template and recurse
        for child in node.children:
            if child.type in ("function_definition", "declaration", "class_specifier"):
                _visit_node(child, source, fq_file, class_name, funcs)
        return

    # Default: recurse into all children
    for child in node.children:
        _visit_node(child, source, fq_file, class_name, funcs)


def _extract_with_tree_sitter(
    files: list[str],
    use_cpp: bool,
    _base_path: str | None = None,
) -> list[dict[str, Any]]:
    """Extract C or C++ signatures using tree-sitter."""
    if use_cpp:
        parser = make_parser("C++", _CPP_LANGUAGE)
    else:
        parser = make_parser("C", _C_LANGUAGE)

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
        _visit_node(tree.root_node, source, fq_file, None, funcs)
        all_funcs.extend(funcs)

    all_funcs.sort(key=lambda x: x["fqname"])
    return all_funcs


def _extract_calls_with_tree_sitter(
    path: Path,
    use_cpp: bool,
) -> list[dict[str, Any]]:
    lang_name = "C++" if use_cpp else "C"
    lang_obj = _CPP_LANGUAGE if use_cpp else _C_LANGUAGE
    return extract_calls_with_tree_sitter(
        path,
        lang_name,
        lang_obj,
        member_map={
            "field_expression": "field_identifier",
            "qualified_identifier": None,
        },
    )


# ── C++ extensions ─────────────────────────────────────────────────────────────

_C_EXTENSIONS = [".c", ".h"]
_CPP_EXTENSIONS = [".cpp", ".hpp", ".cc", ".cxx", ".hxx"]


# ── Public extractor classes ──────────────────────────────────────────────────


class _BaseCStyleExtractor:
    """Shared implementation for C-family extractors."""

    language: str
    extensions: list[str]
    _use_cpp: bool

    def extract_signatures(
        self,
        files: list[str],
        _base_path: str | None = None,
    ) -> list[dict[str, Any]]:
        """Extract signatures from source files."""
        return _extract_with_tree_sitter(
            files, use_cpp=self._use_cpp, _base_path=_base_path
        )

    def extract_calls(self, path: Path) -> list[dict[str, Any]]:
        """Extract call sites from a source file."""
        return _extract_calls_with_tree_sitter(path, use_cpp=self._use_cpp)

    def parse_union_members(self, type_str: str) -> frozenset[str]:
        """Parse a type string into member types (scalar — returns singleton)."""
        return frozenset({type_str.strip()})


class CExtractor(_BaseCStyleExtractor):
    """Language extractor for C (``.c``, ``.h``) files."""

    language: str = "c"
    extensions: list[str] = _C_EXTENSIONS
    _use_cpp: bool = False


class CppExtractor(_BaseCStyleExtractor):
    """Language extractor for C++ (``.cpp``, ``.hpp``, ``.cc``, ``.cxx``, ``.hxx``) files."""

    language: str = "cpp"
    extensions: list[str] = _CPP_EXTENSIONS
    supports_overloads: bool = True
    _use_cpp: bool = True


# ── Self-registration ─────────────────────────────────────────

register_extractor(CExtractor())
register_extractor(CppExtractor())
