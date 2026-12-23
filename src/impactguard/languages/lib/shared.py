"""Shared utilities for language extractors.

This module contains functions that were previously duplicated across all
language extractor files in the languages/ directory.
"""

import functools
import re
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import tree_sitter

# ── Ignore-comment tag ──────────────────────────────────────────────────────

# Allow whitespace/case variations (handles "unusual syntax" per FM #18).
_IGNORE_RE = re.compile(r"impactguard\s*:\s*ignore", re.IGNORECASE)


def _match_ignore_tag(line: str) -> bool:
    """Return *True* if *line* contains an ``impactguard: ignore`` marker."""
    return bool(_IGNORE_RE.search(line))


# ── Helper functions (previously duplicated 12+ times each) ──────────────────


def node_text(node: Any, source: bytes) -> str:
    """Return the UTF-8 text of a tree-sitter node."""
    return source[node.start_byte : node.end_byte].decode("utf-8", errors="replace")


def child_of_type(node: Any, *types: str) -> Any | None:
    """Return the first direct child whose type is in *types*, or *None*."""
    for child in node.children:
        if child.type in types:
            return child
    return None


def has_ignore_comment_fallback(lines: Sequence[str], lineno: int) -> bool:
    """Check for ``impactguard: ignore`` on or before *lineno* (1-based)."""
    for idx in (lineno - 2, lineno - 1):
        if 0 <= idx < len(lines) and _match_ignore_tag(lines[idx]):
            return True
    return False


@functools.lru_cache(maxsize=16)
def _source_lines(source_bytes: bytes) -> tuple[str, ...]:
    r"""Split *source_bytes* into lines the way tree-sitter numbers rows.

    Tree-sitter counts rows by ``\n`` only, whereas ``str.splitlines()`` also
    breaks on form feeds, vertical tabs, ``\x1c``-``\x1e``, NEL and
    U+2028/2029 -- which would shift every subsequent line and make ignore
    comments match the wrong function.  The result is cached because
    extractors call :func:`has_ignore_comment` once per function with the same
    source; re-splitting each time made extraction O(n^2) in file size.
    """
    return tuple(source_bytes.decode("utf-8", errors="replace").split("\n"))


def has_ignore_comment(source_bytes: bytes, lineno_0based: int) -> bool:
    """Check for ignore comment using tree-sitter node position (0-based line)."""
    lines = _source_lines(source_bytes)
    return has_ignore_comment_fallback(lines, lineno_0based + 1)


# ── Tree-sitter parser factory ─────────────────────────────────────────────


def make_parser(language_name: str, language_object: Any) -> Any:
    """Create a tree-sitter parser for the given language.

    Args:
        language_name: Human-readable language name (for error messages)
        language_object: The tree-sitter language object (e.g., tree_sitter_java.language())

    Returns:
        Configured Parser instance.

    Raises:
        RuntimeError: If the grammar cannot be loaded into a parser.
    """
    try:
        return tree_sitter.Parser(language_object)
    except (TypeError, ValueError) as e:
        raise RuntimeError(f"Failed to create {language_name} parser: {e}") from e


# ── Registration helper (previously duplicated 13 times) ───────────────────


def register_extractor(extractor_instance: Any) -> None:
    """Register a language extractor with the ImpactGuard registry.

    Args:
        extractor_instance: Instance of the language extractor class
    """
    from .registry import register

    register(extractor_instance)


# ── Signature dictionary constructor ──────────────────────────────────────


def make_signature_dict(
    fqname: str,
    display_name: str,
    file: str,
    lineno: int,
    end_lineno: int,
    positional: list[dict[str, Any]],
    has_vararg: bool,
    class_name: str | None,
    return_type: str | None,
    is_async: bool,
    ignored: bool,
    exported: bool,
) -> dict[str, Any]:
    """Create a standardized signature dictionary.

    This replaces the duplicated dict construction previously found in all
    language extractor files.
    """
    return {
        "fqname": fqname,
        "name": display_name,
        "file": file,
        "lineno": lineno,
        "end_lineno": end_lineno,
        "positional": positional,
        "kwonly": [],
        "vararg": has_vararg,
        "kwarg": False,
        "class_name": class_name,
        "return_type": return_type,
        "decorators": [],
        "is_async": is_async,
        "ignored": ignored,
        "exported": exported,
    }


