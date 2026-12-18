"""AST scan for module-level use-before-def (the impactguard 0.1.19 _log bug class).

The bug class: import-time code (a try/except handler, an If body, a for
loop, decorators/defaults of a def) loads a name that is only defined
LATER in the file -- 0.1.19's ``shared.py`` used ``_log`` at line 74 while
``_log = logging.getLogger(...)`` sat at line 194, so the module was
unimportable whenever ``import tree_sitter`` failed.

Semantics (ordered execution model):
- Import-time code, in source order: top-level statements, guards of
  If/While/For, iterables of for-loops, context exprs of with, decorators
  and argument defaults of def/class, and the interior bodies of
  If/Try/For/While/With *as separate recursive statements*.
- Function/Class/Lambda BODIES are not import-time: never scanned (they
  run after module init; their loads are safe if defined anywhere).
- A Try is walked as: body statements in order, then handlers, then
  orelse, then finalbody -- so a binding inside the try body is credited
  before later body statements use it (same-statement sequencing), while
  a handler referencing a name bound only *later in the file* is flagged
  (the `_log` case).
- Each load is judged against defined-so-far plus builtins. Loop targets,
  with-as bindings, and comprehension targets are credited as local
  bindings at their statement.

This is a flagger of potential bugs, not proof: dynamic injection
(getattr/eval), star-imports, del, and conditional-definition chains are
out of scope. False negatives are possible (over-crediting in branches
that did not run); false positives are the target of the design.

An ``except ... as name`` handler binds ``name`` for its body only (Python
deletes it afterwards), ``except*`` handlers are walked, and the exit status
is 1 when anything is flagged, so CI can gate on it.

Usage: scan_use_before_def.py ROOT [ROOT ...]   (ROOT = package dir)
"""

from __future__ import annotations

import ast
import builtins
import sys
from ast import (
    AnnAssign,
    Assign,
    AsyncFor,
    AsyncFunctionDef,
    AsyncWith,
    AugAssign,
    ClassDef,
    For,
    FunctionDef,
    Import,
    ImportFrom,
    With,
)
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # typing-only: annotations are lazy (PEP 563)
    from collections.abc import Callable, Mapping


class _ImportTimeLoads(ast.NodeVisitor):
    """Name loads in an expression/statement, never entering def/class/lambda
    bodies (later execution) -- but also never entering compound-statement
    bodies: the caller decides which sub-bodies to walk (see _walk_exec)."""

    SKIP = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)

    def __init__(self) -> None:
        self.loads: list[tuple[int, str]] = []

    def visit_Name(self, node: ast.Name) -> None:  # noqa: N802 (ast API)
        if isinstance(node.ctx, ast.Load):
            self.loads.append((node.lineno, node.id))

    def generic_visit(self, node: ast.AST) -> None:  # noqa: N802
        if isinstance(node, self.SKIP):
            return
        super().generic_visit(node)


def _bind_targets(t: ast.expr, names: set[str]) -> None:
    """Credit every Store name in an assignment/loop/with target."""
    for n in ast.walk(t):
        if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
            names.add(n.id)


def _bind_import(st: Import, names: set[str]) -> None:
    for a in st.names:
        names.add((a.asname or a.name).split(".")[0])


def _bind_import_from(st: ImportFrom, names: set[str]) -> None:
    for a in st.names:
        if a.name != "*":
            names.add(a.asname or a.name)


def _bind_for(st: For | AsyncFor, names: set[str]) -> None:
    _bind_targets(st.target, names)


def _bind_with(st: With | AsyncWith, names: set[str]) -> None:
    for item in st.items:
        if item.optional_vars is not None:
            _bind_targets(item.optional_vars, names)


def _bind_assign(st: Assign, names: set[str]) -> None:
    for t in st.targets:
        _bind_targets(t, names)


def _bind_annotated(st: AnnAssign | AugAssign, names: set[str]) -> None:
    _bind_targets(st.target, names)


def _bind_named(st: FunctionDef | AsyncFunctionDef | ClassDef, names: set[str]) -> None:
    names.add(st.name)


# Type -> binder table (dispatch, not an if/elif chain).
_BINDERS: Mapping[type, Callable[[Any, set[str]], None]] = {
    Import: _bind_import,
    ImportFrom: _bind_import_from,
    Assign: _bind_assign,
    AnnAssign: _bind_annotated,
    AugAssign: _bind_annotated,
    For: _bind_for,
    AsyncFor: _bind_for,
    With: _bind_with,
    AsyncWith: _bind_with,
    FunctionDef: _bind_named,
    AsyncFunctionDef: _bind_named,
    ClassDef: _bind_named,
}


def _binds(st: ast.stmt, also: set[str] | None = None) -> set[str]:
    """Names a statement binds (module-visible or locally, for ordering)."""
    names: set[str] = also or set()
    binder = _BINDERS.get(type(st))
    if binder is not None:
        binder(st, names)
    return names


