#!/usr/bin/env python3
"""Extract a TLA+ model from an ImpactGuard guard subsystem and check it with TLC.

    python tools/tla_extract.py <machine> --check   # MACHINES: gate, hooks, cache, baseline
    python tools/tla_extract.py pkg.module[:Class] --out DIR

Port of fuzzer's tools/tla_extract.py: same pipeline, guard domain.

    _tla spec ───────────┐
    (env, files, model,  │
     ignore, sql, ...)   ▼
    source ──ast──> Compiler (CPS) ──> Emitter ──> <Name>.tla + one .cfg per invariant ──> TLC
                     │                   │                │
                     │ entries, inlined  │ Init (env,     │ EXTENDS tools/tla/Guards.tla
                     │ helpers, nested   │ files, cache), │ (hand-written outcomes: env,
                     │ re-runs           │ Call_<e>_<i>,  │  files, JSON, risk items,
                     ▼                   ▼ N_<e>, Tick    │  child processes, sqlite)

Compiler: each statement receives its continuations (fall through, return,
raise, break, continue) and emits a TLA+ expression. A call with several
outcomes becomes a Guards.tla operator applied to LAMBDA continuations; a
continuation reached from more than one place is emitted once as a LET.

    calls      same-module helpers / self methods inline (<= 3 nested); @opaque
               ones return a choice; model= maps to Guards ops; os.environ
               get/pop/[]/in/del are fixed; ignore= drops a call; anything
               else is ExtractError(file:line)
    loops      while: unrolled 3x; for over a risk report: each of its (at most
               Guards.MaxItems) items; any other for: only with no modeled effect
    params     @entry(params=) checks one action per value combination
    reentry    a Child call may run every reentrant entry again in the child
               (N_<e>): it inherits env, and its own env changes are discarded
    values     unmodeled -> havoc: conditions over it take both branches

Invariant language (invariants= and requires=): and/or/not, ==, !=, <=, in;
names ret, last, raised, labels (of every risk item a report the call
loaded held),
observed locals, self.<bool field>; env["K"], file("id"), tags("id"), and
tags0("id") (at call start).

Built-in invariants, for the features a machine uses: NoUncaught,
RecursionBound, LoopBound, EnvRestored, NoReentry, NoUnsafeWrite, NoTornWrite,
NoStaleHit.
"""

import argparse
import ast
import builtins
import importlib
import inspect
import itertools
import json
import os
import pickle
import re
import shutil
import sqlite3
import subprocess
import sys
import textwrap
from collections.abc import Callable
from dataclasses import dataclass, field
from dataclasses import replace as _replace
from enum import Enum
from pathlib import Path
from types import ModuleType, UnionType
from typing import TypeVar

# Runnable from a checkout without `pip install -e`: src/ for impactguard, root for tests.
_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(_ROOT / "src"), str(_ROOT)]

from impactguard import _tla as tla  # noqa: E402

MACHINES = {
    "gate": "impactguard.enforce_gate",
    "hooks": "impactguard.__main__",
    "cache": "impactguard.cache:Cache",
    "baseline": "impactguard.baseline",
}

_GUARDS = Path(__file__).resolve().parent / "tla" / "Guards.tla"
_JAR_NAME = "tla2tools.jar"
_JAR_ENV = "IMPACTGUARD_TLA_JAR"
_CACHE_ROOT = Path.home() / ".cache" / "impactguard" / "tla"
_MAX_INLINE = 3  # nested activations of one function before "Overflow"
_RECURSION_LIMIT = 20_000
_TLC_TIMEOUT = 600
_LOOP_UNROLL = 3  # while-loop iterations explored before the bound
_ITEM_UNROLL = 3  # Guards.MaxItems: the most items a report holds
_UNCATCHABLE = ('"Overflow"', '"LoopBound"')
_NONE = '"None"'
_UNSET = '"unset"'
_SYSTEM = "system"
_OTHER = "other"
_ANYPATH = f'"{_OTHER}"'
_SENTINEL = '"SENTINEL"'
_HAVOC_DOC = '[st |-> "ok", tags |-> {}]'
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_PLAIN = re.compile(r"^[ !#-\[\]-~]*$")  # printable ASCII without '"' and '\'
_EXC = "__exc__"  # env slot: the exception a handler is running for (bare `raise`)
_PASSTHROUGH_CTX = ("contextlib.ExitStack",)
_SUPPRESS_CTX = ("contextlib.suppress", "suppress")
_ENV_GET = ("os.environ.get", "os.getenv")
_ENV_POP = "os.environ.pop"
_ENVIRON = "os.environ"
_WRITE_MODES = frozenset("wax+")
_SLOT = {tla.Kind.MEMO: "mem", tla.Kind.BLOOM: "bloom", tla.Kind.DB: "db"}
_WORK_OPS = (tla.Op.CHILD, tla.Op.MAY_FAIL)
_WRITE_OPS = (tla.Op.OPEN, tla.Op.DUMP, tla.Op.REPLACE, tla.Op.PATH)
_INT_OPS = {
    ast.Lt: int.__lt__,
    ast.LtE: int.__le__,
    ast.Gt: int.__gt__,
    ast.GtE: int.__ge__,
}

# Exception classes the model can raise, by the name Guards.tla uses.
_EXC_CLASSES: dict[str, type[BaseException]] = {
    c.__name__: c
    for c in (
        BaseException,
        Exception,
        LookupError,
        KeyError,
        IndexError,
        TypeError,
        AttributeError,
        RuntimeError,
        RecursionError,
        ValueError,
        json.JSONDecodeError,
        SyntaxError,
        EOFError,
        OSError,
        FileNotFoundError,
        PermissionError,
        subprocess.SubprocessError,
        subprocess.CalledProcessError,
        subprocess.TimeoutExpired,
        sqlite3.DatabaseError,
        sqlite3.OperationalError,
        sqlite3.ProgrammingError,
        pickle.PickleError,
        pickle.PicklingError,
    )
}


class ExtractError(Exception):
    """Source falls outside the supported subset."""


class VKind(Enum):
    """Abstract value kind at compile time."""

    BOOL = "bool"
    STR = "str"  # TLA string; Python None is "None"
    NONE = "none"  # the None literal
    REC = "rec"  # a JSON document: [st, tags]
    SET = "set"  # invariant language only
    TUPLE = "tuple"  # TLA tuple of elements
    EXTERN = "extern"  # a name bound by an import inside a function
    HAVOC = "havoc"  # not modeled


class HType(Enum):
    """What a modeled string or record stands for."""

    PATH = "path"  # abstract file id
    FILE = "file"  # open handle: its path
    DOC = "doc"  # JSON document
    ITEMS = "items"  # a risk report: [kind |-> "list" | "nonlist", items |-> labels]
    ITEM = "item"  # one risk item: its label
    ENTRY = "entry"  # memory-tier entry state
    EXPIRY = "expiry"  # expires_at: "None" | "ttl" | "expired"
    ROW = "row"  # sqlite row state
    VALUE = "value"  # a cached value: the state of the entry it came from
    MEMO = "memo"
    BLOOM = "bloom"
    DB = "db"
    CLOCK = "clock"  # time.time()


@dataclass(frozen=True)
class Val:
    """A compiled value: TLA text (None when unmodeled) plus kind."""

    tla: str | None
    kind: VKind
    htype: HType | None = None
    elts: tuple["Val", ...] = ()


HAVOC = Val(None, VKind.HAVOC)
NONE_VAL = Val(_NONE, VKind.NONE)
EXTERN = Val(None, VKind.EXTERN)
TRUE_VAL = Val("TRUE", VKind.BOOL)
FALSE_VAL = Val("FALSE", VKind.BOOL)

Env = dict[str, Val]
NextK = Callable[[str, Env], str]
RetK = Callable[[str, Val], str]
ExcK = Callable[[str, str, Env], str]
ValK = Callable[[str, Val], str]
RaiseK = Callable[[str, str], str]
WorldK = Callable[[str], str]


@dataclass
class Cont:
    """Where control goes after a statement."""

    nxt: NextK
    ret: RetK
    exc: ExcK
    brk: NextK | None = None  # `break` target inside a loop
    cnt: NextK | None = None  # `continue` target


class CallKind(Enum):
    """How a call site is compiled."""

    IGNORE = "ignore"
    INLINE = "inline"
    OPAQUE = "opaque"
    MODEL = "model"
    TYPED = "typed"  # method on a modeled receiver
    RECV = "recv"  # method on a computed receiver: ``f(x).m()``
    ENV = "env"  # os.environ.get / pop
    BUILTIN = "builtin"  # bool / str / float / isinstance / len
    CLOCK = "clock"
    PURE = "pure"


_BUILTINS = ("bool", "str", "float", "isinstance", "len")

# Ops with no outcome choice: a value transformer, compiled in place.
_PURE_OPS = (tla.Op.PATH, tla.Op.DUMPS)

# op -> (result kind, result htype)
_OP_RESULT: dict[tla.Op, tuple[VKind, HType | None]] = {
    tla.Op.CHILD: (VKind.STR, None),
    tla.Op.MAY_FAIL: (VKind.STR, None),
    tla.Op.FLAG: (VKind.BOOL, None),
    tla.Op.REPORT: (VKind.REC, HType.ITEMS),
    tla.Op.OPEN: (VKind.STR, HType.FILE),
    tla.Op.LOAD_ITEMS: (VKind.REC, HType.ITEMS),
    tla.Op.LOAD: (VKind.REC, HType.DOC),
    tla.Op.PARSE: (VKind.REC, HType.DOC),
    tla.Op.DUMP: (VKind.NONE, None),
    tla.Op.SAFE_PATH: (VKind.BOOL, None),
    tla.Op.REPLACE: (VKind.NONE, None),
    tla.Op.DB_GET: (VKind.STR, HType.ROW),
    tla.Op.DB_PUT: (VKind.NONE, None),
    tla.Op.DB_DEL: (VKind.NONE, None),
    tla.Op.DB_CLEAR: (VKind.NONE, None),
    tla.Op.DB_EXPIRE: (VKind.STR, None),
    tla.Op.DB_PRUNE: (VKind.STR, None),
    tla.Op.DB_DECODE: (VKind.STR, HType.VALUE),
    tla.Op.BLOOM_SYNC: (VKind.NONE, None),
}

# (receiver htype, method) -> Guards operator, result kind, result htype
_TYPED_OPS: dict[tuple[HType, str], tuple[str, VKind, HType | None]] = {
    (HType.PATH, "is_file"): ("Exists", VKind.BOOL, None),
    (HType.PATH, "exists"): ("Exists", VKind.BOOL, None),
    (HType.PATH, "read_text"): ("ReadText", VKind.REC, HType.DOC),
    (HType.PATH, "write_text"): ("WriteText", VKind.NONE, None),
    (HType.FILE, "read"): ("FileRead", VKind.REC, HType.DOC),
    (HType.FILE, "write"): ("Dump", VKind.NONE, None),
    (HType.ITEM, "get"): ("ItemGet", VKind.STR, HType.ITEM),
}
# Strings whose Python truth value the model does not know.
_OPAQUE_TRUTH = {HType.ITEMS, HType.VALUE, HType.DOC}
# Methods that return their receiver unchanged.
_IDENTITY = {(HType.PATH, "resolve"), (HType.ROW, "fetchone")}


@dataclass
class Model:
    """Generated TLA+ module and TLC config."""

    name: str
    tla: str
    invariants: list[str]
    havoc: list[str] = field(default_factory=list)

    def cfg(self, invariants: list[str], bounds: "Bounds") -> str:
        """TLC config checking *invariants*."""
        lines = "".join(f"INVARIANT {i}\n" for i in invariants)
        return f"INIT Init\nNEXT Next\nCONSTANTS MaxCalls = {bounds.max_calls}\n{lines}"


@dataclass(frozen=True)
class Bounds:
    """State-space bounds."""

    max_calls: int = 3


@dataclass
class CheckResult:
    """TLC outcome over every invariant."""

    completed: bool
    violations: dict[str, str]
    states: int


_N = TypeVar("_N")


def _as(obj: object, cls: type[_N] | UnionType) -> _N:  # noqa: UP047 - CI runs 3.11
    """*obj* narrowed to *cls*; a mismatch is an extractor bug (kept under -O)."""
    if not isinstance(obj, cls):
        raise ExtractError(f"internal: expected {cls}, got {type(obj).__name__}")
    return obj