# ── Call dictionary constructor ────────────────────────────────────────────


def make_call_dict(
    name: str,
    lineno: int,
    arg_count: int,
    file: str,
) -> dict[str, Any]:
    """Create a standardized call-site dictionary.

    This replaces the duplicated dict construction previously found in all
    language extractor files.
    """
    return {
        "name": name,
        "lineno": lineno,
        "args": arg_count,
        "kwargs": [],
        "has_starargs": False,
        "has_kwargs": False,
        "file": file,
    }


def split_pipe_union_members(type_str: str) -> frozenset[str]:
    """Split ``A | B`` style unions, or return a singleton member set."""
    s = type_str.strip()
    if "|" in s:
        return frozenset(p.strip() for p in s.split("|"))
    return frozenset({s})


_MAX_CALL_NAME_DESCENT = 256


def _extract_call_name(
    node: Any,
    source: bytes,
    member_map: dict[str, str | None] | None = None,
    ident_type: str | None = None,
) -> str | None:
    """Extract the call name from a function node.

    Handles simple identifiers (returns the text) and member expressions
    using *member_map* to resolve the relevant child field.
    When *member_map* maps a node type to a field name, only that field's
    text is returned.  When mapped to ``None``, all named children are
    joined with ``.``.
    *ident_type* overrides the default ``"identifier"`` type check.
    """
    member_map = member_map or {}
    target = ident_type or "identifier"
    # Iterative descent down the first-named-child chain.  Each call site
    # walks this chain, so for nested/chained calls (``f(g(h(...)))``,
    # ``a()()()``) an unbounded walk is O(depth) per call -- O(n^2) overall --
    # and a recursive one can overflow the stack.  A callee name buried
    # deeper than _MAX_CALL_NAME_DESCENT levels is not meaningful anyway.
    for _ in range(_MAX_CALL_NAME_DESCENT):
        if node.type == target:
            return node_text(node, source)
        if node.type in member_map:
            rhs_field = member_map[node.type]
            if rhs_field is not None:
                for child in node.named_children:
                    if child.type == rhs_field:
                        return node_text(child, source)
                return None
            return ".".join(node_text(c, source) for c in node.named_children)
        children = node.named_children
        if not children:
            return None
        node = children[0]
    return None


def _resolve_call_name_from_node(
    node: Any,
    source: bytes,
    *,
    name_on_call: bool,
    fallback_ident: bool,
    member_map: dict[str, str | None] | None,
    ident_type: str | None,
    first_ident: Callable[[Any], str | None],
) -> str | None:
    """Resolve a call target name from a tree-sitter call node."""
    if name_on_call:
        for field in ("name", "method"):
            child = node.child_by_field_name(field)
            if child is not None:
                return node_text(child, source)
        if fallback_ident:
            return first_ident(node)
        return None

    func_node = node.child_by_field_name("function")
    if func_node is None and node.named_children:
        func_node = node.named_children[0]
    if func_node is None:
        return None
    return _extract_call_name(func_node, source, member_map, ident_type)


def _resolve_args_node(node: Any, args_type: str) -> Any:
    """Resolve the argument-list node for a call expression."""
    args_node = node.child_by_field_name("arguments")
    if args_node is not None:
        return args_node
    for child in node.named_children:
        if child.type == args_type:
            return child
    if node.named_children:
        return node.named_children[-1]
    return None