def _head_exprs(st: ast.stmt) -> list[ast.expr]:
    """Expressions evaluated when the statement starts, before any sub-body:
    If/While test, For iter, With context exprs, def decorators + defaults."""
    if isinstance(st, ast.If):
        return [st.test]
    if isinstance(st, ast.While):
        return [st.test]
    if isinstance(st, (ast.For, ast.AsyncFor)):
        return [st.iter]
    if isinstance(st, (ast.With, ast.AsyncWith)):
        return [i.context_expr for i in st.items]
    if isinstance(st, (ast.FunctionDef, ast.AsyncFunctionDef)):
        out: list[ast.expr] = list(st.decorator_list)
        args = st.args
        out += args.defaults + [d for d in args.kw_defaults if d is not None]
        return out
    if isinstance(st, ast.ClassDef):
        return (
            list(st.decorator_list)
            + list(st.bases)
            + [k.value for k in st.keywords if k.value is not None]
        )
    return []


_TRY_NODES = (ast.Try, ast.TryStar)


def _sub_bodies(st: ast.stmt) -> list[list[ast.stmt]]:
    # Try bodies scope `except ... as` names: see _walk_try.
    if isinstance(st, ast.If):
        return [st.body, st.orelse]
    if isinstance(st, (ast.For, ast.AsyncFor, ast.While)):
        return [st.body, st.orelse]
    if isinstance(st, (ast.With, ast.AsyncWith)):
        return [st.body]
    return []


def _local_targets(st: ast.stmt) -> set[str]:
    """Names bound locally within this statement's own expression level:
    comprehension targets (used inside the same statement legitimately)."""
    names: set[str] = set()
    for node in ast.walk(st):
        if isinstance(node, ast.comprehension):
            for n in ast.walk(node.target):
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                    names.add(n.id)
    return names


def _walk_exec(
    stmts: list[ast.stmt], defined: set[str], path: Path, findings: list[str]
) -> None:
    for st in stmts:
        # 1. loads evaluated when the statement starts (guards, iters,
        #    decorators, defaults) -- and, for simple statements, the whole
        #    statement (its RHS, call args, ...) minus lambda interiors.
        units: list[ast.AST] = [*_head_exprs(st)]
        if not isinstance(
            st,
            (
                ast.If,
                ast.While,
                ast.For,
                ast.AsyncFor,
                ast.With,
                ast.AsyncWith,
                *_TRY_NODES,
                ast.FunctionDef,
                ast.AsyncFunctionDef,
                ast.ClassDef,
            ),
        ):
            units.append(st)
        locals_now = _local_targets(st)
        for unit in units:
            c = _ImportTimeLoads()
            c.visit(unit)
            for lineno, name in c.loads:
                if name in locals_now or name in defined:
                    continue
                findings.append(
                    f"{path}:{lineno} import-time load before definition: {name!r}"
                )
        # 2. credit bindings made by this statement.
        defined |= _binds(st)
        # 3. recurse into executable sub-bodies (order: body, handlers,
        #    orelse, finalbody -- matching interpreter reachability order
        #    closely enough for flagging).
        if isinstance(st, _TRY_NODES):
            _walk_try(st, defined, path, findings)
            continue
        for body in _sub_bodies(st):
            if body:
                _walk_exec(body, defined, path, findings)


def _walk_try(
    st: ast.Try | ast.TryStar, defined: set[str], path: Path, findings: list[str]
) -> None:
    # Order: body, handlers, orelse, finalbody. `except E as n` binds n for the
    # handler only: Python deletes it when the handler ends.
    _walk_exec(st.body, defined, path, findings)
    for handler in st.handlers:
        if handler.type is not None:
            head: list[ast.stmt] = [ast.Expr(handler.type, lineno=handler.lineno)]
            _walk_exec(head, defined, path, findings)
        if handler.name:
            defined.add(handler.name)
        _walk_exec(handler.body, defined, path, findings)
        if handler.name:
            defined.discard(handler.name)
    for body in (st.orelse, st.finalbody):
        _walk_exec(body, defined, path, findings)


def scan_file(path: Path) -> list[str]:
    tree = ast.parse(
        path.read_text(encoding="utf-8", errors="replace"), filename=str(path)
    )
    findings: list[str] = []
    defined: set[str] = set(dir(builtins)) | {"__name__", "__file__", "__doc__"}
    _walk_exec(tree.body, defined, path, findings)
    return findings


def main() -> int:
    total = 0
    files = 0
    for root in sys.argv[1:]:
        for py in sorted(Path(root).rglob("*.py")):
            files += 1
            for f in scan_file(py):
                print(f)
                total += 1
    print(f"--- {total} finding(s) across {files} file(s)")
    return 1 if total else 0


if __name__ == "__main__":
    raise SystemExit(main())