def _handlers_match(classes: tuple[type[BaseException], ...]) -> set[str]:
    """Modeled exception names an ``except classes`` clause catches."""
    return {n for n, c in _EXC_CLASSES.items() if issubclass(c, classes)}


def _tla_set(items: set[str] | frozenset[str]) -> str:
    return "{" + ", ".join(f'"{i}"' for i in sorted(items)) + "}"


def _quote(text: str) -> str | None:
    """A TLA string literal for *text*, or None when it needs escapes."""
    return f'"{text}"' if _PLAIN.match(text) else None


def _ident(name: str, what: str) -> str:
    if not _IDENT.match(name):
        raise ExtractError(f"{what} {name!r} is not a TLA+ identifier")
    return name


def _int_lit(v: Val) -> int | None:
    """The int a quoted literal like ``"60"`` stands for."""
    if v.kind is not VKind.STR or v.tla is None or v.htype is not None:
        return None
    body = v.tla.strip('"')
    return int(body) if re.fullmatch(r"-?\d+", body) else None


class _Join:
    """A continuation reached from several places, emitted once as a LET operator.

    Call sites go through ``stub``; ``wrap`` then compiles the body with the
    kinds merged over every call site and prefixes the LET.
    """

    def __init__(
        self,
        comp: "Compiler",
        body: Callable[..., str],
        extra: tuple[str, ...] = (),
        names: list[str] | None = None,
    ) -> None:
        self._comp = comp
        self._body = body
        self._extra = extra  # extra params besides world and locals, e.g. ("v",)
        self._names = sorted(comp.frame_names()) if names is None else names
        self._calls: list[tuple[Env, tuple[Val, ...]]] = []
        self.name = comp.fresh("K")

    def stub(self, w: str, env: Env, *extra: Val) -> str:
        self._calls.append((env, extra))
        args = (
            [w]
            + [_arg(env.get(n, HAVOC)) for n in self._names]
            + [_arg(v) for v in extra]
        )
        return f"{self.name}({', '.join(args)})"

    def _param(self, vals: list[Val], base: str) -> tuple[str, Val]:
        p = self._comp.fresh(base)
        return p, _bind_param(p, _merge(vals))

    def wrap(self, text: str) -> str:
        if not self._calls:
            return text
        wp = self._comp.fresh("w")
        params, env = [wp], {}
        for n in self._names:
            p, v = self._param(
                [c[0].get(n, HAVOC) for c in self._calls], "l_" + n.lstrip("_")
            )
            params.append(p)
            env[n] = v
        extras = []
        for i, base in enumerate(self._extra):
            p, v = self._param([c[1][i] for c in self._calls], base)
            params.append(p)
            extras.append(v)
        body = self._body(wp, env, *extras)
        return f"LET {self.name}({', '.join(params)}) ==\n{body}\nIN {text}"


def _arg(v: Val) -> str:
    """A value passed to a join: tuples as TLA tuples, unmodeled as None."""
    if v.kind is VKind.TUPLE:
        return "<<" + ", ".join(_arg(e) for e in v.elts) + ">>"
    return v.tla if v.tla is not None else _NONE


def _merge(vals: list[Val]) -> Val:
    """The kind every call site of a join agrees on (tla left empty)."""
    first = vals[0]
    if all(v.kind is first.kind and v.htype is first.htype for v in vals):
        return (
            _merge_tuples(vals)
            if first.kind is VKind.TUPLE
            else Val(None, first.kind, first.htype)
        )
    strs = [v for v in vals if v.kind is not VKind.NONE]
    if not strs or any(v.kind is not VKind.STR for v in strs):
        return HAVOC
    htypes = {v.htype for v in strs}
    if len(htypes) == 1:
        return Val(None, VKind.STR, strs[0].htype)  # None is the string "None"
    # Mixed strings stay modeled; an unknown truth value stays unknown.
    return Val(None, VKind.STR, HType.VALUE if htypes & _OPAQUE_TRUTH else None)


def _merge_tuples(vals: list[Val]) -> Val:
    if any(len(v.elts) != len(vals[0].elts) for v in vals):
        return HAVOC
    cols = zip(*(v.elts for v in vals), strict=True)
    return Val(None, VKind.TUPLE, elts=tuple(_merge(list(c)) for c in cols))


def _bind_param(p: str, kind: Val) -> Val:
    """The value a join parameter *p* holds, of the merged *kind*."""
    if kind.kind is VKind.TUPLE:
        elts = tuple(_bind_param(f"{p}[{i + 1}]", e) for i, e in enumerate(kind.elts))
        return Val(p, VKind.TUPLE, elts=elts)
    if kind.kind in (VKind.HAVOC, VKind.EXTERN):
        return Val(None, kind.kind)
    if kind.kind is VKind.NONE:
        return NONE_VAL
    return Val(p, kind.kind, kind.htype)


