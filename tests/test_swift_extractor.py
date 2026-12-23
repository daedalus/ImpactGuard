"""Swift parameter extraction and its effect on compare() and analyze()."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from impactguard import compare
from impactguard.impact_analysis import analyze
from impactguard.languages.swift import SwiftExtractor

if TYPE_CHECKING:
    from pathlib import Path

UNCHANGED: dict[str, list[str]] = {"breaking": [], "nonbreaking": [], "suppressed": []}

Param = tuple[str, "str | None", bool]


def _sigs(tmp_path: Path, source: str) -> list[dict[str, Any]]:
    path = tmp_path / "a.swift"
    path.write_text(source + "\n", encoding="utf-8")
    return SwiftExtractor().extract_signatures([str(path)])


def _params(sig: dict[str, Any]) -> list[Param]:
    return [(p["name"], p["type"], p["has_default"]) for p in sig["positional"]]


def _diff(tmp_path: Path, old: str, new: str) -> dict[str, list[str]]:
    old_sigs = _sigs(tmp_path, old)
    assert compare(old_sigs, old_sigs) == UNCHANGED  # control
    return compare(old_sigs, _sigs(tmp_path, new))


# ── extraction ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ("", []),
        ("a: Int, b: String", [("a", "Int", False), ("b", "String", False)]),
        # defaults: only the parameter before the `=` is optional
        ("a: Int = 1, b: Int", [("a", "Int", True), ("b", "Int", False)]),
        ("a: Int, b: X = .foo", [("a", "Int", False), ("b", "X", True)]),
        # the label is what callers write, so it is the name
        ("with d: Int", [("with", "Int", False)]),
        ("_ c: Int", [("_", "Int", False)]),
        ("_: Int", [("_", "Int", False)]),
        ("`in`: Int", [("in", "Int", False)]),
        # modifiers belong to the type
        ("a: inout [Int]", [("a", "inout [Int]", False)]),
        (
            "a: @escaping (Int) -> Void",
            [("a", "@escaping (Int) -> Void", False)],
        ),
        ("a: Int?, b: Int!", [("a", "Int?", False), ("b", "Int!", False)]),
        ("a: isolated A, b: Int", [("a", "isolated A", False), ("b", "Int", False)]),
    ],
)
def test_regression_swift_params(
    tmp_path: Path, params: str, expected: list[Param]
) -> None:
    for source in (
        f"public func f({params}) {{}}",
        f"public protocol P {{ func f({params}) }}",
        f"public class A {{ public init({params}) {{}} }}",
        f"public struct A {{ public init?({params}) {{}} }}",
    ):
        (sig,) = _sigs(tmp_path, source)
        assert _params(sig) == expected
        assert sig["vararg"] is False


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ("_ xs: Int...", [("_", "Int", True)]),
        ("xs: Int..., b: Int", [("xs", "Int", True), ("b", "Int", False)]),
    ],
)
def test_swift_variadic(tmp_path: Path, params: str, expected: list[Param]) -> None:
    """A variadic parameter accepts zero arguments, so it is optional."""
    (sig,) = _sigs(tmp_path, f"public func f({params}) {{}}")
    assert _params(sig) == expected
    assert sig["vararg"] is True


def test_regression_swift_init_name(tmp_path: Path) -> None:
    """An identifier used as a default value became the initialiser's name."""
    (sig,) = _sigs(tmp_path, "struct S { init(x: Int = foo) {} }")
    assert sig["name"] == "S.init"


@pytest.mark.parametrize(
    ("result", "expected"),
    [("", "Void"), ("-> ()", "Void"), ("-> Void", "Void"), ("-> Int?", "Int?")],
)
def test_swift_return_type(tmp_path: Path, result: str, expected: str) -> None:
    (sig,) = _sigs(tmp_path, f"func f() {result} {{}}")
    assert sig["return_type"] == expected


def test_adversarial_swift_params(tmp_path: Path) -> None:
    """Parameter-like text in defaults, comments and bodies is not a parameter."""
    source = (
        'public func f(a: (Int) -> Int = { (z: Int) in z }, b: String = "x: Int, y: Int",\n'
        "  // c: Int = 1\n"
        "  d: [String: Int] /* = [:] */, e: Int /* ... */ = g(h: 1)) -> Int {\n"
        "  let k = { (q: Int...) in q }\n"
        "}"
    )
    (sig,) = _sigs(tmp_path, source)
    assert _params(sig) == [
        ("a", "(Int) -> Int", True),
        ("b", "String", True),
        ("d", "[String: Int]", False),
        ("e", "Int", True),
    ]
    assert sig["vararg"] is False


@pytest.mark.parametrize(
    "junk", ["func f(a:", "func f(a: Int = ", "init(", "func f(,)"]
)
def test_adversarial_swift_truncated(tmp_path: Path, junk: str) -> None:
    for sig in _sigs(tmp_path, junk):
        assert all(p["name"] for p in sig["positional"])


