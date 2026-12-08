"""tools/tla_extract.py: AST -> TLA+ extraction of the guard subsystems."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import tla_extract  # noqa: E402

from impactguard import _tla  # noqa: E402
from tests import tla_fixtures as fx  # noqa: E402

_JAR = tla_extract.find_jar()
needs_tlc = pytest.mark.skipif(
    _JAR is None, reason="tla2tools.jar missing (formal/vendor_tla.sh)"
)


def _check(target, tmp_path: Path) -> tla_extract.CheckResult:
    model = tla_extract.extract(target)
    return tla_extract.check(model, tmp_path, _JAR, tla_extract.Bounds())


# ── Falsification + control (Hard Rules 13, 16) ─────────────────────


@needs_tlc
@pytest.mark.parametrize(
    ("fixed", "buggy", "invariant"),
    [
        (fx.RestoringHook, fx.PoppingHook, "EnvRestored"),
        (fx.EarlyGuardHook, fx.LateGuardHook, "NoReentry"),
        (fx.CheckedSaver, fx.UncheckedSaver, "NoUnsafeWrite"),
        (fx.AtomicSaver, fx.DirectSaver, "NoTornWrite"),
        (fx.FreshMemo, fx.StaleMemo, "NoStaleHit"),
        (fx.EveryItemGate, fx.FirstItemGate, "GateSound"),
    ],
)
def test_violation_only_when_buggy(tmp_path, fixed, buggy, invariant):
    control = _check(fixed, tmp_path / "fixed")
    assert control.completed and not control.violations

    res = _check(buggy, tmp_path / "buggy")
    assert res.completed
    assert set(res.violations) == {invariant}


# ── Adversarial: outside the subset fails loudly ────────────────────


def _line_of(cls, needle: str) -> int:
    src = Path(fx.__file__).read_text().splitlines()
    start = next(i for i, s in enumerate(src) if s.startswith(f"class {cls.__name__}"))
    return next(i for i in range(start, len(src)) if needle in src[i]) + 1


@pytest.mark.parametrize(
    ("cls", "needle"),
    [
        (fx.UnmodeledCall, "os.system("),
        (fx.UnknownEnvKey, '"HOME"'),
        (fx.EffectLoop, "for _ in"),
    ],
)
def test_outside_subset_rejected_at_line(cls, needle):
    with pytest.raises(tla_extract.ExtractError) as err:
        tla_extract.extract(cls)
    assert f"tla_fixtures.py:{_line_of(cls, needle)}" in str(err.value)


@pytest.mark.parametrize("cls", [fx.UnknownRaises, fx.UnknownParam, fx.Undecorated])
def test_bad_spec_rejected(cls):
    with pytest.raises(tla_extract.ExtractError):
        tla_extract.extract(cls)


def test_cli_writes_nothing(tmp_path):
    rc = tla_extract.main(["tests.tla_fixtures:UnmodeledCall", "--out", str(tmp_path)])
    assert rc != 0
    assert not any(tmp_path.iterdir())


def test_unknown_machine_rejected():
    assert tla_extract.main(["no_such_module_xyz"]) == 2


def test_markers_are_identity():
    def f():
        return 1

    assert _tla.entry()(f) is f
    assert _tla.opaque(1)(f) is f
    assert _tla.machine()(fx.Undecorated) is fx.Undecorated


# ── Real subsystems ─────────────────────────────────────────────────


@pytest.mark.parametrize("name", sorted(tla_extract.MACHINES))
def test_machine_extracts(name):
    """Every registered subsystem stays inside the subset (no TLC needed)."""
    model = tla_extract.extract(tla_extract._resolve(name))
    assert "Init ==" in model.tla
    assert "Call_" in model.tla


@needs_tlc
@pytest.mark.parametrize("name", sorted(tla_extract.MACHINES))
def test_machine_check_runs(tmp_path, name):
    model = tla_extract.extract(tla_extract._resolve(name))
    res = tla_extract.check(model, tmp_path, _JAR, tla_extract.Bounds())
    assert res.completed
    assert set(res.violations) <= set(model.invariants)
