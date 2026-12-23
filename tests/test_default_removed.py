"""A parameter that loses its default breaks callers that omit it."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from impactguard import compare
from impactguard.languages import get_extractor

if TYPE_CHECKING:
    from pathlib import Path

NO_CHANGE = {"breaking": [], "nonbreaking": [], "suppressed": []}


def _sigs(tmp_path: Path, name: str, source: str) -> list[dict[str, Any]]:
    path = tmp_path / name
    path.write_text(source + "\n", encoding="utf-8")
    extractor = get_extractor(name)
    assert extractor is not None
    return extractor.extract_signatures([str(path)])


def _diff(tmp_path: Path, name: str, old: str, new: str) -> dict[str, list[str]]:
    old_sigs = _sigs(tmp_path, name, old)
    assert compare(old_sigs, old_sigs) == NO_CHANGE  # control
    return compare(old_sigs, _sigs(tmp_path, name, new))


def _breaking(tmp_path: Path, name: str, old: str, new: str) -> list[str]:
    return _diff(tmp_path, name, old, new)["breaking"]


CS = "public class A {{ public void F({}){{}} }}"


@pytest.mark.parametrize(
    ("name", "old", "new", "lost"),
    [
        ("m.py", "def f(a=1): pass", "def f(a): pass", "m.py:f 'a'"),
        ("m.py", "def f(*, k=1): pass", "def f(*, k): pass", "m.py:f 'k'"),
        ("m.rb", "def f(a = 1)\nend", "def f(a)\nend", "m.rb:f 'a'"),
        (
            "m.js",
            "export function f(a = 1) {}",
            "export function f(a) {}",
            "m.js:f 'a'",
        ),
        (
            "m.ts",
            "export function f(a?: string) {}",
            "export function f(a: string) {}",
            "m.ts:f 'a'",
        ),
        ("a.kt", "fun f(a: Int = 1) {}", "fun f(a: Int) {}", "a.kt:f 'a'"),
        (
            "a.swift",
            "public func f(a: Int = 1) {}",
            "public func f(a: Int) {}",
            "a.swift:f 'a'",
        ),
        (
            "a.swift",
            "public protocol P {}\npublic class C { public init(q: Int = 3) {} }",
            "public protocol P {}\npublic class C { public init(q: Int) {} }",
            "a.swift:C.init 'q'",
        ),
        ("a.cs", CS.format("int a = 1"), CS.format("int a"), "a.cs:A.F 'a'"),
    ],
)
def test_regression_default_removed(
    tmp_path: Path, name: str, old: str, new: str, lost: str
) -> None:
    assert _diff(tmp_path, name, old, new) == {
        **NO_CHANGE,
        "breaking": [f"DEFAULT_REMOVED: {lost}"],
    }


@pytest.mark.parametrize(
    ("name", "old", "new"),
    [
        ("m.py", "def f(a, *, k): pass", "def f(a=1, *, k=2): pass"),  # gained
        ("m.py", "def f(a=1, *, k=2): pass", "def f(a=3, *, k=None): pass"),
        ("a.kt", "fun f(a: Int) {}", "fun f(a: Int = 1) {}"),
        ("a.kt", "fun f(a: Int = 1) {}", "fun f(a: Int = 2) {}"),
        ("a.swift", "public func f(a: Int) {}", "public func f(a: Int = 1) {}"),
        ("a.cs", CS.format("int a"), CS.format("int a = 1")),
    ],
)
def test_falsify_default_kept(tmp_path: Path, name: str, old: str, new: str) -> None:
    """Gaining a default or changing its value removes nothing."""
    assert _diff(tmp_path, name, old, new) == NO_CHANGE


@pytest.mark.parametrize(
    ("old", "new", "lost"),
    [
        ("a, b=1", "b, a", ["b"]),  # reordered: matched by name
        ("a=1, b=2", "b, a=2", ["b"]),
        ("a, b=1", "a, c, b=1", []),  # b keeps its default
        ("a=1, b=2", "b", ["b"]),  # a is gone, b is not a's successor
        ("a=1", "b", ["a"]),  # renamed in place
        ("a=1, b=2, *, k=3, j=4", "a, b, *, k, j=4", ["a", "b", "k"]),
        ("a=1, *args", "a", ["a"]),  # Python's *args is not a positional entry
        ("a=1", "*, a", []),  # REQUIRED_KWONLY_ADDED covers it
    ],
)
def test_adversarial_moved_parameters(
    tmp_path: Path, old: str, new: str, lost: list[str]
) -> None:
    breaking = _breaking(tmp_path, "m.py", f"def f({old}): pass", f"def f({new}): pass")
    prefix = "DEFAULT_REMOVED: "
    assert [b for b in breaking if b.startswith(prefix)] == [
        f"{prefix}m.py:f '{name}'" for name in lost
    ]


KT = "fun f({}) {{}}"
SWIFT = "public func f({}) {{}}"


@pytest.mark.parametrize(
    ("name", "wrap", "variadic"),
    [("a.kt", KT, "vararg r: Int"), ("a.swift", SWIFT, "r: Int...")],
)
def test_adversarial_variadic_reported_once(
    tmp_path: Path, name: str, wrap: str, variadic: str
) -> None:
    def breaking(old: str, new: str) -> list[str]:
        return _breaking(tmp_path, name, wrap.format(old), wrap.format(new))

    args_removed = f"*args_REMOVED: {name}:f"
    default_removed = f"DEFAULT_REMOVED: {name}:f"
    assert breaking(variadic, "r: Int") == [args_removed]
    # A neighbour's own default is still reported.
    assert breaking(f"a: Int = 1, {variadic}", "a: Int, r: Int") == [
        args_removed,
        f"{default_removed} 'a'",
    ]
    # Another variadic hides *args_REMOVED, so r must be reported here.
    other = variadic.replace("r:", "s:")
    assert breaking(variadic, f"r: Int, {other}") == [f"{default_removed} 'r'"]
    assert breaking("r: Int = 1", variadic) == []


def test_adversarial_default_flag_junk() -> None:
    """Junk flags never crash; an unusable old flag claims no default."""

    def sig(**flags: object) -> list[dict[str, Any]]:
        arg = {"name": "a", **flags}
        return [{"fqname": "m.py:f", "positional": [arg], "kwonly": [arg]}]

    required = sig(has_default=False)
    for junk in (None, "true", [], {}):
        assert compare(sig(has_default=junk), required)["breaking"] == []
        old = sig(has_default=True, variadic=junk)
        assert compare(old, required)["breaking"] == ["DEFAULT_REMOVED: m.py:f 'a'"]


def test_default_removed_can_be_ignored(tmp_path: Path) -> None:
    new = "# impactguard: ignore\ndef f(a): pass"
    result = _diff(tmp_path, "m.py", "def f(a=1): pass", new)
    assert result == {**NO_CHANGE, "suppressed": ["m.py:f"]}


def test_default_removed_per_overload(tmp_path: Path) -> None:
    keep = 'fun f(a: String = "") {}\n'
    old, new = f"fun f(a: Int = 1) {{}}\n{keep}", f"fun f(a: Int) {{}}\n{keep}"
    assert _breaking(tmp_path, "a.kt", old, new) == ["DEFAULT_REMOVED: a.kt:f 'a'"]


def test_default_removed_reaches_consumers() -> None:
    from impactguard.pipeline import _build_changelog_text
    from impactguard.risk_gate import parse_change_line
    from impactguard.risk_model import classify, get_severity
    from impactguard.semver import _BREAKING_PREFIXES, suggest_semver

    change = "DEFAULT_REMOVED: m.py:f 'a'"
    comparison = {"breaking": [change], "nonbreaking": []}
    assert parse_change_line(change) == {
        "change": "DEFAULT_REMOVED",
        "function": "m.py:f",
    }
    assert get_severity(change) == 0.9
    assert classify(0.9, 0, 1, 0, change_type="DEFAULT_REMOVED")[0] == "HIGH"
    assert change.startswith(_BREAKING_PREFIXES)
    assert suggest_semver(comparison) == "major"
    assert f"### Breaking Changes\n- {change}" in _build_changelog_text(comparison)


# ── Swift parameters, now extracted ──────────────────────────────────────────


def test_swift_parameters(tmp_path: Path) -> None:
    source = SWIFT.format("_ a: Int = 1, at r: Int..., c: [Int] = [2], d: inout String")
    (sig,) = _sigs(tmp_path, "a.swift", source)
    assert sig["vararg"] is True
    assert [(p["name"], p["type"], p["has_default"]) for p in sig["positional"]] == [
        ("_", "Int", True),
        ("at", "Int", True),
        ("c", "[Int]", True),
        ("d", "inout String", False),
    ]


def test_swift_overloads_differ_by_label(tmp_path: Path) -> None:
    after, before, near = (
        SWIFT.format(f"{label}: Int") + "\n" for label in ("after", "before", "near")
    )
    assert _diff(tmp_path, "a.swift", after + before, before + after + near) == {
        **NO_CHANGE,
        "nonbreaking": ["OVERLOAD_ADDED: a.swift:f (near: Int)"],
    }
    assert _breaking(tmp_path, "a.swift", after + before, before) == [
        "OVERLOAD_REMOVED: a.swift:f (after: Int)"
    ]


def test_swift_calls_make_no_arity_claim(tmp_path: Path) -> None:
    """Labels and trailing closures are not counted, so arity is unknown."""
    from impactguard.impact_analysis import analyze

    source = "public func f(a: Int = 1, b: Int) {}\nfunc g() { f(b: 2) }"
    sigs, calls = tmp_path / "sigs.json", tmp_path / "calls.json"
    sigs.write_text(json.dumps(_sigs(tmp_path, "a.swift", source)), encoding="utf-8")
    extractor = get_extractor("a.swift")
    assert extractor is not None
    found = extractor.extract_calls(tmp_path / "a.swift")
    assert [c["name"] for c in found] == ["f"]
    calls.write_text(json.dumps(found), encoding="utf-8")
    assert analyze(str(sigs), str(calls)) == []


def test_kotlin_vararg_may_be_empty(tmp_path: Path) -> None:
    from impactguard.impact_analysis import _arity_problem

    (sig,) = _sigs(tmp_path, "a.kt", KT.format("a: Int, vararg r: Int"))
    assert sig["vararg"] is True
    assert [_arity_problem({"args": n}, sig) for n in (0, 1, 5)] == [
        "missing args",
        None,
        None,
    ]
