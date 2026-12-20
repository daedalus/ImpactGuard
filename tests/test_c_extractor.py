"""Targeted C/C++ extractor tests for uncovered edge cases."""

from pathlib import Path


def _write(p: Path, name: str, content: str) -> Path:
    f = p / name
    f.write_text(content)
    return f


# ── CExtractor.extract_signatures (tree-sitter edge cases) ────────────────


def test_c_extract_signatures_call_extraction(tmp_path):
    """Test C extractor's extract_calls with tree-sitter."""
    from impactguard.languages.c import CExtractor

    ext = CExtractor()
    src = _write(tmp_path, "test.c", "void foo() { bar(1, 2); }")
    calls = ext.extract_calls(src)
    assert len(calls) >= 1
    assert any(c["name"] == "bar" for c in calls)


def test_c_extract_signatures_prototype_only(tmp_path):
    """Test C extractor with function prototypes."""
    from impactguard.languages.c import CExtractor

    ext = CExtractor()
    src = _write(tmp_path, "proto.c", "int add(int a, int b);")
    sigs = ext.extract_signatures([str(src)])
    assert len(sigs) == 1
