"""Markers that tools/tla_extract.py turns into a TLA+ model.

Every marker only attaches its spec and returns the object, so the runtime
cost is zero. The extractor reads the spec back, walks the source's AST and
emits a TLA+ module whose outcomes come from formal/tla/Guards.tla.

A class is a machine through ``@machine``; a module of functions through a
module-level ``__tla_machine__ = spec(...)``:

    __tla_machine__ = _tla.spec(env={"SKIP_HOOK": ("", "1")}, ...)

    @_tla.entry(reentrant=True)
    def hook() -> int: ...
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TypeVar

T = TypeVar("T")

MACHINE_ATTR = "__tla_machine__"
ENTRY_ATTR = "__tla_entry__"
OPAQUE_ATTR = "__tla_opaque__"


class Kind(Enum):
    """Abstract type of a modeled class field."""

    BOOL = "bool"
    MEMO = "memo"  # dict key -> (value, expires_at): one abstract key's entry
    BLOOM = "bloom"  # membership filter: one abstract key's bit
    DB = "db"  # sqlite connection: one abstract key's row


class Op(Enum):
    """Guards.tla operator a call is modeled by."""

    CHILD = "Child"  # subprocess.run or a helper that spawns one; may re-run hooks
    MAY_FAIL = "MayFail"  # in-process work that returns or raises
    FLAG = "Flag"  # config lookup returning a bool
    REPORT = "Report"  # risk_gate.run: a list of dict risk items, or OSError
    OPEN = "Open"  # open(path[, mode]) -> file handle
    LOAD_ITEMS = "LoadItems"  # json.load of a risk report: list, non-list, or error
    LOAD = "Load"  # json.load(f) -> document
    PARSE = "Parse"  # json.loads(text) -> document
    DUMP = "Dump"  # json.dump(doc, f)
    DUMPS = "Dumps"  # json.dumps(doc) -> text
    SAFE_PATH = "SafePath"  # path-safety predicate
    PATH = "PathOf"  # pathlib.Path(p): the same abstract path
    REPLACE = "Replace"  # os.replace(src, dst): atomic rename
    DB_GET = "DbGet"  # SELECT the key's row
    DB_PUT = "DbPut"  # persist (value, expires_at)
    DB_DEL = "DbDel"  # delete the key's row
    DB_CLEAR = "DbClear"  # delete every row
    DB_EXPIRE = "DbExpire"  # delete expired rows
    DB_PRUNE = "DbPrune"  # LRU eviction
    DB_DECODE = "DbDecode"  # decode a row value; evict it when corrupt
    BLOOM_SYNC = "BloomSync"  # rebuild the filter from the table


class Init(Enum):
    """Where a class model's initial state comes from."""

    RUN = "run"  # compile __init__
    ASSUMED = "assumed"  # skip __init__; fields start at defaults plus `assume`


class Phase(Enum):
    """When the caller invokes an entry."""

    SETUP = "setup"  # once, from Init; a failure is checked by SetupCleanup
    CALL = "call"  # any number of times after setup


@dataclass(frozen=True)
class MachineSpec:
    """Model boundary of one class or module."""

    state: dict[str, Kind] = field(default_factory=dict)
    invariants: dict[str, str] = field(default_factory=dict)
    model: dict[str, Op] = field(default_factory=dict)
    ignore: tuple[str, ...] = ()
    env: dict[str, tuple[str, ...]] = field(default_factory=dict)
    files: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    consts: dict[str, str] = field(default_factory=dict)
    sql: dict[str, Op] = field(default_factory=dict)
    clock: tuple[str, ...] = ("time.time", "time.monotonic")
    item_label: str = "risk"
    init: Init = Init.RUN
    assume: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class EntrySpec:
    """One caller-visible function or method."""

    phase: Phase = Phase.CALL
    requires: str | None = None
    raises: tuple[str, ...] = ()
    params: dict[str, tuple[object, ...]] = field(default_factory=dict)
    observe: tuple[str, ...] = ()
    reentrant: bool = False


def spec(  # noqa: PLR0913 - one keyword per model boundary
    *,
    state: dict[str, Kind] | None = None,
    invariants: dict[str, str] | None = None,
    model: dict[str, Op] | None = None,
    ignore: tuple[str, ...] = (),
    env: dict[str, tuple[str, ...]] | None = None,
    files: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    consts: dict[str, str] | None = None,
    sql: dict[str, Op] | None = None,
    item_label: str = "risk",
    init: Init = Init.RUN,
    assume: dict[str, object] | None = None,
) -> MachineSpec:
    """Build a machine spec.

    Args:
        state: modeled class fields and their kinds; other fields are dropped.
        invariants: name -> Python expression checked between calls (see the
            extractor's docstring for the names it may use).
        model: dotted call text -> Guards.tla operator.
        ignore: dotted call-text prefixes with no modeled effect (logging).
        env: os.environ keys -> the values each may hold (plus unset).
        files: abstract file ids paths may name; "system" and "other" are added.
        tags: keys a JSON document file may hold initially.
        consts: module constant -> the abstract value it stands for.
        sql: SQL text prefix -> operator, for ``<db field>.execute(sql, ...)``.
        item_label: the risk-item key whose value the gate decides on.
        init: Init.ASSUMED skips a class __init__ too heavy to model.
        assume: initial field values for Init.ASSUMED.
    """
    return MachineSpec(
        dict(state or {}),
        dict(invariants or {}),
        dict(model or {}),
        ignore,
        dict(env or {}),
        files,
        tags,
        dict(consts or {}),
        dict(sql or {}),
        item_label=item_label,
        init=init,
        assume=dict(assume or {}),
    )


def machine(**kwargs: Any) -> Callable[[type[T]], type[T]]:
    """Mark a class as a state machine; takes the keywords of :func:`spec`."""
    built = spec(**kwargs)

    def mark(cls: type[T]) -> type[T]:
        setattr(cls, MACHINE_ATTR, built)
        return cls

    return mark


def entry(  # noqa: PLR0913 - one keyword per caller contract
    phase: Phase = Phase.CALL,
    requires: str | None = None,
    raises: tuple[str, ...] = (),
    params: dict[str, tuple[object, ...]] | None = None,
    observe: tuple[str, ...] = (),
    reentrant: bool = False,
) -> Callable[[T], T]:
    """Mark a function or method the caller invokes.

    Args:
        phase: when the caller invokes it.
        requires: caller-side guard, a Python expression over modeled state.
        raises: exception classes the caller catches; escaping them is not
            NoUncaught.
        params: argument -> the values it is checked with (None, bool, str or
            int); one action per combination. Other arguments are unmodeled.
        observe: locals recorded at return, for invariants.
        reentrant: a Child call may run this entry again in the child process
            (a git hook re-triggered by the git it runs).
    """
    built = EntrySpec(phase, requires, raises, dict(params or {}), observe, reentrant)

    def mark(fn: T) -> T:
        setattr(fn, ENTRY_ATTR, built)
        return fn

    return mark


def opaque(*returns: object) -> Callable[[T], T]:
    """Model a function as a black box returning one of *returns*."""

    def mark(fn: T) -> T:
        setattr(fn, OPAQUE_ATTR, tuple(returns))
        return fn

    return mark
