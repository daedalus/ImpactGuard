"""Small guard machines for tests/test_tla_extract.py.

Each pair is a buggy class and its fixed twin: the fix is the control that
must pass before the bug's counterexample means anything (Hard Rule 16).
"""

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from impactguard import _tla

_HOOK_ENV = {"SKIP_HOOK": ("", "1")}


@_tla.machine(env=_HOOK_ENV)
class PoppingHook:
    """Pops the guard on exit: a caller's "" comes back unset."""

    @_tla.entry()
    def run(self) -> int:
        if os.environ.get("SKIP_HOOK"):
            return 0
        os.environ["SKIP_HOOK"] = "1"
        try:
            return 1
        finally:
            os.environ.pop("SKIP_HOOK", None)


@_tla.machine(env=_HOOK_ENV)
class RestoringHook:
    """PoppingHook restoring the caller's value."""

    @_tla.entry()
    def run(self) -> int:
        saved = os.environ.get("SKIP_HOOK")
        if saved:
            return 0
        os.environ["SKIP_HOOK"] = "1"
        try:
            return 1
        finally:
            if saved is None:
                os.environ.pop("SKIP_HOOK", None)
            else:
                os.environ["SKIP_HOOK"] = saved


_CHILD = {"subprocess.run": _tla.Op.CHILD}


@_tla.machine(env=_HOOK_ENV, model=_CHILD)
class LateGuardHook:
    """Spawns git before setting the guard: the hook git re-runs gets through."""

    @_tla.entry(raises=("OSError",), reentrant=True)
    def run(self) -> int:
        saved = os.environ.get("SKIP_HOOK")
        if saved:
            return 0
        subprocess.run(["git", "status"])
        os.environ["SKIP_HOOK"] = "1"
        try:
            return 1
        finally:
            if saved is None:
                os.environ.pop("SKIP_HOOK", None)
            else:
                os.environ["SKIP_HOOK"] = saved


@_tla.machine(env=_HOOK_ENV, model=_CHILD)
class EarlyGuardHook:
    """LateGuardHook with the guard set before the spawn."""

    @_tla.entry(raises=("OSError",), reentrant=True)
    def run(self) -> int:
        saved = os.environ.get("SKIP_HOOK")
        if saved:
            return 0
        os.environ["SKIP_HOOK"] = "1"
        try:
            subprocess.run(["git", "status"])
            return 1
        finally:
            if saved is None:
                os.environ.pop("SKIP_HOOK", None)
            else:
                os.environ["SKIP_HOOK"] = saved


_SAVE_MODEL = {
    "Path": _tla.Op.PATH,
    "_is_safe": _tla.Op.SAFE_PATH,
    "open": _tla.Op.OPEN,
    "json.dump": _tla.Op.DUMP,
    "os.replace": _tla.Op.REPLACE,
}
_PATHS = ("store", "system")


def _is_safe(path: str) -> bool:
    return not path.startswith("/etc")


@_tla.machine(files=("store",), model=_SAVE_MODEL)
class UncheckedSaver:
    """Writes wherever it is told."""

    @_tla.entry(raises=("OSError",), params={"path": _PATHS})
    def save(self, path: str) -> None:
        tmp = path + ".tmp"
        Path(tmp).write_text("{}")
        os.replace(tmp, path)


@_tla.machine(files=("store",), model=_SAVE_MODEL)
class CheckedSaver:
    """UncheckedSaver behind the path-safety check."""

    @_tla.entry(raises=("OSError", "ValueError"), params={"path": _PATHS})
    def save(self, path: str) -> None:
        if not _is_safe(path):
            raise ValueError(path)
        tmp = path + ".tmp"
        Path(tmp).write_text("{}")
        os.replace(tmp, path)


@_tla.machine(files=("store",), model=_SAVE_MODEL)
class DirectSaver:
    """open("w") truncates; a failed dump leaves the old file torn."""

    @_tla.entry(raises=("OSError",), params={"path": ("store",)})
    def save(self, path: str) -> None:
        with open(path, "w") as f:
            json.dump({"k": 1}, f)


@_tla.machine(files=("store",), model=_SAVE_MODEL)
class AtomicSaver:
    """DirectSaver through a temp file and os.replace."""

    @_tla.entry(raises=("OSError",), params={"path": ("store",)})
    def save(self, path: str) -> None:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"k": 1}, f)
        os.replace(tmp, path)


_MEMO = {"_mem": _tla.Kind.MEMO}


@_tla.machine(state=_MEMO, init=_tla.Init.ASSUMED)
class StaleMemo:
    """Serves an entry without checking its expiry."""

    @_tla.entry()
    def put(self) -> None:
        self._mem["k"] = (1, time.time() + 60)

    @_tla.entry()
    def get(self) -> Any:
        entry = self._mem.get("k")
        if entry is None:
            return None
        value, _expires_at = entry
        return value


@_tla.machine(state=_MEMO, init=_tla.Init.ASSUMED)
class FreshMemo:
    """StaleMemo dropping expired entries."""

    @_tla.entry()
    def put(self) -> None:
        self._mem["k"] = (1, time.time() + 60)

    @_tla.entry()
    def get(self) -> Any:
        entry = self._mem.get("k")
        if entry is None:
            return None
        value, expires_at = entry
        if expires_at is not None and expires_at <= time.time():
            del self._mem["k"]
            return None
        return value


_GATE = {
    "model": {"run": _tla.Op.REPORT},
    "invariants": {"GateSound": 'ret != 0 or "HIGH" not in labels'},
}


def run() -> list[dict[str, str]]:
    return []


@_tla.machine(**_GATE)
class FirstItemGate:
    """Decides on the first item only."""

    @_tla.entry(raises=("OSError",))
    def enforce(self) -> int:
        report = run()
        for item in report:
            if item.get("risk", "LOW") == "HIGH":
                return 1
            break
        return 0


@_tla.machine(**_GATE)
class EveryItemGate:
    """FirstItemGate reading the whole report."""

    @_tla.entry(raises=("OSError",))
    def enforce(self) -> int:
        report = run()
        for item in report:
            if item.get("risk", "LOW") == "HIGH":
                return 1
        return 0


# ── outside the subset ──────────────────────────────────────────────


@_tla.machine(env=_HOOK_ENV)
class UnmodeledCall:
    @_tla.entry()
    def run(self) -> int:
        return os.system("true")


@_tla.machine(env=_HOOK_ENV)
class UnknownEnvKey:
    @_tla.entry()
    def run(self) -> str | None:
        return os.environ.get("HOME")


@_tla.machine(model=_CHILD)
class EffectLoop:
    @_tla.entry()
    def run(self) -> None:
        for _ in range(3):
            subprocess.run(["true"])


@_tla.machine()
class UnknownRaises:
    @_tla.entry(raises=("NotAnError",))
    def run(self) -> int:
        return 0


@_tla.machine()
class UnknownParam:
    @_tla.entry(params={"nope": (1,)})
    def run(self, path: str) -> str:
        return path


class Undecorated:
    def run(self) -> int:
        return 0
