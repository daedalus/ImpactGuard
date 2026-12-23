"""Swift methods are keyed by their enclosing type, extensions included."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

from impactguard import compare
from impactguard.languages.swift import SwiftExtractor

if TYPE_CHECKING:
    from pathlib import Path

FUNC = "public func f(a: Int) {}"


def _sigs(tmp_path: Path, source: str) -> list[dict[str, Any]]:
    path = tmp_path / "a.swift"
    path.write_text(source + "\n", encoding="utf-8")
    return SwiftExtractor().extract_signatures([str(path)])


def _names(tmp_path: Path, source: str) -> list[str]:
    return [s["fqname"].removeprefix("a.swift:") for s in _sigs(tmp_path, source)]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (f"extension S {{ {FUNC} }}", ["S.f"]),
        (f"extension A.B {{ {FUNC} }}", ["A.B.f"]),
        ("protocol P {\n func f(a: Int)\n init(a: Int)\n}", ["P.f", "P.init"]),
        (
            f"struct A {{\n struct B {{\n {FUNC}\n }}\n {FUNC}\n}}",
            ["A.B.f", "A.f"],
        ),
        (f"extension A.B {{\n enum C {{\n {FUNC}\n }}\n}}", ["A.B.C.f"]),
    ],
    ids=["extension", "dotted_extension", "protocol", "nested", "nested_in_extension"],
)
def test_regression_swift_type_scope(
    tmp_path: Path, source: str, expected: list[str]
) -> None:
    sigs = _sigs(tmp_path, source)
    assert [s["fqname"] for s in sigs] == [f"a.swift:{n}" for n in expected]
    assert [s["name"] for s in sigs] == expected
    assert [s["class_name"] for s in sigs] == [n.rpartition(".")[0] for n in expected]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        ("extension S {{ {} }}", "extension T {{ {} }}"),
        ("extension A.B {{ {} }}", "extension C.B {{ {} }}"),
        (
            "struct A {{\n struct B {{\n {}\n }}\n}}",
            "struct C {{\n struct B {{\n {}\n }}\n}}",
        ),
    ],
    ids=["extension", "dotted_extension", "nested"],
)
def test_regression_swift_twin_method_removed(
    tmp_path: Path, first: str, second: str
) -> None:
    """Losing a method is reported though another type declares its twin."""

    def sigs(in_first: str, in_second: str) -> list[dict[str, Any]]:
        return _sigs(tmp_path, f"{first.format(in_first)}\n{second.format(in_second)}")

    old = sigs(FUNC, FUNC)
    assert compare(old, old) == {"breaking": [], "nonbreaking": [], "suppressed": []}
    keys = [s["fqname"] for s in old]
    assert compare(old, sigs("", FUNC))["breaking"] == [f"REMOVED: {keys[0]}"]
    assert compare(old, sigs(FUNC, ""))["breaking"] == [f"REMOVED: {keys[1]}"]


def test_swift_same_type_move_is_silent(tmp_path: Path) -> None:
    """Falsification: moving a method within one type is not a removal."""
    empty = "struct A {\n struct B {\n }\n}\n"
    nested = f"struct A {{\n struct B {{\n {FUNC}\n }}\n}}"
    old = _sigs(tmp_path, nested)
    new = _sigs(tmp_path, f"{empty}extension A.B {{ {FUNC} }}")
    assert len(old) == len(new) == 1
    assert compare(old, new) == {"breaking": [], "nonbreaking": [], "suppressed": []}
    assert _names(tmp_path, "func f(a: Int) {}") == ["f"]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("extension A<Int>.B: P where T == [C.D]", "A.B.f"),
        ("extension A . /* C.D */\nB", "A.B.f"),
        ("@objc public extension `S`", "S.f"),
        ("struct `S`", "S.f"),
        ("extension Ü", "Ü.f"),
        # A raw `[K: V]` would put a second `:` into the fqname.
        ("extension [K: V]", "Dictionary.f"),
        ("extension [Int]", "Array.f"),
        ("extension A.B?", "Optional.f"),
        # Not extendable, and no name at all: no scope to claim.
        ("extension (Int)", "f"),
        ("extension", "f"),
    ],
)
def test_adversarial_swift_type_headers(
    tmp_path: Path, header: str, expected: str
) -> None:
    assert _names(tmp_path, f"{header} {{ {FUNC} }}") == [expected]


PLAIN = "func f(a: Int) {}"


def _exported(tmp_path: Path, source: str) -> list[bool]:
    return [s["exported"] for s in _sigs(tmp_path, source)]


@pytest.mark.parametrize(
    ("source", "removed"),
    [
        (f"public extension S {{\n{PLAIN}\n}}", "S.f"),
        ("public protocol P {\nfunc f(a: Int)\n}", "P.f"),
        ("public extension S {\nprotocol P {\nfunc f(a: Int)\n}\n}", "S.P.f"),
    ],
    ids=["extension", "protocol", "protocol_in_extension"],
)
def test_regression_swift_implicit_public(
    tmp_path: Path, source: str, removed: str
) -> None:
    """Members take the access of a public extension or protocol."""
    old = _sigs(tmp_path, source)
    assert [s["exported"] for s in old] == [True]
    assert compare(old, old)["breaking"] == []
    assert compare(old, [])["breaking"] == [f"REMOVED: a.swift:{removed}"]


@pytest.mark.parametrize(
    "source",
    [
        f"extension S {{\n{PLAIN}\n}}",
        "protocol P {\nfunc f(a: Int)\n}",
        # A public nominal type leaves its members internal.
        f"public struct S {{\n{PLAIN}\n}}",
        f"public extension S {{\nstruct T {{\n{PLAIN}\n}}\n}}",
        "public extension S {\nprivate protocol P {\nfunc f(a: Int)\n}\n}",
    ],
)
def test_swift_internal_members_stay_private(tmp_path: Path, source: str) -> None:
    """Falsification: only a public extension or protocol lends its access."""
    assert _exported(tmp_path, source) == [False]


@pytest.mark.parametrize(
    ("header", "member", "expected"),
    [
        ("@objc public extension S", PLAIN, [True]),
        ("public extension S", f"@objc {PLAIN}", [True]),
        *(
            ("public extension S", f"{access} {PLAIN}", [False])
            for access in ("private", "fileprivate", "internal", "package")
        ),
        ("private extension S", f"public {PLAIN}", [True]),
        # Local functions are never members.
        ("public extension S", f"private func a() {{\n{PLAIN}\n}}", [False, False]),
        ("public extension S", f"var x: Int {{\n{PLAIN}\nreturn 1 }}", [False]),
        ("extension S", f"func a(b: Int = 1) {{}} // public\n{PLAIN}", [False, False]),
    ],
)
def test_adversarial_swift_member_access(
    tmp_path: Path, header: str, member: str, expected: list[bool]
) -> None:
    assert _exported(tmp_path, f"{header} {{\n{member}\n}}") == expected