# ── compare ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("old", "new", "breaking"),
    [
        ("a: Int", "a: String", ["TYPE_CHANGED: a.swift:f arg 'a' Int -> String"]),
        (
            "a: Int",
            "a: inout Int",
            ["TYPE_CHANGED: a.swift:f arg 'a' Int -> inout Int"],
        ),
        ("a: Int, b: Int", "a: Int", ["POSITIONAL_REMOVED: a.swift:f"]),
        ("a: Int", "a: Int, b: Int", ["REQUIRED_POSITIONAL_ADDED: a.swift:f"]),
        ("a: Int", "b: Int", ["POSITIONAL_REORDER/RENAME: a.swift:f"]),
        ("a: Int", "_ a: Int", ["POSITIONAL_REORDER/RENAME: a.swift:f"]),
        ("a: Int...", "a: Int", ["*args_REMOVED: a.swift:f"]),
    ],
)
def test_regression_swift_param_change(
    tmp_path: Path, old: str, new: str, breaking: list[str]
) -> None:
    template = "public func f({}) {{}}"
    result = _diff(tmp_path, template.format(old), template.format(new))
    assert result["breaking"] == breaking


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("with a: Int", "with b: Int"),
        ("_ a: Int", "_ b: Int"),
        ("a: Int", "a: Int, b: Int = 1"),
        ("a: Int", "a: Int, b: Int..."),
        ("a: Int", "\n  a:   Int // same\n"),
    ],
)
def test_falsification_swift_compatible(tmp_path: Path, old: str, new: str) -> None:
    """Changes no caller can observe must not be reported as breaking."""
    template = "public func f({}) {{}}"
    result = _diff(tmp_path, template.format(old), template.format(new))
    assert result["breaking"] == []


# ── overloads ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("first", "second", "labels"),
    [
        ("(a: Int)", "(a: String)", ("(a: Int) -> Void", "(a: String) -> Void")),
        ("(a: Int)", "(b: Int)", ("(a: Int) -> Void", "(b: Int) -> Void")),
        ("(a: Int)", "(_ a: Int)", ("(a: Int) -> Void", "(_: Int) -> Void")),
        ("() -> Int", "() -> String", ("() -> Int", "() -> String")),
        ("() -> Int", "()", ("() -> Int", "() -> Void")),
        ("()", "() async", ("() -> Void", "() async -> Void")),
    ],
)
def test_regression_swift_overload_removed(
    tmp_path: Path, first: str, second: str, labels: tuple[str, str]
) -> None:
    """Overloads may differ only by label, return type or ``async``."""
    one, two = (f"public func f{s} {{}}\n" for s in (first, second))
    assert _diff(tmp_path, one + two, two + one) == UNCHANGED
    for kept, removed in ((two, labels[0]), (one, labels[1])):
        result = _diff(tmp_path, one + two, kept)
        assert result["breaking"] == [f"OVERLOAD_REMOVED: a.swift:f {removed}"]
        result = _diff(tmp_path, kept, one + two)
        assert result["breaking"] == []
        assert result["nonbreaking"] == [f"OVERLOAD_ADDED: a.swift:f {removed}"]


def test_swift_init_overload_removed(tmp_path: Path) -> None:
    source = "public struct S {{ {} }}"
    one, two = "public init(a: Int) {}\n", "public init(b: Int) {}\n"
    result = _diff(tmp_path, source.format(one + two), source.format(two))
    assert result["breaking"] == ["OVERLOAD_REMOVED: a.swift:S.init (a: Int)"]


def test_falsification_swift_overload_edit(tmp_path: Path) -> None:
    """Renaming an internal name is no change; an edited overload is one."""
    other = "public func f(b: Int) {}\n"
    old = "public func f(a x: Int) -> Int {}\n" + other
    new = other + "public func f(a y: Int) -> Int {}\n"
    assert _diff(tmp_path, old, new) == UNCHANGED
    result = _diff(tmp_path, old, new.replace("-> Int", "-> String"))
    assert result == {
        **UNCHANGED,
        "breaking": ["RETURN_TYPE_CHANGED: a.swift:f Int -> String"],
    }


# ── call sites ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("params", "call", "problems"),
    [
        ("_ a: Int, _ b: Int", "f(1, 2)", []),
        ("a: Int, b: Int", "f(a: 1, b: 2)", []),
        ("a: Int, _ b: Int", "f(a: 1, 2)", []),
        ("a: Int = 1, b: Int", "f(b: 2)", []),
        ("xs: Int..., b: Int", "f(xs: 1, 2, 3, b: 4)", []),
        ("_ xs: Int...", "f()", []),
        ("_ a: Int, body: () -> Void", "f(1) { g() }", []),
        ("body: () -> Void", "f { g() }", []),
        ("_ a: Int, _ b: Int", "f(1)", ["missing args"]),
        ("a: Int, b: Int", "f(b: 1)", ["missing args"]),
        ("_ a: Int", "f(1, 2)", ["too many args"]),
    ],
)
def test_regression_swift_call_arity(
    tmp_path: Path, params: str, call: str, problems: list[str]
) -> None:
    """Every Swift call was extracted with zero arguments."""
    sigs = tmp_path / "sigs.json"
    source = f"public func f({params}) {{}}"
    sigs.write_text(json.dumps(_sigs(tmp_path, source)), encoding="utf-8")
    caller = tmp_path / "b.swift"
    caller.write_text(f"func m() {{ {call} }}\n", encoding="utf-8")
    found = [c for c in SwiftExtractor().extract_calls(caller) if c["name"] == "f"]
    assert len(found) == 1
    calls = tmp_path / "calls.json"
    calls.write_text(json.dumps(found), encoding="utf-8")
    assert [i["change"] for i in analyze(str(sigs), str(calls))] == problems