def _count_call_args(
    node: Any,
    *,
    count_args: str,
    count_types: set[str] | None,
    args_type: str,
) -> int:
    """Count arguments for a call expression according to the configured mode."""
    if count_args == "arithmetic":
        return max(0, len(node.named_children) - 1)

    args_node = _resolve_args_node(node, args_type)
    if args_node is None:
        return 0

    if count_args == "include":
        types = count_types or set()
        if types:
            return sum(1 for child in args_node.children if child.type in types)

    return sum(1 for child in args_node.named_children if child.type != ",")


def iter_preorder(root: Any) -> Iterator[Any]:
    """Yield *root* and all its descendants in document (pre-)order.

    Uses an explicit stack instead of recursion: generated or minified
    sources (long ``a + b + ...`` chains, deeply nested literals) produce
    trees thousands of levels deep, which overflow a recursive walk.
    """
    stack = [root]
    while stack:
        node = stack.pop()
        yield node
        stack.extend(reversed(node.children))


def extract_calls_with_tree_sitter(
    path: Path,
    language_name: str,
    language_object: Any,
    *,
    call_type: str = "call_expression",
    name_on_call: bool = False,
    fallback_ident: bool = False,
    member_map: dict[str, str | None] | None = None,
    args_type: str = "argument_list",
    ident_type: str | None = None,
    count_args: str = "named",
    count_types: set[str] | None = None,
    call_args: Callable[[Any, bytes], dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Extract call sites from a file using tree-sitter.

    Args:
        path: Path to the source file.
        language_name: Human-readable name (for error messages).
        language_object: Tree-sitter Language object.
        call_type: AST node type for call expressions.
        name_on_call: When *True*, the function name is stored in a
            named child of the call node (tried via ``child_by_field_name("name")``,
            then ``child_by_field_name("method")``).
        fallback_ident: When *True* and no name found via *name_on_call*,
            scan named children for the first identifier.
        member_map: Maps member-expression AST types to the child field
            type used for the right-hand side (e.g., ``"field_identifier"``).
            Map to ``None`` to join all named children with ``.``.
        args_type: AST node type for the argument list.
        ident_type: Node type for identifiers (e.g., ``"simple_identifier"``,
            ``"variable"``).  When *None*, uses ``"identifier"``.
        count_args: How to count arguments:
            - ``"named"`` — count ``named_children`` of the args node.
            - ``"include"`` — count children whose type is in *count_types*.
            - ``"arithmetic"`` — for Haskell ``apply``: named_children - 1.
        count_types: Set of child types to count when *count_args* is ``"include"``.
        call_args: Returns the argument fields of a call node, for languages
            where counting is not enough (labels, trailing closures).

    Returns:
        List of call-site dictionaries.
    """
    parser = make_parser(language_name, language_object)

    try:
        source = path.read_bytes()
    except OSError:
        return []

    tree = parser.parse(source)
    calls: list[dict[str, Any]] = []

    def _first_ident(node: Any) -> str | None:
        """Return text of the first identifier-like descendant of *node*.

        Iterative pre-order search (same order as the recursive original) so
        deeply nested expressions cannot exhaust the Python stack.
        """
        target = ident_type or "identifier"
        stack = list(reversed(node.named_children))
        while stack:
            child = stack.pop()
            if child.type == target:
                return node_text(child, source)
            stack.extend(reversed(child.named_children))
        return None

    def visit(node: Any) -> None:
        if node.type == call_type:
            name = _resolve_call_name_from_node(
                node,
                source,
                name_on_call=name_on_call,
                fallback_ident=fallback_ident,
                member_map=member_map,
                ident_type=ident_type,
                first_ident=_first_ident,
            )
            if name is not None:
                arg_count = _count_call_args(
                    node,
                    count_args=count_args,
                    count_types=count_types,
                    args_type=args_type,
                )
                lineno = node.start_point[0] + 1
                call = make_call_dict(name, lineno, arg_count, str(path))
                if call_args is not None:
                    call.update(call_args(node, source))
                calls.append(call)

    # Iterative pre-order traversal: generated or minified sources can nest
    # tens of thousands of levels deep, which overflows a recursive walk.
    for node in iter_preorder(tree.root_node):
        visit(node)
    return calls
