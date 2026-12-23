"""Overload-aware comparison and sync/async calling-convention changes."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from impactguard import compare
from impactguard.languages import get_extractor

if TYPE_CHECKING:
    from pathlib import Path

JAVA = "public class A {{ {} }}"
CSHARP = "public class A {{ {} }}"
CPP = "class A {{ public: {} }};"

INT = "public void f(int a){} "
STR = "public void f(String a){} "


def _sigs(tmp_path: Path, name: str, source: str) -> list[dict[str, Any]]:
    path = tmp_path / name
    path.write_text(source + "\n", encoding="utf-8")
    extractor = get_extractor(name)
    assert extractor is not None
    return extractor.extract_signatures([str(path)])


def _diff(tmp_path: Path, name: str, old: str, new: str) -> dict[str, list[str]]:
    old_sigs = _sigs(tmp_path, name, old)
    assert compare(old_sigs, old_sigs)["breaking"] == []  # control
    return compare(old_sigs, _sigs(tmp_path, name, new))


def _java(tmp_path: Path, old: str, new: str) -> dict[str, list[str]]:
    return _diff(tmp_path, "A.java", JAVA.format(old), JAVA.format(new))


# ── overloads ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("name", "wrap", "first", "second", "types"),
    [
        ("A.java", JAVA, INT, STR, ("int", "String")),
        (
            "a.cs",
            CSHARP,
            "public void f(int a){} ",
            "public void f(string a){} ",
            ("int", "string"),
        ),
        ("a.cpp", CPP, "void f(int a); ", "void f(double a); ", ("int", "double")),
        (
            "a.kt",
            "{}",
            "fun f(a: Int) {}\n",
            "fun f(a: String) {}\n",
            ("Int", "String"),
        ),
    ],
)
def test_regression_overload_removed(
    tmp_path: Path, name: str, wrap: str, first: str, second: str, types: Any
) -> None:
    """Removing either overload is reported, whichever is declared last."""
    both = wrap.format(first + second)
    for kept, removed in ((second, types[0]), (first, types[1])):
        breaking = _diff(tmp_path, name, both, wrap.format(kept))["breaking"]
        assert len(breaking) == 1
        assert breaking[0].startswith("OVERLOAD_REMOVED: ")
        assert breaking[0].endswith(f"f ({removed})")


def test_overload_added_is_nonbreaking(tmp_path: Path) -> None:
    for new in (INT + STR, STR + INT):
        result = _java(tmp_path, INT, new)
        assert result["breaking"] == []
        assert result["nonbreaking"] == ["OVERLOAD_ADDED: A.java:A.f (String)"]


def test_overload_order_is_irrelevant(tmp_path: Path) -> None:
    result = _java(tmp_path, INT + STR, STR + INT)
    assert result == {"breaking": [], "nonbreaking": [], "suppressed": []}


def test_overload_edit_is_paired(tmp_path: Path) -> None:
    """One changed overload is a change, not a removal plus an addition."""
    result = _java(tmp_path, INT + STR, "public void f(long a){} " + STR)
    assert result["breaking"] == ["TYPE_CHANGED: A.java:A.f arg 'a' int -> long"]
    assert result["nonbreaking"] == []


def test_regression_private_overload_hid_public(tmp_path: Path) -> None:
    """A private overload declared last dropped the public ones from the diff."""
    private = "private void f(char c){} "
    result = _java(tmp_path, INT + STR + private, STR + private)
    assert result["breaking"] == ["OVERLOAD_REMOVED: A.java:A.f (int)"]
    result = _java(tmp_path, INT + private, INT)
    assert result == {"breaking": [], "nonbreaking": [], "suppressed": []}


def test_whole_overload_group_removed(tmp_path: Path) -> None:
    result = _java(tmp_path, INT + STR, "")
    assert result["breaking"] == ["REMOVED: A.java:A.f"]


def test_overload_ignore_is_per_overload(tmp_path: Path) -> None:
    ignored = "\n// impactguard: ignore\npublic void f(char a){}\n"
    result = _java(tmp_path, INT + STR + ignored, INT)
    assert result["breaking"] == ["OVERLOAD_REMOVED: A.java:A.f (String)"]
    assert result["suppressed"] == ["A.java:A.f"]


def test_partly_deprecated_group_removal_breaks() -> None:
    def sig(type_: str, decorators: list[str]) -> dict[str, Any]:
        arg = {"name": "a", "has_default": False, "type": type_}
        return {
            "fqname": "A.java:A.f",
            "positional": [arg],
            "kwonly": [],
            "decorators": decorators,
        }

    live, old = sig("int", []), sig("long", ["deprecated"])
    assert compare([live, old], [])["breaking"] == ["REMOVED: A.java:A.f"]
    assert compare([old], [])["breaking"] == []


def test_redefinition_is_not_an_overload(tmp_path: Path) -> None:
    """Python has no overloads: the last definition is the only one callable."""
    old = "def f(a): pass\ndef f(a, b): pass"
    result = _diff(tmp_path, "m.py", old, "def f(a, b): pass")
    assert result == {"breaking": [], "nonbreaking": [], "suppressed": []}


def test_cpp_prototype_is_not_an_overload(tmp_path: Path) -> None:
    old = "int f(int a);\nint f(int a) { return a; }"
    result = _diff(tmp_path, "a.cpp", old, "int f(int a) { return a; }")
    assert result == {"breaking": [], "nonbreaking": [], "suppressed": []}


def test_adversarial_overloads_key_in_input() -> None:
    """A snapshot cannot smuggle in the internal ``overloads`` key."""
    sig = {"fqname": "A.java:A.f", "positional": [], "kwonly": []}
    for junk in (7, "x", [None], [{}]):
        result = compare([{**sig, "overloads": junk}], [sig])
        assert result == {"breaking": [], "nonbreaking": [], "suppressed": []}


def test_overload_files_match_in_memory(tmp_path: Path) -> None:
    old = _sigs(tmp_path, "A.java", JAVA.format(INT + STR))
    new = _sigs(tmp_path, "A.java", JAVA.format(STR))
    paths = []
    for name, sigs in (("old.json", old), ("new.json", new)):
        path = tmp_path / name
        path.write_text(json.dumps(sigs), encoding="utf-8")
        paths.append(str(path))
    assert compare(*paths) == compare(old, new)


def test_regression_arity_checked_against_all_overloads(tmp_path: Path) -> None:
    """A call matching any overload is fine; one matching none is not."""
    from impactguard.impact_analysis import analyze

    source = JAVA.format("public void f(int a){} public void f(int a,int b,int c){}")
    sigs = tmp_path / "sigs.json"
    sigs.write_text(json.dumps(_sigs(tmp_path, "A.java", source)), encoding="utf-8")
    calls = tmp_path / "calls.json"

    def problems(argc: int) -> list[str]:
        call = {"fqname": "A.java:A.f", "name": "f", "args": argc, "file": "B.java"}
        calls.write_text(json.dumps([call]), encoding="utf-8")
        return [i["change"] for i in analyze(str(sigs), str(calls))]

    assert problems(1) == []
    assert problems(3) == []
    assert problems(4) == ["too many args"]


def test_new_changes_reach_risk_and_changelog() -> None:
    from impactguard.pipeline import _build_changelog_text
    from impactguard.risk_gate import parse_change_line
    from impactguard.risk_model import classify, get_severity

    removed = "OVERLOAD_REMOVED: A.java:A.f (int, String)"
    changed = "ASYNC_CHANGED: m.py:g (sync→async)"
    parsed = parse_change_line(removed)
    assert parsed is not None
    assert parsed["function"] == "A.java:A.f"
    assert get_severity(removed) == 1.0
    assert classify(1.0, 0, 1, 0, change_type="OVERLOAD_REMOVED")[0] == "HIGH"
    assert get_severity(changed) == 0.8

    text = _build_changelog_text(
        {
            "breaking": [removed, changed],
            "nonbreaking": ["OVERLOAD_ADDED: b.cpp:B.h (std::string)"],
        }
    )
    for name in (
        "OVERLOAD_REMOVED: A.java:A.f",
        "ASYNC_CHANGED: m.py:g",
        "`B.h (std::string)`",
    ):
        assert name in text


# ── async ────────────────────────────────────────────────────────────────────

TO_ASYNC = "(sync→async)"
TO_SYNC = "(async→sync)"


@pytest.mark.parametrize(
    ("name", "sync", "async_", "to_async", "to_sync"),
    [
        ("m.py", "def f(a): pass", "async def f(a): pass", True, True),
        (
            "m.js",
            "export function f(a) {}",
            "export async function f(a) {}",
            True,
            True,
        ),
        (
            "m.ts",
            "export function f(a: number) {}",
            "export async function f(a: number) {}",
            True,
            True,
        ),
        # The declared Promise already is the contract; `async` is not.
        (
            "m.ts",
            "export function f(): Promise<void> { return g(); }",
            "export async function f(): Promise<void> { return g(); }",
            False,
            False,
        ),
        # C#: `async` is not part of a method's signature.
        (
            "a.cs",
            "public class A { public void F(){} }",
            "public class A { public async void F(){} }",
            False,
            False,
        ),
        # Kotlin/Swift: a plain function is callable from async code.
        ("a.kt", "fun f(a: Int) {}", "suspend fun f(a: Int) {}", True, False),
        ("a.swift", "public func f() {}", "public func f() async {}", True, False),
    ],
)
def test_regression_async_change(
    tmp_path: Path, name: str, sync: str, async_: str, to_async: bool, to_sync: bool
) -> None:
    assert [s["is_async"] for s in _sigs(tmp_path, name, sync)] == [False]
    assert [s["is_async"] for s in _sigs(tmp_path, name, async_)] == [True]
    for old, new, breaks, suffix in (
        (sync, async_, to_async, TO_ASYNC),
        (async_, sync, to_sync, TO_SYNC),
    ):
        breaking = _diff(tmp_path, name, old, new)["breaking"]
        assert [b.startswith("ASYNC_CHANGED: ") for b in breaking] == [True] * breaks
        assert all(b.endswith(suffix) for b in breaking)


@pytest.mark.parametrize("junk", [None, "true", 1, []])
def test_adversarial_async_flag_unknown(junk: object) -> None:
    """Snapshots without a usable flag make no async claim."""
    sig = {"fqname": "m.py:f", "positional": [], "kwonly": []}
    result = compare([{**sig, "is_async": junk}], [{**sig, "is_async": True}])
    assert result["breaking"] == []
    assert compare([sig], [{**sig, "is_async": True}])["breaking"] == []


def test_async_change_can_be_ignored(tmp_path: Path) -> None:
    new = "# impactguard: ignore\nasync def f(a): pass"
    result = _diff(tmp_path, "m.py", "def f(a): pass", new)
    assert result == {"breaking": [], "nonbreaking": [], "suppressed": ["m.py:f"]}