class Compiler:
    """CPS compiler from a class or module with a machine spec to one TLA+ module."""

    def __init__(self, target: type | ModuleType) -> None:
        spec = getattr(target, tla.MACHINE_ATTR, None)
        if not isinstance(spec, tla.MachineSpec):
            raise ExtractError(f"{_name_of(target)}: no _tla machine spec")
        self.target = target
        self.spec = spec
        self.is_class = isinstance(target, type)
        module = sys.modules[target.__module__] if self.is_class else target
        module = _as(module, ModuleType)
        self.module = module
        self.file = inspect.getsourcefile(target) or "?"
        self._line0, self._methods = _functions_of(target)
        self._globals = vars(module)
        self._fields = {
            f: _ident(f.lstrip("_"), "field")
            for f, k in spec.state.items()
            if k is tla.Kind.BOOL
        }
        self._slots = {f: _SLOT[k] for f, k in spec.state.items() if k in _SLOT}
        for key in spec.env:
            _ident(key, "env key")
        self.files = (*(_ident(f, "file id") for f in spec.files), _SYSTEM, _OTHER)
        self.reentrant = [n for n, es in self.entries() if es.reentrant]
        self._counter = 0
        self._frames: list[set[str]] = []
        self._stack: list[str] = []
        self.havoc: list[str] = []
        self._pending_wraps: list[_Join] = []
        self.nested = False  # compiling a re-run inside a child process
        self.observe: tuple[str, ...] = ()  # locals the current entry records
        self._stmt: dict[type, Callable[[ast.stmt, str, Env, Cont], str]] = {
            ast.Expr: self._s_expr,
            ast.Assign: self._s_assign,
            ast.AnnAssign: self._s_annassign,
            ast.AugAssign: self._s_augassign,
            ast.If: self._s_if,
            ast.Return: self._s_return,
            ast.Pass: lambda _n, w, env, k: k.nxt(w, env),
            ast.Raise: self._s_raise,
            ast.Try: self._s_try,
            ast.With: self._s_with,
            ast.For: self._s_for,
            ast.While: self._s_while,
            ast.Break: self._s_break,
            ast.Continue: self._s_continue,
            ast.Delete: self._s_delete,
            ast.Import: self._s_import,
            ast.ImportFrom: self._s_import,
            ast.Assert: lambda _n, w, env, k: k.nxt(w, env),  # stripped under -O
        }

    # ── helpers ────────────────────────────────────────────────────

    def entries(self) -> list[tuple[str, tla.EntrySpec]]:
        out = []
        for name in self._methods:
            es = getattr(getattr(self.target, name, None), tla.ENTRY_ATTR, None)
            if isinstance(es, tla.EntrySpec):
                out.append((name, es))
        return out

    def fresh(self, base: str) -> str:
        self._counter += 1
        return f"{base}{self._counter}"

    def frame_names(self) -> set[str]:
        return self._frames[-1] if self._frames else set()

    def where(self, node: ast.AST) -> str:
        line = self._line0 + getattr(node, "lineno", 1) - 1
        return f"{os.path.basename(self.file)}:{line}"

    def fail(self, node: ast.AST, msg: str) -> ExtractError:
        return ExtractError(f"{self.where(node)}: {msg}: {ast.unparse(node)[:80]}")

    def _note_havoc(self, node: ast.AST) -> None:
        entry = f"{self.where(node)}: {ast.unparse(node)[:80]}"
        if entry not in self.havoc:
            self.havoc.append(entry)

    def _posargs(self, fn: ast.FunctionDef) -> list[str]:
        names = [a.arg for a in fn.args.args]
        static = any(ast.unparse(d) == "staticmethod" for d in fn.decorator_list)
        return names[1:] if self.is_class and not static else names

    def _locals_of(self, fn: ast.FunctionDef) -> set[str]:
        names = set(self._posargs(fn)) | {a.arg for a in fn.args.kwonlyargs}
        for node in ast.walk(fn):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
            if isinstance(node, ast.ExceptHandler) and node.name:
                names.add(node.name)
            if isinstance(node, ast.Raise) and node.exc is None:
                names.add(_EXC)
            if isinstance(node, ast.Import | ast.ImportFrom):
                names.update(_import_names(node))
        return names

    def _let(self, expr: str, then: WorldK) -> str:
        w2 = self.fresh("w")
        return f"LET {w2} == {expr} IN\n{then(w2)}"

    def resolve(self, node: ast.expr) -> object:
        """The Python object a dotted name denotes (module globals, builtins, imports)."""
        if isinstance(node, ast.Name):
            if node.id in self._globals:
                return self._globals[node.id]
            if hasattr(builtins, node.id):
                return getattr(builtins, node.id)
            try:
                return importlib.import_module(node.id)
            except ImportError:
                return None
        if isinstance(node, ast.Attribute):
            base = self.resolve(node.value)
            return getattr(base, node.attr, None) if base is not None else None
        if isinstance(node, ast.Tuple):
            return tuple(self.resolve(e) for e in node.elts)
        return None

    def exc_classes(self, node: ast.expr) -> tuple[type[BaseException], ...]:
        """Exception classes an except / suppress argument names."""
        obj = self.resolve(node)
        objs = obj if isinstance(obj, tuple) else (obj,)
        out = []
        for o in objs:
            if not (isinstance(o, type) and issubclass(o, BaseException)):
                raise self.fail(node, "except of an unresolvable exception class")
            out.append(o)
        return tuple(out)

    # ── statements ─────────────────────────────────────────────────

    def stmts(self, body: list[ast.stmt], w: str, env: Env, k: Cont) -> str:
        if not body:
            return k.nxt(w, env)
        head, rest = body[0], body[1:]
        if not rest:
            return self.stmt(head, w, env, k)
        k2 = _replace(k, nxt=lambda w2, e2: self.stmts(rest, w2, e2, k))
        return self.stmt(head, w, env, k2)

    def stmt(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        handler = self._stmt.get(type(node))
        if handler is None:
            raise self.fail(node, f"unsupported statement {type(node).__name__}")
        return handler(node, w, env, k)

    def _s_expr(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.Expr)
        if isinstance(node.value, ast.Constant):
            return k.nxt(w, env)  # docstring
        return self.expr(
            node.value, w, env, lambda w2, _v: k.nxt(w2, env), self._raise_to(k, env)
        )

    @staticmethod
    def _raise_to(k: Cont, env: Env) -> RaiseK:
        return lambda w2, e: k.exc(w2, e, env)

    def _s_import(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.Import | ast.ImportFrom)
        return k.nxt(w, {**env, **dict.fromkeys(_import_names(node), EXTERN)})

    def _s_assign(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.Assign)
        if len(node.targets) != 1:
            raise self.fail(node, "chained assignment")
        return self._assign(node.targets[0], node.value, w, env, k)

    def _s_annassign(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.AnnAssign)
        if node.value is None:
            return k.nxt(w, env)
        return self._assign(node.target, node.value, w, env, k)

    def _s_augassign(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.AugAssign)
        if self._modeled_field(node.target):
            raise self.fail(node, "augmented assignment to a modeled field")
        self._assert_pure(node.value, env)
        if isinstance(node.target, ast.Name):
            env = {**env, node.target.id: HAVOC}
        return k.nxt(w, env)

    def _modeled_field(self, node: ast.AST) -> str | None:
        is_self = (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "self"
        )
        if not is_self or not isinstance(node, ast.Attribute):
            return None
        return (
            node.attr if node.attr in self._fields or node.attr in self._slots else None
        )

    def _assign(
        self, target: ast.expr, value: ast.expr, w: str, env: Env, k: Cont
    ) -> str:
        def bind(w2: str, v: Val) -> str:
            return self._bind(target, v, w2, env, k)

        if isinstance(target, ast.Subscript):
            return self._sub_store(target, value, w, env, k)
        return self.expr(value, w, env, bind, self._raise_to(k, env))

    def _bind(self, target: ast.expr, v: Val, w: str, env: Env, k: Cont) -> str:
        if isinstance(target, ast.Name):
            return k.nxt(w, {**env, target.id: v})
        fld = self._modeled_field(target)
        if fld is not None:
            return self._store(target, fld, v, w, lambda w2: k.nxt(w2, env))
        if isinstance(target, ast.Attribute):
            return k.nxt(w, env)  # an unmodeled field: dropped
        if isinstance(target, ast.Tuple):
            return k.nxt(w, {**env, **self._unpack(target, v)})
        raise self.fail(target, "unsupported assignment target")

    def _unpack(self, target: ast.Tuple, v: Val) -> Env:
        """``a, b = v``: a TUPLE elementwise, a memory entry as (value, expires_at)."""
        names = [e.id for e in target.elts if isinstance(e, ast.Name)]
        if len(names) != len(target.elts):
            raise self.fail(target, "unpack into names only")
        if v.kind is VKind.TUPLE and len(v.elts) == len(names):
            return dict(zip(names, v.elts, strict=True))
        if v.htype is HType.ENTRY and len(names) == 2 and v.tla is not None:
            value = Val(v.tla, VKind.STR, HType.VALUE)
            expiry = Val(f"Expiry({v.tla})", VKind.STR, HType.EXPIRY)
            return {names[0]: value, names[1]: expiry}
        return dict.fromkeys(names, HAVOC)

    def _store(self, node: ast.AST, fld: str, v: Val, w: str, then: WorldK) -> str:
        if fld in self._slots:
            raise self.fail(
                node, "rebinding a memo/bloom/db field (model the helper with model=)"
            )
        name = self._fields[fld]
        if v.kind is VKind.BOOL:
            return self._let(f"[{w} EXCEPT !.s.{name} = {v.tla}]", then)
        if v.kind is VKind.HAVOC:
            self._note_havoc(node)
            b = self.fresh("b")
            return f"\\E {b} \\in BOOLEAN :\n" + self._let(
                f"[{w} EXCEPT !.s.{name} = {b}]", then
            )
        raise self.fail(node, f"cannot store {v.kind.value} into a bool field")

    def _sub_store(
        self, target: ast.Subscript, value: ast.expr, w: str, env: Env, k: Cont
    ) -> str:
        """``os.environ[K] = v``, ``self._mem[k] = (v, e)``, ``doc[key] = v``."""
        kx = self._raise_to(k, env)
        if ast.unparse(target.value) == _ENVIRON:
            key = self._env_key(target, target.slice)

            def set_env(w2: str, v: Val) -> str:
                if v.kind is not VKind.STR or v.tla is None:
                    raise self.fail(target, "unmodeled value stored into os.environ")
                return self._let(
                    f"[{w2} EXCEPT !.env.{key} = {v.tla}]", lambda w3: k.nxt(w3, env)
                )

            return self.expr(value, w, env, set_env, kx)
        fld = self._modeled_field(target.value)
        if fld is not None and self._slots.get(fld) == "mem":
            return self.expr(
                value, w, env, lambda w2, v: self._memo_store(target, v, w2, env, k), kx
            )
        if fld is not None:
            raise self.fail(target, "item store into a modeled field")

        def with_key(w2: str, key: Val) -> str:
            return self.expr(
                value,
                w2,
                env,
                lambda w3, _v: self._doc_store(target, key, w3, env, k),
                kx,
            )

        return self.expr(target.slice, w, env, with_key, kx)

    def _memo_store(self, node: ast.AST, v: Val, w: str, env: Env, k: Cont) -> str:
        """``self._mem[key] = (value, expires_at)``: the entry's state follows the expiry."""
        exp = v.elts[1] if v.kind is VKind.TUPLE and len(v.elts) == 2 else HAVOC
        if exp.kind is VKind.NONE:
            state = '"keep"'
        elif exp.htype is HType.EXPIRY and exp.tla is not None:
            state = f"Stored({exp.tla})"
        else:
            raise self.fail(node, "memo store needs a (value, expires_at) tuple")
        return self._let(f"[{w} EXCEPT !.mem = {state}]", lambda w2: k.nxt(w2, env))

    def _doc_store(
        self, target: ast.Subscript, key: Val, w: str, env: Env, k: Cont
    ) -> str:
        """``doc[key] = v`` on a local document adds *key* to its tags."""
        if not isinstance(target.value, ast.Name):
            return k.nxt(w, env)
        name = target.value.id
        doc = env.get(name, HAVOC)
        if doc.kind is not VKind.REC:
            return k.nxt(w, env)
        if key.kind is not VKind.STR or key.tla is None:
            self._note_havoc(target)
            return k.nxt(w, {**env, name: HAVOC})
        new = Val(
            f"[{doc.tla} EXCEPT !.tags = @ \\cup {{{key.tla}}}]", VKind.REC, HType.DOC
        )
        return k.nxt(w, {**env, name: new})

    def _s_delete(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.Delete)
        if len(node.targets) != 1:
            raise self.fail(node, "multi-target del")
        target = node.targets[0]
        if isinstance(target, ast.Name):
            return k.nxt(w, {**env, target.id: HAVOC})
        if not isinstance(target, ast.Subscript):
            raise self.fail(node, "unsupported del target")
        if ast.unparse(target.value) == _ENVIRON:
            key = self._env_key(target, target.slice)
            return self._let(
                f"[{w} EXCEPT !.env.{key} = {_UNSET}]", lambda w2: k.nxt(w2, env)
            )
        fld = self._modeled_field(target.value)
        if fld is not None and self._slots.get(fld) == "mem":
            return self._let(f"[{w} EXCEPT !.mem = {_NONE}]", lambda w2: k.nxt(w2, env))
        if fld is not None:
            raise self.fail(node, "del from a modeled field")
        return self.expr(
            target.slice,
            w,
            env,
            lambda w2, key: self._doc_del(target, key, w2, env, k),
            self._raise_to(k, env),
        )

    def _doc_del(
        self, target: ast.Subscript, key: Val, w: str, env: Env, k: Cont
    ) -> str:
        if not isinstance(target.value, ast.Name):
            return k.nxt(w, env)
        name = target.value.id
        doc = env.get(name, HAVOC)
        if doc.kind is not VKind.REC or key.kind is not VKind.STR:
            return k.nxt(w, env)
        new = Val(
            f"[{doc.tla} EXCEPT !.tags = @ \\ {{{key.tla}}}]", VKind.REC, HType.DOC
        )
        return k.nxt(w, {**env, name: new})

    def _s_return(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.Return)
        if node.value is None:
            return self._record(w, env, lambda w2: k.ret(w2, NONE_VAL))
        return self.expr(
            node.value,
            w,
            env,
            lambda w2, v: self._record(w2, env, lambda w3: k.ret(w3, v)),
            self._raise_to(k, env),
        )

    def _record(self, w: str, env: Env, then: WorldK) -> str:
        """At an entry's own return: store the observed locals for invariants."""
        if not self.observe or len(self._stack) != 1 or self.nested:
            return then(w)
        sets, binders = [], []
        for name in self.observe:
            v = env.get(name, HAVOC)
            if v.kind is VKind.BOOL:
                sets.append(f"!.obs.{name} = {v.tla}")
                continue
            b = self.fresh("b")
            binders.append(b)
            sets.append(f"!.obs.{name} = {b}")
        text = self._let(f"[{w} EXCEPT {', '.join(sets)}]", then)
        return f"\\E {', '.join(binders)} \\in BOOLEAN :\n{text}" if binders else text

    def _s_raise(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.Raise)
        exc = node.exc
        if exc is None:
            cur = env.get(_EXC)
            if cur is None or cur.tla is None:
                raise self.fail(node, "bare raise outside an except handler")
            return k.exc(w, cur.tla, env)
        name = exc.func if isinstance(exc, ast.Call) else exc
        cls = self.resolve(name)
        if not (isinstance(cls, type) and cls.__name__ in _EXC_CLASSES):
            raise self.fail(node, "raise of an exception class the model does not know")
        return k.exc(w, f'"{cls.__name__}"', env)

    def _s_if(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.If)
        join = _Join(self, k.nxt)
        inner = _replace(k, nxt=join.stub)
        then = _Join(self, lambda w2, e2: self.stmts(node.body, w2, e2, inner))
        other = _Join(self, lambda w2, e2: self.stmts(node.orelse, w2, e2, inner))
        text = self.cond(
            node.test,
            w,
            env,
            lambda w2: then.stub(w2, env),
            lambda w2: other.stub(w2, env),
            k,
        )
        return join.wrap(then.wrap(other.wrap(text)))

    def _s_with(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.With)
        if len(node.items) != 1:
            raise self.fail(node, "only single-item `with` is supported")
        item = node.items[0].context_expr
        var = node.items[0].optional_vars
        if var is not None and not isinstance(var, ast.Name):
            raise self.fail(node, "unsupported `with ... as` target")
        if isinstance(item, ast.Call) and self.classify(item, env) is CallKind.MODEL:
            # open(...) and friends: the body sees the handle; exit has no modeled effect.
            def body(w2: str, v: Val) -> str:
                e2 = {**env, var.id: v} if var is not None else env
                return self.stmts(node.body, w2, e2, k)

            return self.expr(item, w, env, body, self._raise_to(k, env))
        text = ast.unparse(item)
        if any(text.startswith(p) for p in (*self.spec.ignore, *_PASSTHROUGH_CTX)):
            e2 = {**env, var.id: HAVOC} if var is not None else env
            return self.stmts(node.body, w, e2, k)
        func = ast.unparse(item.func) if isinstance(item, ast.Call) else ""
        if func not in _SUPPRESS_CTX or var is not None:
            raise self.fail(
                node, "`with` supports model=, ignore=, ExitStack and suppress contexts"
            )
        item = _as(item, ast.Call)
        caught = set().union(*(_handlers_match(self.exc_classes(a)) for a in item.args))
        join = _Join(self, k.nxt)

        def on_exc(w2: str, e: str, e2: Env) -> str:
            return f"IF {e} \\in {_tla_set(caught)} THEN {join.stub(w2, e2)} ELSE {k.exc(w2, e, e2)}"

        text = self._with_pending(
            lambda: self.stmts(
                node.body,
                w,
                env,
                _replace(k, nxt=join.stub, exc=self._share_exc(on_exc)),
            )
        )
        return join.wrap(text)

    def _s_for(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        """Over a risk report: each of its items. Otherwise the loop must
        have no modeled effect, and is skipped with its locals havoc."""
        node = _as(node, ast.For)
        if node.orelse:
            raise self.fail(node, "for/else is unsupported")
        it = env.get(node.iter.id) if isinstance(node.iter, ast.Name) else None
        if it is not None and it.htype is HType.ITEMS and it.tla is not None:
            if not isinstance(node.target, ast.Name):
                raise self.fail(node, "iterate a report into one name")
            return self._for_items(node, it.tla, node.target.id, w, env, k)
        bound = {
            n.id
            for n in ast.walk(node)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        loop_env = {**env, **dict.fromkeys(bound, HAVOC)}
        for sub in ast.walk(node):
            self._check_inert(node, sub, loop_env)
        return k.nxt(w, loop_env)

    def _for_items(
        self, node: ast.For, items: str, var: str, w: str, env: Env, k: Cont
    ) -> str:
        done = _Join(self, k.nxt)
        steps: list[_Join] = []

        def iterate(i: int, w2: str, e2: Env) -> str:
            if i == _ITEM_UNROLL:
                return done.stub(w2, e2)
            again = steps[i]
            inner = _replace(k, nxt=again.stub, cnt=again.stub, brk=done.stub)
            item = Val(f"{items}.items[{i + 1}]", VKind.STR, HType.ITEM)
            body = self.stmts(node.body, w2, {**e2, var: item}, inner)
            return f"IF Len({items}.items) <= {i} THEN {done.stub(w2, e2)} ELSE\n{body}"

        for i in range(1, _ITEM_UNROLL + 1):
            steps.append(_Join(self, lambda w2, e2, i=i: iterate(i, w2, e2)))
        text = iterate(0, w, env)
        for j in steps:
            text = j.wrap(text)
        return done.wrap(text)

    def _s_while(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        """Unroll _LOOP_UNROLL iterations. Past the bound, a condition over unmodeled
        values only is taken as false; a modeled one raises "LoopBound"."""
        node = _as(node, ast.While)
        if node.orelse:
            raise self.fail(node, "while/else is unsupported")
        timed = self._is_havoc(node.test, env)
        done = _Join(self, k.nxt)
        steps: list[_Join] = []

        def iterate(i: int, w2: str, e2: Env) -> str:
            if i == _LOOP_UNROLL:
                return done.stub(w2, e2) if timed else k.exc(w2, '"LoopBound"', e2)
            again = steps[i]
            inner = _replace(k, nxt=again.stub, cnt=again.stub, brk=done.stub)
            body = _Join(self, lambda w3, e3: self.stmts(node.body, w3, e3, inner))
            text = self.cond(
                node.test,
                w2,
                e2,
                lambda w3: body.stub(w3, e2),
                lambda w3: done.stub(w3, e2),
                k,
            )
            return body.wrap(text)

        for i in range(1, _LOOP_UNROLL + 1):
            steps.append(_Join(self, lambda w2, e2, i=i: iterate(i, w2, e2)))
        text = iterate(0, w, env)
        for j in steps:
            text = j.wrap(text)
        return done.wrap(text)

    def _is_havoc(self, test: ast.expr, env: Env) -> bool:
        """True when *test* reads no modeled field or modeled local."""
        for n in ast.walk(test):
            if self._modeled_field(n):
                return False
            if isinstance(n, ast.Name) and env.get(n.id, HAVOC).kind is not VKind.HAVOC:
                return False
        return True

    def _s_break(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        if k.brk is None:
            raise self.fail(node, "break outside a modeled loop")
        return k.brk(w, env)

    def _s_continue(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        if k.cnt is None:
            raise self.fail(node, "continue outside a modeled loop")
        return k.cnt(w, env)

    def _check_inert(self, loop: ast.For, sub: ast.AST, env: Env) -> None:
        if isinstance(sub, ast.Return | ast.Raise | ast.Yield):
            raise self.fail(loop, "loop that leaves the function is unsupported")
        targets = sub.targets if isinstance(sub, ast.Assign | ast.Delete) else []
        targets = (
            [sub.target] if isinstance(sub, ast.AugAssign | ast.AnnAssign) else targets
        )
        for t in targets:
            if any(
                self._modeled_field(n) for n in ast.walk(t)
            ) or _ENVIRON in ast.unparse(t):
                raise self.fail(loop, "loop writes modeled state")
        if isinstance(sub, ast.Call) and not self._is_pure_call(sub, env):
            raise self.fail(
                loop, "loop calls modeled I/O (bounded unrolling is not implemented)"
            )

    def _share_exc(self, fn: ExcK) -> ExcK:
        """Exception continuation emitted once; raise sites call the stub."""
        holder = _Join(self, lambda w2, e2, ev: fn(w2, ev.tla or '"?"', e2), ("e",))
        self._pending_wraps.append(holder)
        return lambda w2, e, e2: holder.stub(w2, e2, Val(e, VKind.STR))

    def _s_try(self, node: ast.stmt, w: str, env: Env, k: Cont) -> str:
        node = _as(node, ast.Try)
        kf, wraps = self._finally_cont(node, env, k) if node.finalbody else (k, [])

        def build() -> str:
            body_k = self._handler_cont(node, kf)
            if node.orelse:
                body_k = _replace(
                    body_k, nxt=lambda w2, e2: self.stmts(node.orelse, w2, e2, kf)
                )
            return self.stmts(node.body, w, env, body_k)

        text = self._with_pending(build)
        for j in wraps:
            text = j.wrap(text)
        return text

    def _with_pending(self, build: Callable[[], str]) -> str:
        """Run *build*, then wrap its text in the joins it registered."""
        saved, self._pending_wraps = self._pending_wraps, []
        try:
            text = build()
            for j in reversed(self._pending_wraps):
                text = j.wrap(text)
        finally:
            self._pending_wraps = saved
        return text

    def _handler_cont(self, node: ast.Try, kf: Cont) -> Cont:
        if not node.handlers:
            return kf
        arms = [(h, self._handler_set(h)) for h in node.handlers]

        def dispatch(w2: str, e: str, e2: Env) -> str:
            return self._dispatch(arms, w2, e, e2, kf)

        return _replace(kf, exc=self._share_exc(dispatch))

    def _handler_set(self, h: ast.ExceptHandler) -> set[str]:
        if h.type is None:
            return set(_EXC_CLASSES)
        return _handlers_match(self.exc_classes(h.type))

    def _dispatch(
        self,
        arms: list[tuple[ast.ExceptHandler, set[str]]],
        w: str,
        e: str,
        env: Env,
        kf: Cont,
    ) -> str:
        if not arms:
            return kf.exc(w, e, env)
        (h, caught), rest = arms[0], arms[1:]
        henv = {**env, _EXC: Val(e, VKind.STR)}
        if h.name:
            henv[h.name] = HAVOC
        here = self._with_pending(lambda: self.stmts(h.body, w, henv, kf))
        return f"IF {e} \\in {_tla_set(caught)} THEN\n{here}\nELSE {self._dispatch(rest, w, e, env, kf)}"

    def _finally_cont(
        self, node: ast.Try, env: Env, k: Cont
    ) -> tuple[Cont, list[_Join]]:
        fin = node.finalbody

        def after(w2: str, e2: Env, then: NextK) -> str:
            return self._with_pending(
                lambda: self.stmts(fin, w2, e2, _replace(k, nxt=then))
            )

        nxt = _Join(self, lambda w2, e2: after(w2, e2, k.nxt))
        ret = _Join(
            self, lambda w2, e2, v: after(w2, e2, lambda w3, _e3: k.ret(w3, v)), ("v",)
        )

        def on_exc(w2: str, e2: Env, ev: Val) -> str:
            e = ev.tla or '"?"'
            again = after(w2, e2, lambda w3, e3: k.exc(w3, e, e3))
            return f"IF {e} \\in {{{', '.join(_UNCATCHABLE)}}} THEN {k.exc(w2, e, e2)} ELSE\n{again}"

        exc = _Join(self, on_exc, ("e",))
        brk, cnt = k.brk, k.cnt
        kf = Cont(
            nxt.stub,
            lambda w2, v: ret.stub(w2, env, v),
            lambda w2, e, e2: exc.stub(w2, e2, Val(e, VKind.STR)),
            # break/continue through a finally run it first.
            (lambda w2, e2: after(w2, e2, brk)) if brk else None,
            (lambda w2, e2: after(w2, e2, cnt)) if cnt else None,
        )
        return kf, [exc, ret, nxt]

    # ── conditions ─────────────────────────────────────────────────

    def cond(
        self, node: ast.expr, w: str, env: Env, t: WorldK, f: WorldK, k: Cont
    ) -> str:
        if isinstance(node, ast.BoolOp):
            return self._cond_boolop(node, node.values, w, env, t, f, k)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.cond(node.operand, w, env, f, t, k)

        def branch(w2: str, v: Val) -> str:
            truth = self.truth(v)
            if truth is None:
                self._note_havoc(node)
                return f"(\n{t(w2)}\n) \\/ (\n{f(w2)}\n)"
            if truth in ("TRUE", "FALSE"):
                return t(w2) if truth == "TRUE" else f(w2)
            return f"IF {truth} THEN\n{t(w2)}\nELSE\n{f(w2)}"

        return self.expr(node, w, env, branch, self._raise_to(k, env))

    def _cond_boolop(
        self,
        node: ast.BoolOp,
        values: list[ast.expr],
        w: str,
        env: Env,
        t: WorldK,
        f: WorldK,
        k: Cont,
    ) -> str:
        head, rest = values[0], values[1:]
        if not rest:
            return self.cond(head, w, env, t, f, k)

        def tail(w2: str) -> str:
            return self._cond_boolop(node, rest, w2, env, t, f, k)

        if isinstance(node.op, ast.And):
            return self.cond(head, w, env, tail, f, k)
        return self.cond(head, w, env, t, tail, k)

    @staticmethod
    def truth(v: Val) -> str | None:
        if v.kind is VKind.BOOL:
            return v.tla
        if v.kind is VKind.NONE:
            return "FALSE"
        if v.kind is VKind.STR and v.htype not in _OPAQUE_TRUTH:
            return f"Truthy({v.tla})"
        return None

    # ── expressions ────────────────────────────────────────────────

    def expr(self, node: ast.expr, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        if isinstance(node, ast.Constant):
            return kv(w, self._const(node.value))
        if isinstance(node, ast.Name):
            return kv(w, self._name(node, env))
        if isinstance(node, ast.Dict):
            return kv(w, self._dict(node, env))
        if isinstance(node, ast.BinOp):
            return kv(w, self._binop(node, env))
        if isinstance(node, ast.Attribute):
            return self._attr(node, w, env, kv)
        if isinstance(node, ast.Tuple):
            return self._args(node.elts, w, env, lambda w2, vs: kv(w2, _tuple(vs)), kx)
        compound: dict[type, Callable[..., str]] = {
            ast.Call: self.call,
            ast.Compare: self._compare,
            ast.IfExp: self._ifexp,
            ast.Subscript: self._subscript,
            ast.BoolOp: self._boolop,
        }
        handler = compound.get(type(node))
        if handler is not None:
            return handler(node, w, env, kv, kx)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.expr(
                node.operand, w, env, lambda w2, v: kv(w2, self._not(v)), kx
            )
        neg = _negative_int(node)
        if neg is not None:
            return kv(w, self._const(neg))
        self._assert_pure(node, env)
        return kv(w, HAVOC)

    def _const(self, value: object) -> Val:
        if value is None:
            return NONE_VAL
        if isinstance(value, bool):
            return TRUE_VAL if value else FALSE_VAL
        if isinstance(value, int):
            return Val(f'"{value}"', VKind.STR)
        if isinstance(value, str):
            q = _quote(value)
            return Val(q, VKind.STR) if q is not None else HAVOC
        return HAVOC

    def _name(self, node: ast.Name, env: Env) -> Val:
        if node.id in env:
            return env[node.id]
        if node.id == "self":
            raise self.fail(node, "bare self escapes the model")
        const = self.spec.consts.get(node.id)
        if const is not None:
            q = _quote(const)
            if q is None:
                raise self.fail(node, "consts= value needs no escapes")
            return Val(q, VKind.STR)
        return HAVOC  # module constant

    def _not(self, v: Val) -> Val:
        truth = self.truth(v)
        return Val(f"~{truth}", VKind.BOOL) if truth is not None else HAVOC

    def _attr(self, node: ast.Attribute, w: str, env: Env, kv: ValK) -> str:
        fld = self._modeled_field(node)
        if fld is not None:
            return kv(w, self._field_val(fld, w))
        self._assert_pure(node.value, env)
        return kv(w, HAVOC)

    def _field_val(self, fld: str, w: str) -> Val:
        slot = self._slots.get(fld)
        if slot is not None:
            return Val(
                f"{w}.{slot}", VKind.STR, HType(slot if slot != "mem" else "memo")
            )
        return Val(f"{w}.s.{self._fields[fld]}", VKind.BOOL)

    def _ifexp(self, node: ast.IfExp, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        join = _Join(self, lambda w2, _e, v: kv(w2, v), ("v",), names=[])
        k = Cont(lambda w2, _e: w2, lambda w2, _v: w2, lambda w2, e, _e: kx(w2, e))

        def arm(branch: ast.expr) -> WorldK:
            return lambda w2: self.expr(
                branch, w2, env, lambda w3, v: join.stub(w3, {}, v), kx
            )

        return join.wrap(
            self.cond(node.test, w, env, arm(node.body), arm(node.orelse), k)
        )

    def _boolop(self, node: ast.BoolOp, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        """``a or b`` as a value: BOOL operands only (short-circuit via cond)."""
        join = _Join(self, lambda w2, _e, v: kv(w2, v), ("v",), names=[])
        k = Cont(lambda w2, _e: w2, lambda w2, _v: w2, lambda w2, e, _e: kx(w2, e))
        kinds = self._operand_kinds(node.values, env)
        if kinds != {VKind.BOOL}:
            self._assert_pure(node, env)
            return kv(w, HAVOC)
        text = self.cond(
            node,
            w,
            env,
            lambda w2: join.stub(w2, {}, TRUE_VAL),
            lambda w2: join.stub(w2, {}, FALSE_VAL),
            k,
        )
        return join.wrap(text)

    def _operand_kinds(self, values: list[ast.expr], env: Env) -> set[VKind]:
        """Kinds of BoolOp operands that are names or self fields (others: HAVOC)."""
        out = set()
        for v in values:
            if isinstance(v, ast.Name):
                out.add(env.get(v.id, HAVOC).kind)
            elif self._modeled_field(v) in self._fields:
                out.add(VKind.BOOL)
            else:
                out.add(VKind.HAVOC)
        return out

    def _dict(self, node: ast.Dict, env: Env) -> Val:
        """A dict literal is a document whose tags are its constant keys."""
        for v in node.values:
            self._assert_pure(v, env)
        keys = []
        for key in node.keys:
            q = (
                _quote(key.value)
                if isinstance(key, ast.Constant) and isinstance(key.value, str)
                else None
            )
            if q is None:
                return HAVOC
            keys.append(q)
        return Val(f"Dict({{{', '.join(keys)}}})", VKind.REC, HType.DOC)

    def _binop(self, node: ast.BinOp, env: Env) -> Val:
        """``time.time() + ttl`` is a fresh expiry; anything else is unmodeled."""
        self._assert_pure(node, env)
        clocks = [
            s
            for s in (node.left, node.right)
            if isinstance(s, ast.Call) and ast.unparse(s.func) in self.spec.clock
        ]
        if isinstance(node.op, ast.Add) and clocks:
            return Val('"ttl"', VKind.STR, HType.EXPIRY)
        return HAVOC

    def _subscript(
        self, node: ast.Subscript, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        if ast.unparse(node.value) == _ENVIRON:
            key = self._env_key(node, node.slice)
            ref = f"{w}.env.{key}"
            return f"IF {ref} = {_UNSET} THEN {kx(w, chr(34) + 'KeyError' + chr(34))} ELSE\n{kv(w, Val(ref, VKind.STR))}"

        def pick(w2: str, base: Val) -> str:
            idx = node.slice.value if isinstance(node.slice, ast.Constant) else None
            if base.htype is HType.ROW and base.tla is not None and idx in (0, 1):
                if idx == 0:
                    return kv(w2, Val(base.tla, VKind.STR, HType.VALUE))
                return kv(w2, Val(f"Expiry({base.tla})", VKind.STR, HType.EXPIRY))
            if (
                base.kind is VKind.TUPLE
                and isinstance(idx, int)
                and 0 <= idx < len(base.elts)
            ):
                return kv(w2, base.elts[idx])
            self._assert_pure(node.slice, env)
            return kv(w2, HAVOC)

        return self.expr(node.value, w, env, pick, kx)

    def _env_key(self, node: ast.AST, key: ast.expr) -> str:
        name = key.value if isinstance(key, ast.Constant) else None
        if not isinstance(name, str) or name not in self.spec.env:
            raise self.fail(node, "os.environ key not in env= (add it with its values)")
        return name

    def _compare(
        self, node: ast.Compare, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        if len(node.ops) != 1:
            self._assert_pure(node, env)
            return kv(w, HAVOC)
        op, right = node.ops[0], node.comparators[0]
        if isinstance(op, ast.In | ast.NotIn) and ast.unparse(right) == _ENVIRON:
            key = self._env_key(node, node.left)
            sym = "#" if isinstance(op, ast.In) else "="
            return kv(w, Val(f"({w}.env.{key} {sym} {_UNSET})", VKind.BOOL))
        consts = self._const_set(right)
        if isinstance(op, ast.In | ast.NotIn) and consts is not None:
            sym = "\\in" if isinstance(op, ast.In) else "\\notin"

            def member(w2: str, a: Val) -> str:
                ok = a.kind is VKind.STR and a.tla is not None
                return kv(
                    w2,
                    Val(f"({a.tla} {sym} {{{', '.join(consts)}}})", VKind.BOOL)
                    if ok
                    else HAVOC,
                )

            return self.expr(node.left, w, env, member, kx)

        def rhs(w2: str, a: Val) -> str:
            return self.expr(
                right, w2, env, lambda w3, b: kv(w3, self._cmp(op, a, b)), kx
            )

        return self.expr(node.left, w, env, rhs, kx)

    def _const_set(self, node: ast.AST) -> list[str] | None:
        """TLA strings for a tuple/list/set literal of constants, else None."""
        if not isinstance(node, ast.Tuple | ast.List | ast.Set):
            return None
        out = []
        for e in node.elts:
            v = self._const(e.value) if isinstance(e, ast.Constant) else None
            if v is None or v.kind is not VKind.STR or v.tla is None:
                return None
            out.append(v.tla)
        return out

    def _cmp(self, op: ast.cmpop, a: Val, b: Val) -> Val:
        if isinstance(
            op, ast.Is | ast.IsNot | ast.Eq | ast.NotEq
        ) and NONE_VAL.kind in (a.kind, b.kind):
            res = self._is_none(b if a.kind is VKind.NONE else a)
            if res is None:
                return HAVOC
            if not isinstance(op, ast.Is | ast.Eq):
                res = {"TRUE": "FALSE", "FALSE": "TRUE"}.get(res, f"~{res}")
            return Val(res, VKind.BOOL)
        if (
            isinstance(op, ast.In | ast.NotIn)
            and b.kind is VKind.REC
            and a.kind is VKind.STR
            and a.tla
        ):
            sym = "\\in" if isinstance(op, ast.In) else "\\notin"
            return Val(f"({a.tla} {sym} {b.tla}.tags)", VKind.BOOL)
        same = a.kind is b.kind and a.kind in (VKind.STR, VKind.BOOL)
        if isinstance(op, ast.Eq | ast.NotEq | ast.Is | ast.IsNot) and same:
            sym = "=" if isinstance(op, ast.Eq | ast.Is) else "#"
            return Val(f"({a.tla} {sym} {b.tla})", VKind.BOOL)
        return self._order(op, a, b)

    @staticmethod
    def _order(op: ast.cmpop, a: Val, b: Val) -> Val:
        """Int literals statically; an expiry against the clock by its state."""
        fn = _INT_OPS.get(type(op))
        if fn is None:
            return HAVOC
        x, y = _int_lit(a), _int_lit(b)
        if x is not None and y is not None:
            return TRUE_VAL if fn(x, y) else FALSE_VAL
        if b.htype is HType.EXPIRY and a.htype is HType.CLOCK:
            a, b, fn = (
                b,
                a,
                {int.__ge__: int.__le__, int.__gt__: int.__lt__}.get(fn, fn),
            )
        if a.htype is not HType.EXPIRY or b.htype is not HType.CLOCK:
            return HAVOC
        state = '"expired"' if fn in (int.__le__, int.__lt__) else '"ttl"'
        return Val(f"({a.tla} = {state})", VKind.BOOL)

    @staticmethod
    def _is_none(a: Val) -> str | None:
        table = {
            VKind.STR: f"({a.tla} = {_NONE})",
            VKind.NONE: "TRUE",
            VKind.BOOL: "FALSE",
            VKind.REC: "FALSE",
            VKind.TUPLE: "FALSE",
        }
        return table.get(a.kind)

    # ── calls ──────────────────────────────────────────────────────

    @staticmethod
    def _chain(func: ast.expr) -> tuple[ast.expr, list[str]]:
        """``self._db.execute`` -> (Name self, ["_db", "execute"])."""
        attrs = []
        while isinstance(func, ast.Attribute):
            attrs.append(func.attr)
            func = func.value
        return func, attrs[::-1]

    def classify(self, node: ast.Call, env: Env) -> CallKind:
        text = ast.unparse(node.func)
        fixed = self._classify_text(text)
        if fixed is not None:
            return fixed
        root, attrs = self._chain(node.func)
        if isinstance(root, ast.Call):
            return CallKind.RECV
        if isinstance(root, ast.Name) and root.id == "self" and self.is_class:
            return self._classify_self(node, attrs)
        if isinstance(root, ast.Name):
            return self._classify_name(node, root, attrs, env)
        return CallKind.PURE  # method on a literal

    def _classify_text(self, text: str) -> CallKind | None:
        if any(text.startswith(p) for p in self.spec.ignore):
            return CallKind.IGNORE
        if text in self.spec.model:
            return CallKind.MODEL
        if text in self.spec.clock:
            return CallKind.CLOCK
        if text in (*_ENV_GET, _ENV_POP):
            return CallKind.ENV
        if text in _BUILTINS:
            return CallKind.BUILTIN
        return None

    def _classify_self(self, node: ast.Call, attrs: list[str]) -> CallKind:
        if len(attrs) == 1 and attrs[0] in self._methods:
            fn = getattr(self.target, attrs[0])
            return CallKind.OPAQUE if hasattr(fn, tla.OPAQUE_ATTR) else CallKind.INLINE
        if attrs[0] in self._slots:
            return CallKind.TYPED
        raise self.fail(
            node, "call on an unmodeled field (model it or add it to ignore=)"
        )

    def _classify_name(
        self, node: ast.Call, root: ast.Name, attrs: list[str], env: Env
    ) -> CallKind:
        local = env.get(root.id)
        if local is not None and local.kind is VKind.EXTERN:
            raise self.fail(node, "unmodeled call (add it to model= or ignore=)")
        if local is not None:
            typed = local.htype is not None and attrs
            return CallKind.TYPED if typed else CallKind.PURE
        if not self.is_class and not attrs and root.id in self._methods:
            fn = getattr(self.target, root.id)
            return CallKind.OPAQUE if hasattr(fn, tla.OPAQUE_ATTR) else CallKind.INLINE
        if root.id in self._globals and root.id not in vars(builtins):
            raise self.fail(node, "unmodeled call (add it to model= or ignore=)")
        return CallKind.PURE

    def _is_pure_call(self, node: ast.Call, env: Env) -> bool:
        kind = self.classify(node, env)
        if kind is CallKind.MODEL:
            return self.spec.model[ast.unparse(node.func)] in _PURE_OPS
        if kind is CallKind.TYPED and isinstance(node.func, ast.Attribute):
            accessor = node.func.attr in ("get", "keys", "items", "values")
            return accessor and not self._item_get(node, env)
        return kind in (
            CallKind.PURE,
            CallKind.IGNORE,
            CallKind.OPAQUE,
            CallKind.BUILTIN,
            CallKind.CLOCK,
        )

    def _item_get(self, node: ast.Call, env: Env) -> bool:
        root, _attrs = self._chain(node.func)
        return (
            isinstance(root, ast.Name) and env.get(root.id, HAVOC).htype is HType.ITEM
        )

    def _assert_pure(self, node: ast.AST, env: Env) -> None:
        for sub in ast.walk(node):
            if isinstance(sub, ast.Call) and not self._is_pure_call(sub, env):
                raise self.fail(sub, "effectful call nested in an expression")

    def call(self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        kind = self.classify(node, env)
        if kind is CallKind.IGNORE:
            return kv(w, HAVOC)
        if kind is CallKind.PURE:
            self._assert_pure(node, env)
            return kv(w, HAVOC)
        if kind is CallKind.CLOCK:
            return kv(w, Val(None, VKind.HAVOC, HType.CLOCK))
        handler = {
            CallKind.INLINE: self._inline,
            CallKind.OPAQUE: self._opaque,
            CallKind.MODEL: self._model_call,
            CallKind.TYPED: self._typed_call,
            CallKind.RECV: self._recv_call,
            CallKind.ENV: self._env_call,
            CallKind.BUILTIN: self._builtin_call,
        }[kind]
        return handler(node, w, env, kv, kx)

    def _args(
        self,
        nodes: list[ast.expr],
        w: str,
        env: Env,
        then: Callable[[str, list[Val]], str],
        kx: RaiseK,
    ) -> str:
        """Evaluate *nodes* left to right, then call *then* with their values."""

        def step(i: int, w2: str, acc: list[Val]) -> str:
            if i == len(nodes):
                return then(w2, acc)
            return self.expr(
                nodes[i], w2, env, lambda w3, v: step(i + 1, w3, [*acc, v]), kx
            )

        return step(0, w, [])

    @staticmethod
    def _all_args(node: ast.Call) -> list[ast.expr]:
        return [a.value if isinstance(a, ast.Starred) else a for a in node.args] + [
            kw.value for kw in node.keywords
        ]

    def _apply(
        self,
        op: str,
        w: str,
        args: list[str],
        kind: VKind,
        htype: HType | None,
        kv: ValK,
        kx: RaiseK,
    ) -> str:
        """``Op(w, args, Ok, Raise)``."""
        w2, v2, w3, e3 = (
            self.fresh("w"),
            self.fresh("v"),
            self.fresh("w"),
            self.fresh("e"),
        )
        val = NONE_VAL if kind is VKind.NONE else Val(v2, kind, htype)
        lead = ", ".join([w, *args])
        return f"{op}({lead},\n LAMBDA {w2}, {v2}:\n{kv(w2, val)},\n LAMBDA {w3}, {e3}: {kx(w3, e3)})"

    # ── modeled calls ──────────────────────────────────────────────

    def _model_call(
        self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        op = self.spec.model[ast.unparse(node.func)]

        def then(w2: str, vals: list[Val]) -> str:
            if op in _PURE_OPS:
                return kv(w2, self._pure_op(op, vals))
            if op in _WORK_OPS:
                return self._work(node, op, w2, kv, kx)
            args = self._op_args(node, op, vals)
            kind, htype = _OP_RESULT[op]
            return self._apply(op.value, w2, args, kind, htype, kv, kx)

        return self._args(self._all_args(node), w, env, then, kx)

    @staticmethod
    def _pure_op(op: tla.Op, vals: list[Val]) -> Val:
        first = vals[0] if vals else HAVOC
        if op is tla.Op.PATH:
            path = first.tla if first.kind is VKind.STR and first.tla else _ANYPATH
            return Val(path, VKind.STR, HType.PATH)
        return (
            first if first.kind is VKind.REC else Val(_HAVOC_DOC, VKind.REC, HType.DOC)
        )

    def _op_args(self, node: ast.Call, op: tla.Op, vals: list[Val]) -> list[str]:
        first, second = (vals + [HAVOC, HAVOC])[:2]
        last = vals[-1] if vals else HAVOC
        if op is tla.Op.OPEN:
            return [_path(first), "TRUE" if self._writes(node) else "FALSE"]
        if op is tla.Op.DB_PUT:
            return [self._expiry(node, last)]
        if op is tla.Op.DB_DECODE:
            if last.tla is None:
                raise self.fail(
                    node, "DB_DECODE needs a row value as its last argument"
                )
            return [last.tla]
        table = {
            tla.Op.LOAD_ITEMS: [_path(first)],
            tla.Op.LOAD: [_path(first)],
            tla.Op.SAFE_PATH: [_path(first)],
            tla.Op.PARSE: [_doc(first)],
            tla.Op.DUMP: [_doc(first), _path(second)],
            tla.Op.REPLACE: [_path(first), _path(second)],
        }
        return table.get(op, [])

    def _expiry(self, node: ast.AST, v: Val) -> str:
        if v.kind is VKind.NONE:
            return _NONE
        if v.htype is HType.EXPIRY and v.tla is not None:
            return v.tla
        raise self.fail(
            node, "DB_PUT needs expires_at (an expiry or None) as its last argument"
        )

    @staticmethod
    def _writes(node: ast.Call) -> bool:
        mode = node.args[1] if len(node.args) > 1 else None
        for kw in node.keywords:
            mode = kw.value if kw.arg == "mode" else mode
        text = mode.value if isinstance(mode, ast.Constant) else ""
        return bool(_WRITE_MODES & set(str(text)))

    def _work(self, node: ast.Call, op: tla.Op, w: str, kv: ValK, kx: RaiseK) -> str:
        """Child / MayFail; in a child re-run they mark reentry, in a parent a
        Child may re-run every reentrant entry."""
        check = any(
            kw.arg == "check"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is True
            for kw in node.keywords
        )
        args = ["TRUE" if check else "FALSE"] if op is tla.Op.CHILD else []
        if self.nested:
            return self._let(
                f"[{w} EXCEPT !.reentry = TRUE]",
                lambda w2: self._apply(op.value, w2, args, VKind.STR, None, kv, kx),
            )
        if op is not tla.Op.CHILD or not self.reentrant:
            return self._apply(op.value, w, args, VKind.STR, None, kv, kx)
        ko, wo, vo = self.fresh("Kc"), self.fresh("w"), self.fresh("v")
        reruns = [
            f'N_{n}({w}, LAMBDA {wo}: {ko}({wo}, "result"))' for n in self.reentrant
        ]
        own = self._apply(
            op.value, w, args, VKind.STR, None, lambda w2, v: f"{ko}({w2}, {v.tla})", kx
        )
        alts = " \\/ ".join(f"(\n{t}\n)" for t in (own, *reruns))
        return f"LET {ko}({wo}, {vo}) ==\n{kv(wo, Val(vo, VKind.STR))}\nIN {alts}"

    def _typed_call(
        self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        root, attrs = self._chain(node.func)
        root = _as(root, ast.Name)
        if root.id == "self":
            recv: ast.expr = ast.Attribute(value=root, attr=attrs[0], ctx=ast.Load())
            path = ".".join(attrs[1:])
        else:
            recv, path = root, ".".join(attrs)
        return self.expr(
            recv, w, env, lambda w2, r: self._method(node, r, path, w2, env, kv, kx), kx
        )

    def _recv_call(self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        root, attrs = self._chain(node.func)
        return self.expr(
            root,
            w,
            env,
            lambda w2, r: self._method(node, r, ".".join(attrs), w2, env, kv, kx),
            kx,
        )

    def _method(
        self, node: ast.Call, r: Val, path: str, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        """``recv.path(args)`` on a modeled receiver."""
        if r.htype in (HType.MEMO, HType.BLOOM, HType.DB):
            return self._slot_call(node, r.htype, path, w, env, kv, kx)
        if r.htype is not None and (r.htype, path) in _IDENTITY:
            return kv(w, r)
        entry = _TYPED_OPS.get((r.htype, path)) if r.htype is not None else None
        if entry is None or r.tla is None:
            self._assert_pure(ast.Tuple(elts=self._all_args(node), ctx=ast.Load()), env)
            return kv(w, HAVOC)
        op, kind, htype = entry

        def then(w2: str, vals: list[Val]) -> str:
            if op == "ItemGet":
                return self._item_value(node, r, vals, w2, kv, kx)
            recv = r.tla or _ANYPATH
            doc = _doc(vals[0] if vals else HAVOC)
            args = {"WriteText": [recv, doc], "Dump": [doc, recv]}.get(op, [recv])
            return self._apply(op, w2, args, kind, htype, kv, kx)

        return self._args(self._all_args(node), w, env, then, kx)

    def _item_value(
        self, node: ast.Call, r: Val, vals: list[Val], w: str, kv: ValK, kx: RaiseK
    ) -> str:
        """``item.get(key[, default])``: the label for item_label, else unmodeled."""
        key = (
            node.args[0].value
            if node.args and isinstance(node.args[0], ast.Constant)
            else None
        )
        dflt = vals[1] if len(vals) > 1 else NONE_VAL
        label = key == self.spec.item_label

        def value(w2: str, v: Val) -> str:
            if not label:
                return kv(w2, HAVOC)
            if dflt.kind not in (VKind.STR, VKind.NONE) or dflt.tla is None:
                raise self.fail(node, "the label's default must be a constant")
            return kv(
                w2,
                Val(f'(IF {v.tla} = "absent" THEN {dflt.tla} ELSE {v.tla})', VKind.STR),
            )

        return self._apply(
            "ItemGet", w, [r.tla or _NONE], VKind.STR, HType.ITEM, value, kx
        )

    def _slot_call(
        self,
        node: ast.Call,
        htype: HType,
        path: str,
        w: str,
        env: Env,
        kv: ValK,
        kx: RaiseK,
    ) -> str:
        if htype is HType.DB:
            return self._sql_call(node, path, w, env, kv, kx)
        effect = {
            (HType.MEMO, "get"): (None, Val(f"{w}.mem", VKind.STR, HType.ENTRY)),
            (HType.MEMO, "clear"): (f"[{w} EXCEPT !.mem = {_NONE}]", NONE_VAL),
            (HType.BLOOM, "query"): (None, Val(f"{w}.bloom", VKind.BOOL)),
            (HType.BLOOM, "add"): (f"[{w} EXCEPT !.bloom = TRUE]", NONE_VAL),
        }.get((htype, path))
        if effect is None:
            raise self.fail(
                node,
                f"no model for {htype.value} .{path}() (add it to ignore= or model=)",
            )
        self._assert_pure(ast.Tuple(elts=self._all_args(node), ctx=ast.Load()), env)
        update, val = effect
        if update is None:
            return kv(w, val)
        return self._let(update, lambda w2: kv(w2, val))

    def _sql_call(
        self, node: ast.Call, path: str, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        sql = (
            node.args[0].value
            if node.args and isinstance(node.args[0], ast.Constant)
            else None
        )
        if path != "execute" or not isinstance(sql, str):
            raise self.fail(
                node,
                "db calls other than execute(<constant SQL>) need ignore= or model=",
            )
        ops = [
            op
            for prefix, op in self.spec.sql.items()
            if " ".join(sql.split()).startswith(prefix)
        ]
        if not ops:
            raise self.fail(node, "SQL not in sql= (map its prefix to an Op)")
        self._assert_pure(ast.Tuple(elts=self._all_args(node), ctx=ast.Load()), env)
        kind, htype = _OP_RESULT[ops[0]]
        return self._apply(ops[0].value, w, [], kind, htype, kv, kx)

    def _env_call(self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        """os.environ.get / os.getenv / os.environ.pop over a modeled key."""
        if not node.args:
            raise self.fail(node, "os.environ call without a key")
        key = self._env_key(node, node.args[0])

        def then(w2: str, vals: list[Val]) -> str:
            dflt = vals[0] if vals else NONE_VAL
            if dflt.tla is None:
                raise self.fail(
                    node, "os.environ default must be a constant or modeled value"
                )
            ref = f"{w2}.env.{key}"
            val = Val(f"(IF {ref} = {_UNSET} THEN {dflt.tla} ELSE {ref})", VKind.STR)
            if ast.unparse(node.func) != _ENV_POP:
                return kv(w2, val)
            update = self._let(
                f"[{w2} EXCEPT !.env.{key} = {_UNSET}]", lambda w3: kv(w3, val)
            )
            if vals:
                return update
            return f"IF {ref} = {_UNSET} THEN {kx(w2, chr(34) + 'KeyError' + chr(34))} ELSE\n{update}"

        return self._args(node.args[1:2], w, env, then, kx)

    def _builtin_call(
        self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK
    ) -> str:
        name = ast.unparse(node.func)
        if name == "isinstance":
            return self._args(
                node.args[:1],
                w,
                env,
                lambda w2, vals: kv(w2, self._isinstance(node, vals[0])),
                kx,
            )

        def then(w2: str, vals: list[Val]) -> str:
            v = vals[0] if vals else HAVOC
            if name == "bool":
                truth = self.truth(v)
                return kv(w2, Val(truth, VKind.BOOL) if truth is not None else HAVOC)
            if name == "len":
                ok = v.htype is HType.ENTRY and v.tla is not None
                return kv(w2, Val('"2"', VKind.STR) if ok else HAVOC)
            return kv(
                w2, v if v.kind in (VKind.STR, VKind.NONE) else HAVOC
            )  # str / float

        return self._args(self._all_args(node), w, env, then, kx)

    def _isinstance(self, node: ast.Call, v: Val) -> Val:
        cls = self.resolve(node.args[1]) if len(node.args) > 1 else None
        table: dict[tuple[HType, object], str] = {
            (HType.ENTRY, tuple): f"({v.tla} # {_NONE})",
            (HType.DOC, dict): f'({v.tla}.st = "ok")',
            (HType.DOC, list): f'({v.tla}.st = "list")',
            (HType.ITEMS, list): f'({v.tla}.kind # "nonlist")',
            (HType.ITEM, dict): f'({v.tla} # "nondict")',
        }
        modeled = v.htype is not None and v.tla is not None
        text = table.get((v.htype, cls)) if modeled and v.htype is not None else None
        return Val(text, VKind.BOOL) if text is not None else HAVOC

    def _opaque(self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        name = self._chain(node.func)[1][0] if self.is_class else ast.unparse(node.func)
        values = getattr(self.target, name).__tla_opaque__
        choices = "{" + ", ".join(self._const(v).tla or _NONE for v in values) + "}"
        v = self.fresh("v")

        def then(w2: str, _vals: list[Val]) -> str:
            return f"\\E {v} \\in {choices} :\n{kv(w2, Val(v, VKind.STR))}"

        return self._args(self._all_args(node), w, env, then, kx)

    def _inline(self, node: ast.Call, w: str, env: Env, kv: ValK, kx: RaiseK) -> str:
        name = self._chain(node.func)[1][0] if self.is_class else ast.unparse(node.func)
        if self._stack.count(name) >= _MAX_INLINE:
            return kx(w, '"Overflow"')
        fn = self._methods[name]

        def then(w2: str, vals: list[Val]) -> str:
            callee_env = self._bind_params(fn, node, vals)
            return self.body(fn, w2, callee_env, kv, lambda w3, e, _e: kx(w3, e))

        return self._args(
            list(node.args) + [kw.value for kw in node.keywords], w, env, then, kx
        )

    def _bind_params(self, fn: ast.FunctionDef, node: ast.Call, vals: list[Val]) -> Env:
        params = self._posargs(fn)
        n_pos = len(node.args)
        env = dict(zip(params, vals[:n_pos], strict=False))
        for kw, v in zip(node.keywords, vals[n_pos:], strict=False):
            env[kw.arg or ""] = v
        defaults = fn.args.defaults
        for p, d in zip(params[len(params) - len(defaults) :], defaults, strict=False):
            env.setdefault(
                p, self._const(d.value) if isinstance(d, ast.Constant) else HAVOC
            )
        for a, kd in zip(fn.args.kwonlyargs, fn.args.kw_defaults, strict=True):
            dflt = self._const(kd.value) if isinstance(kd, ast.Constant) else HAVOC
            env.setdefault(a.arg, dflt)
        return {p: env.get(p, HAVOC) for p in params} | {
            a.arg: env.get(a.arg, HAVOC) for a in fn.args.kwonlyargs
        }

    def body(self, fn: ast.FunctionDef, w: str, env: Env, kv: ValK, kexc: ExcK) -> str:
        """Compile *fn*'s body in a fresh frame; returns go to *kv*."""
        self._stack.append(fn.name)
        self._frames.append(self._locals_of(fn))
        saved, self._pending_wraps = self._pending_wraps, []
        ret = _Join(self, lambda w2, _e, v: kv(w2, v), ("v",), names=[])
        try:
            k = Cont(
                lambda w2, e2: self._record(
                    w2, e2, lambda w3: ret.stub(w3, {}, NONE_VAL)
                ),
                lambda w2, v: ret.stub(w2, {}, v),
                kexc,
            )
            text = self.stmts(fn.body, w, env, k)
            for j in reversed(self._pending_wraps):
                text = j.wrap(text)
        finally:
            self._pending_wraps = saved
            self._frames.pop()
            self._stack.pop()
        # The caller's continuation compiles in the caller's frame.
        return ret.wrap(text)

    # ── invariants (pure) ──────────────────────────────────────────

    def pure(self, src: str) -> str:
        """Translate an invariant/guard expression (see the module docstring)."""
        try:
            node = ast.parse(src, mode="eval").body
        except SyntaxError as e:
            raise ExtractError(f"invariant/guard is not an expression: {src}") from e
        return self._pure(node)

    def _pure(self, node: ast.expr) -> str:
        if isinstance(node, ast.BoolOp):
            sym = " /\\ " if isinstance(node.op, ast.And) else " \\/ "
            return "(" + sym.join(self._pure(v) for v in node.values) + ")"
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return f"~{self._pure(node.operand)}"
        truth = self.truth(self._pure_val(node))
        if truth is None:
            raise ExtractError(
                f"invariant/guard uses unmodeled state: {ast.unparse(node)}"
            )
        return truth

    _GHOSTS = {
        "ret": ("w.ret", VKind.STR),
        "last": ("w.last", VKind.STR),
        "raised": ("w.raised", VKind.BOOL),
        "labels": ("w.labels", VKind.SET),
    }

    def _pure_val(self, node: ast.expr) -> Val:
        if isinstance(node, ast.Constant):
            return self._const(node.value)
        if isinstance(node, ast.Name) and node.id in self._GHOSTS:
            ref, kind = self._GHOSTS[node.id]
            return Val(ref, kind)
        if isinstance(node, ast.Name) and node.id in self.observed():
            return Val(f"w.obs.{node.id}", VKind.BOOL)
        fld = self._modeled_field(node)
        if fld is not None and fld in self._fields:
            return self._field_val(fld, "w")
        if isinstance(node, ast.Subscript) and ast.unparse(node.value) == "env":
            return Val(f"w.env.{self._env_key(node, node.slice)}", VKind.STR)
        if isinstance(node, ast.Call):
            return self._pure_call(node)
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            return self._pure_cmp(
                node.ops[0],
                self._pure_val(node.left),
                self._pure_val(node.comparators[0]),
            )
        raise ExtractError(f"invariant/guard uses unmodeled state: {ast.unparse(node)}")

    def _pure_call(self, node: ast.Call) -> Val:
        name = ast.unparse(node.func)
        fid = (
            node.args[0].value
            if len(node.args) == 1 and isinstance(node.args[0], ast.Constant)
            else None
        )
        if fid not in self.files:
            raise ExtractError(f"invariant names an unknown file: {ast.unparse(node)}")
        table = {
            "file": (f'w.files["{fid}"].st', VKind.STR),
            "tags": (f'w.files["{fid}"].tags', VKind.SET),
            "tags0": (f'w.files0["{fid}"].tags', VKind.SET),
        }
        if name not in table:
            raise ExtractError(f"invariant calls {name}: use file / tags / tags0")
        ref, kind = table[name]
        return Val(ref, kind)

    def _pure_cmp(self, op: ast.cmpop, a: Val, b: Val) -> Val:
        if b.kind is VKind.SET and isinstance(op, ast.In | ast.NotIn):
            sym = "\\in" if isinstance(op, ast.In) else "\\notin"
            return Val(f"({a.tla} {sym} {b.tla})", VKind.BOOL)
        if (
            a.kind is VKind.SET
            and b.kind is VKind.SET
            and isinstance(op, ast.LtE | ast.GtE)
        ):
            x, y = (a, b) if isinstance(op, ast.LtE) else (b, a)
            return Val(f"({x.tla} \\subseteq {y.tla})", VKind.BOOL)
        return self._cmp(op, a, b)

    def observed(self) -> list[str]:
        out: list[str] = []
        for _n, es in self.entries():
            out += [o for o in es.observe if o not in out]
        return out


def _functions_of(target: type | ModuleType) -> tuple[int, dict[str, ast.FunctionDef]]:
    """First source line of *target* and its functions (a class's methods)."""
    lines, line0 = inspect.getsourcelines(target)
    tree = ast.parse(textwrap.dedent("".join(lines)))
    head = tree.body[0]
    body = (
        head.body
        if isinstance(target, type) and isinstance(head, ast.ClassDef)
        else tree.body
    )
    return max(line0, 1), {n.name: n for n in body if isinstance(n, ast.FunctionDef)}


def _tuple(vals: list[Val]) -> Val:
    return Val(None, VKind.TUPLE, elts=tuple(vals))


def _negative_int(node: ast.expr) -> int | None:
    """``-2`` parses as USub(Constant 2): its value, else None."""
    if not (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub)):
        return None
    operand = node.operand
    if isinstance(operand, ast.Constant) and type(operand.value) is int:
        return -operand.value
    return None


def _import_names(node: ast.Import | ast.ImportFrom) -> list[str]:
    return [(a.asname or a.name).split(".")[0] for a in node.names]


def _path(v: Val) -> str:
    """An abstract path id: a modeled string, else "other"."""
    return v.tla if v.kind is VKind.STR and v.tla is not None else _ANYPATH


def _doc(v: Val) -> str:
    """A document value: a modeled record, else an ok dict of unknown keys."""
    return v.tla if v.htype is HType.DOC and v.tla is not None else _HAVOC_DOC


def _name_of(target: type | ModuleType) -> str:
    return target.__qualname__ if isinstance(target, type) else target.__name__


# ── module assembly ────────────────────────────────────────────────


class Emitter:
    """Assemble the TLA+ module from compiled entries."""

    def __init__(self, comp: Compiler) -> None:
        self.comp = comp
        self.spec = comp.spec

    def variants(self, es: tla.EntrySpec) -> list[dict[str, object]]:
        names = list(es.params)
        return [
            dict(zip(names, combo, strict=True))
            for combo in itertools.product(*es.params.values())
        ]

    @staticmethod
    def _label(params: dict[str, object]) -> str:
        return " ".join(f"{k}={v}" for k, v in params.items())

    def _params(self, fn: ast.FunctionDef, pinned: dict[str, object]) -> Env:
        names = self.comp._posargs(fn) + [a.arg for a in fn.args.kwonlyargs]
        unknown = set(pinned) - set(names)
        if unknown:
            raise ExtractError(
                f"{fn.name}: params= names no argument {sorted(unknown)}"
            )
        out: Env = dict.fromkeys(names, HAVOC)
        for k, v in pinned.items():
            if v is not None and not isinstance(v, bool | int | str):
                raise ExtractError(
                    f"{fn.name}: params value {v!r}: use None, bool, int or str"
                )
            out[k] = self.comp._const(v)
        return out

    def _world(self) -> str:
        fields = ", ".join(
            f"{n} |-> {self._start(f)}" for f, n in self.comp._fields.items()
        )
        obs = ", ".join(f"{o} |-> FALSE" for o in self.comp.observed())
        return (
            f"W0 == [s |-> {f'[{fields}]' if fields else '<<>>'},\n"
            "        env |-> <<>>, env0 |-> <<>>, files |-> <<>>, files0 |-> <<>>,\n"
            f"        mem |-> {_NONE}, db |-> {_NONE}, bloom |-> FALSE,\n"
            f"        unsafe |-> FALSE, reentry |-> FALSE, labels |-> {{}}, obs |-> {f'[{obs}]' if obs else '<<>>'},\n"
            '        ret |-> "", raised |-> FALSE, calls |-> 0, last |-> "", args |-> "",\n'
            '        uncaught |-> "", overflow |-> FALSE, loopbound |-> FALSE, setup |-> ""]'
        )

    def _start(self, fld: str) -> str:
        value = self.spec.assume.get(fld, False)
        if not isinstance(value, bool):
            raise ExtractError(f"assume[{fld!r}]={value!r}: bool fields take a bool")
        return "TRUE" if value else "FALSE"

    def _starts(self) -> str:
        """Initial env, files and cache state, all explored."""
        env = ", ".join(
            f"{k} : {_tla_set({'unset', *vals})}" for k, vals in self.spec.env.items()
        )
        tags = _tla_set(set(self.spec.tags))
        files = ", ".join(
            [f"{f} : FileStart({tags})" for f in self.spec.files]
            + [f"{_SYSTEM} : {{Absent}}", f"{_OTHER} : {{Absent}}"]
        )
        cache = (
            "CacheStart"
            if self.comp._slots
            else f"{{[db |-> {_NONE}, bloom |-> FALSE]}}"
        )
        return (
            f"EnvStart == {f'[{env}]' if env else '{<<>>}'}\n"
            f"FilesStart == [{files}]\n"
            f"Starts == {cache}"
        )

    def _done(self, name: str, label: str) -> RetK:
        def done(w: str, v: Val) -> str:
            return (
                f"w' = [{w} EXCEPT !.ret = {_render(v)}, !.raised = FALSE, !.calls = @ + 1,\n"
                f'   !.last = "{name}", !.args = "{label}"]'
            )

        return done

    def _crash(self, name: str, label: str, es: tla.EntrySpec) -> ExcK:
        """Uncatchable pseudo-exceptions and those the caller handles are not NoUncaught."""
        classes = []
        for n in es.raises:
            if n not in _EXC_CLASSES:
                raise ExtractError(f"{name}: raises={n!r} is not a modeled exception")
            classes.append(_EXC_CLASSES[n])
        quiet = ", ".join(
            [
                *_UNCATCHABLE,
                *(f'"{c}"' for c in sorted(_handlers_match(tuple(classes)))),
            ]
        )

        def crash(w: str, e: str, _env: Env) -> str:
            return (
                f'w\' = [{w} EXCEPT !.ret = {e}, !.raised = TRUE, !.calls = @ + 1, !.last = "{name}",\n'
                f'   !.args = "{label}", !.overflow = @ \\/ {e} = "Overflow",\n'
                f'   !.loopbound = @ \\/ {e} = "LoopBound",\n'
                f"   !.uncaught = IF {e} \\in {{{quiet}}} THEN @ ELSE {e}]"
            )

        return crash

    def _init(self, setup: str | None) -> str:
        """Init: every start, then __init__ (Init.RUN) and the SETUP entry. A raise or
        a falsy return is kept as a failed setup (w.setup), which blocks every call."""
        comp = self.comp
        init_fn = (
            comp._methods.get("__init__")
            if comp.is_class and self.spec.init is tla.Init.RUN
            else None
        )

        def failed(w: str, e: str, _env: Env | None = None) -> str:
            return f"w = [{w} EXCEPT !.setup = {e}]"

        def keep(w: str, v: Val) -> str:
            truth = comp.truth(v)
            if truth is None:
                return f"w = {w}"
            return (
                f"IF {truth} THEN w = {w} ELSE {failed(w, chr(34) + 'False' + chr(34))}"
            )

        def run_setup(w: str, _v: Val) -> str:
            if setup is None:
                return f"w = {w}"
            fn = comp._methods[setup]
            return comp.body(fn, w, self._params(fn, {}), keep, failed)

        w0 = "W00"
        body = (
            run_setup(w0, NONE_VAL)
            if init_fn is None
            else comp.body(init_fn, w0, self._params(init_fn, {}), run_setup, failed)
        )
        return (
            "\\E e0 \\in EnvStart, f0 \\in FilesStart, c0 \\in Starts :\n"
            f"  LET {w0} == [W0 EXCEPT !.env = e0, !.env0 = e0, !.files = f0, !.files0 = f0,\n"
            "                      !.db = c0.db, !.bloom = c0.bloom] IN\n"
            f"{body}"
        )

    def _call(
        self, name: str, es: tla.EntrySpec, idx: int, pinned: dict[str, object]
    ) -> str:
        comp = self.comp
        fn = comp._methods[name]
        guard = f" /\\ {comp.pure(es.requires)}" if es.requires else ""
        label = self._label(pinned)
        comp.observe = es.observe
        try:
            body = comp.body(
                fn,
                "ws",
                self._params(fn, pinned),
                self._done(name, label),
                self._crash(name, label, es),
            )
        finally:
            comp.observe = ()
        live = 'w.setup = "" /\\ w.calls < MaxCalls'
        start = "[w EXCEPT !.labels = {}, !.env0 = w.env, !.files0 = w.files]"
        return f"Call_{name}_{idx} ==\n  {live}{guard} /\\ LET ws == {start} IN (\n{body}\n)\n"

    def _rerun(self, name: str, es: tla.EntrySpec) -> str:
        """N_<e>(wn, Kn): the entry re-run in a child process; its env dies with it."""
        comp = self.comp
        fn = comp._methods[name]
        pinned = self.variants(es)[0]

        def back(w: str, _v: Val) -> str:
            return f"Kn([{w} EXCEPT !.env = wn.env])"

        comp.nested = True
        try:
            body = comp.body(
                fn,
                "wn",
                self._params(fn, pinned),
                back,
                lambda w, _e, _env: back(w, NONE_VAL),
            )
        finally:
            comp.nested = False
        return f"N_{name}(wn, Kn(_)) ==\n{body}\n"

    def _invariants(self) -> list[str]:
        spec, comp = self.spec, self.comp
        out = [
            'NoUncaught == w.uncaught = ""',
            "RecursionBound == ~w.overflow",
            "LoopBound == ~w.loopbound",
        ]
        if spec.env:
            # Every call leaves os.environ as it found it.
            out.append("EnvRestored == w.env = w.env0")
        if comp.reentrant:
            # A re-run in a child process got past its guard to real work.
            out.append("NoReentry == ~w.reentry")
        if any(op in _WRITE_OPS for op in spec.model.values()):
            out.append("NoUnsafeWrite == ~w.unsafe")
            # A call that raised left every named file as it found it.
            out.append(
                "NoTornWrite == w.raised => "
                f'\\A f \\in DOMAIN w.files \\ {{"{_OTHER}"}} : w.files[f] = w.files0[f]'
            )
        if comp._slots:
            out.append('NoStaleHit == w.ret # "expired"')
        out += [f"{n} == {comp.pure(src)}" for n, src in spec.invariants.items()]
        return out

    def _actions(
        self, calls: list[tuple[str, tla.EntrySpec]]
    ) -> tuple[list[str], list[str]]:
        """One action per entry and params combination, plus time passing for a cache."""
        actions, names = [], []
        for n, es in calls:
            for i, pinned in enumerate(self.variants(es)):
                actions.append(self._call(n, es, i, pinned))
                names.append(f"Call_{n}_{i}")
        if self.comp._slots:
            actions.append("Tick == \\E w2 \\in Aged(w) : w' = w2")
            names.append("Tick")
        return actions, names

    def emit(self) -> Model:
        comp = self.comp
        entries = comp.entries()
        setups = [n for n, es in entries if es.phase is tla.Phase.SETUP]
        if len(setups) > 1:
            raise ExtractError(
                f"{_name_of(comp.target)}: at most one Phase.SETUP entry, got {setups}"
            )
        calls = [(n, es) for n, es in entries if es.phase is tla.Phase.CALL]
        if not calls:
            raise ExtractError(f"{_name_of(comp.target)}: no @_tla.entry functions")
        name = _ident(_name_of(comp.target).replace(".", "_"), "module name")
        init = self._init(setups[0] if setups else None)
        reruns = [self._rerun(n, es) for n, es in calls if es.reentrant]
        actions, names = self._actions(calls)
        invariants = self._invariants()
        havoc = "\n".join(f"\\*   {h}" for h in comp.havoc) or "\\*   none"
        text = "\n".join(
            [
                f"---- MODULE {name} ----",
                f"\\* Generated by tools/tla_extract.py from {_name_of(comp.target)}. Do not edit.",
                "\\* Conditions over unmodeled values, explored both ways:",
                havoc,
                "EXTENDS Naturals, TLC, Guards",
                "CONSTANT MaxCalls",
                "VARIABLE w",
                self._world(),
                self._starts(),
                *reruns,
                f"Init == {init}",
                *actions,
                "Next == " + " \\/ ".join(names),
                *invariants,
                "====",
            ]
        )
        inv_names = [i.split(" ==", 1)[0] for i in invariants]
        return Model(name, text, inv_names, list(comp.havoc))


def _render(v: Val) -> str:
    if v.kind is VKind.STR:
        return v.tla or '"?"'
    if v.kind is VKind.BOOL:
        return f'(IF {v.tla} THEN "True" ELSE "False")'
    if v.kind is VKind.NONE:
        return _NONE
    if v.kind is VKind.REC:
        return '"doc"'
    if v.kind is VKind.TUPLE:
        return '"tuple"'
    return '"?"'


def extract(target: type | ModuleType) -> Model:
    """Compile *target* into a TLA+ model.

    CPS recurses once per statement along every inlined call chain, so the
    default limit (1000) is exhausted by a few nested functions.
    """
    limit = sys.getrecursionlimit()
    sys.setrecursionlimit(max(limit, _RECURSION_LIMIT))
    try:
        return Emitter(Compiler(target)).emit()
    finally:
        sys.setrecursionlimit(limit)


# ── TLC ────────────────────────────────────────────────────────────


def find_jar() -> Path | None:
    """tla2tools.jar from $IMPACTGUARD_TLA_JAR or ~/.cache/impactguard/tla/ (tools/vendor_tla.sh)."""
    env = os.environ.get(_JAR_ENV)
    for cand in (Path(env) if env else None, _CACHE_ROOT / _JAR_NAME):
        if cand is not None and cand.is_file() and shutil.which("java"):
            return cand
    return None


def write(model: Model, out: Path, bounds: Bounds) -> None:
    """Write the module, Guards.tla and a cfg over every invariant into *out*."""
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{model.name}.tla").write_text(model.tla)
    shutil.copy(_GUARDS, out / _GUARDS.name)
    (out / f"{model.name}.cfg").write_text(model.cfg(model.invariants, bounds))


_STATES_RE = re.compile(r"(\d+) distinct states found")


def _run_tlc(model: Model, out: Path, jar: Path, cfg: str) -> tuple[str, str]:
    cmd = [
        "java", "-XX:+UseParallelGC", "-cp", str(jar), "tlc2.TLC",
        "-deadlock", "-workers", "auto", "-cleanup",
        "-metadir", str(out / "states"),
        "-config", cfg, model.name,
    ]  # fmt: skip
    proc = subprocess.run(
        cmd, cwd=out, capture_output=True, text=True, timeout=_TLC_TIMEOUT, check=False
    )
    return proc.stdout, proc.stderr


def check(model: Model, out: Path, jar: Path, bounds: Bounds) -> CheckResult:
    """Run TLC over every invariant; after a violation, again over the rest.

    TLC stops at the first violated invariant, so this takes one run plus
    one per violation, each collecting that invariant's trace.
    """
    write(model, out, bounds)
    violations: dict[str, str] = {}
    states, completed = 0, True
    left = list(model.invariants)
    cfg = f"{model.name}_left.cfg"
    while left:
        (out / cfg).write_text(model.cfg(left, bounds))
        log, err = _run_tlc(model, out, jar, cfg)
        found = _STATES_RE.findall(log)
        states = max(states, int(found[-1])) if found else states
        hit = next((i for i in left if f"Invariant {i} is violated" in log), None)
        if hit is not None:
            trace = log.split("The behavior up to this point is:", 1)[-1]
            violations[hit] = re.split(r"\n\d+ states generated", trace, maxsplit=1)[0]
            left.remove(hit)
            continue
        if "Model checking completed. No error has been found." not in log:
            # A parse or runtime error is no verdict: never report an invariant as ok.
            completed = False
            for i in left:
                violations[i] = "TLC error (no verdict):\n" + (log + err)[-4000:]
        break
    return CheckResult(completed, violations, states)


_SHOWN = (
    "last",
    "args",
    "ret",
    "env",
    "files",
    "mem",
    "db",
    "bloom",
    "labels",
    "obs",
    "unsafe",
    "reentry",
    "uncaught",
)


def _summarize(trace: str) -> str:
    """One line per state: the call taken and the slots a reader needs."""
    lines = []
    for chunk in re.split(r"\nState \d+: ", trace):
        flat = " ".join(chunk.split())
        if "w = " not in flat:
            continue
        slots = re.findall(
            r"(\w+) \|-> ((?:\[[^\[\]]*(?:\[[^\[\]]*\][^\[\]]*)*\])|<<[^>]*>>|\{[^}]*\}|\"[^\"]*\"|\w+)",
            flat,
        )
        shown = [f"{k}={v}" for k, v in slots if k in _SHOWN]
        lines.append("  " + " ".join(shown)[:500])
    return "\n".join(lines)


def _resolve(target: str) -> type | ModuleType:
    spec = MACHINES.get(target, target)
    mod, _, name = spec.partition(":")
    try:
        module = importlib.import_module(mod)
    except ImportError as e:
        raise ExtractError(
            f"unknown machine {target!r}; known: {sorted(MACHINES)} or module[:Class]"
        ) from e
    if not name:
        return module
    cls = getattr(module, name, None)
    if not isinstance(cls, type):
        raise ExtractError(f"{mod} has no class {name}")
    return cls


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("machine", help=f"{sorted(MACHINES)} or module[:Class]")
    ap.add_argument(
        "--out",
        type=Path,
        help="output dir (default ~/.cache/impactguard/tla/<machine>/)",
    )
    ap.add_argument("--check", action="store_true", help="run TLC on every invariant")
    ap.add_argument("--max-calls", type=int, default=Bounds.max_calls)
    ap.add_argument("--jar", type=Path, default=None)
    args = ap.parse_args(argv)

    out = args.out or _CACHE_ROOT / args.machine.replace(":", "_")
    bounds = Bounds(args.max_calls)
    try:
        model = extract(_resolve(args.machine))
    except ExtractError as e:
        print(f"[!] {e}", file=sys.stderr)
        return 2
    for h in model.havoc:
        print(f"[havoc] {h}")
    if not args.check:
        write(model, out, bounds)
        print(f"[*] wrote {out}/{model.name}.tla")
        return 0

    jar = args.jar or find_jar()
    if jar is None:
        print(
            "[!] tla2tools.jar or java missing: run tools/vendor_tla.sh",
            file=sys.stderr,
        )
        return 2
    res = check(model, out, jar, bounds)
    print(f"[*] {model.name}: {res.states} states, bounds calls={bounds.max_calls}")
    for inv in model.invariants:
        print(f"  {'FAIL' if inv in res.violations else 'ok  '} {inv}")
    for inv, trace in res.violations.items():
        print(f"\n[{inv}] counterexample:\n{_summarize(trace) or trace}")
    return 1 if res.violations else 0


if __name__ == "__main__":
    sys.exit(main())
