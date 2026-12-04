"""
Tests for ImpactGuard signature comparison.
"""

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from impactguard import compare
from impactguard.compare_signatures import load


def create_temp_json(data, suffix=".json"):
    """Helper to create a temporary JSON file."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=suffix, delete=False) as f:
        json.dump(data, f)
        return f.name


def test_load():
    """Test loading signatures from JSON."""
    data = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        },
        {
            "fqname": "test.py:bar",
            "name": "bar",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        },
    ]

    path = create_temp_json(data)
    try:
        result = load(path)
        assert "test.py:foo" in result
        assert "test.py:bar" in result
        assert len(result) == 2
    finally:
        os.unlink(path)


def test_compare_removed():
    """Test detecting removed functions."""
    old = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        },
        {
            "fqname": "test.py:bar",
            "name": "bar",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        },
    ]
    new = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]

    old_path = create_temp_json(old)
    new_path = create_temp_json(new)
    try:
        result = compare(old_path, new_path)
        assert len(result["breaking"]) == 1
        assert "REMOVED" in result["breaking"][0]
        assert "bar" in result["breaking"][0]
    finally:
        os.unlink(old_path)
        os.unlink(new_path)


def test_compare_added():
    """Test detecting added functions."""
    old = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]
    new = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        },
        {
            "fqname": "test.py:bar",
            "name": "bar",
            "positional": [],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        },
    ]

    old_path = create_temp_json(old)
    new_path = create_temp_json(new)
    try:
        result = compare(old_path, new_path)
        assert len(result["nonbreaking"]) == 1
        assert "ADDED" in result["nonbreaking"][0]
        assert "bar" in result["nonbreaking"][0]
    finally:
        os.unlink(old_path)
        os.unlink(new_path)


def test_compare_positional_removed():
    """Test detecting positional argument removal."""
    old = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [
                {"name": "x", "has_default": False},
                {"name": "y", "has_default": False},
            ],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]
    new = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [{"name": "x", "has_default": False}],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]

    old_path = create_temp_json(old)
    new_path = create_temp_json(new)
    try:
        result = compare(old_path, new_path)
        assert len(result["breaking"]) == 1
        assert "POSITIONAL_REMOVED" in result["breaking"][0]
    finally:
        os.unlink(old_path)
        os.unlink(new_path)


def test_compare_required_added():
    """Test detecting required argument added."""
    old = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [{"name": "x", "has_default": False}],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]
    new = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [
                {"name": "x", "has_default": False},
                {"name": "y", "has_default": False},
            ],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]

    old_path = create_temp_json(old)
    new_path = create_temp_json(new)
    try:
        result = compare(old_path, new_path)
        assert len(result["breaking"]) == 1
        assert "REQUIRED_POSITIONAL_ADDED" in result["breaking"][0]
    finally:
        os.unlink(old_path)
        os.unlink(new_path)


def test_compare_optional_added():
    """Test detecting optional argument added."""
    old = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [{"name": "x", "has_default": False}],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]
    new = [
        {
            "fqname": "test.py:foo",
            "name": "foo",
            "positional": [
                {"name": "x", "has_default": False},
                {"name": "y", "has_default": True},
            ],
            "kwonly": [],
            "vararg": False,
            "kwarg": False,
        }
    ]

    old_path = create_temp_json(old)
    new_path = create_temp_json(new)
    try:
        result = compare(old_path, new_path)
        assert len(result["nonbreaking"]) == 1
        assert "OPTIONAL_POSITIONAL_ADDED" in result["nonbreaking"][0]
    finally:
        os.unlink(old_path)
        os.unlink(new_path)


def _sig(fqname, positional=()):
    return {
        "fqname": fqname,
        "name": fqname.split(":")[-1].split(".")[-1],
        "positional": [
            {"name": n, "type": None, "has_default": False} for n in positional
        ],
        "kwonly": [],
        "vararg": False,
        "kwarg": False,
    }


def test_move_between_modules_not_breaking():
    old = [_sig("src/pkg/acl.py:foo", ["a"]), _sig("src/pkg/acl.py:C.m", ["self"])]
    new = [_sig("src/pkg/air.py:foo", ["a"]), _sig("src/pkg/air.py:C.m", ["self"])]
    result = compare(old, new)
    assert result["breaking"] == []
    assert "MOVED: src/pkg/acl.py:foo -> src/pkg/air.py:foo" in result["nonbreaking"]


def test_move_to_other_directory_still_breaking():
    result = compare([_sig("src/a/x.py:foo")], [_sig("src/b/y.py:foo")])
    assert result["breaking"] == ["REMOVED: src/a/x.py:foo"]


def test_move_with_signature_change_still_breaking():
    result = compare(
        [_sig("src/pkg/a.py:foo", ["x", "y"])], [_sig("src/pkg/b.py:foo", ["x"])]
    )
    assert any("POSITIONAL_REMOVED" in b for b in result["breaking"])


def test_move_ambiguous_target_stays_breaking():
    old = [_sig("src/pkg/a.py:foo")]
    new = [_sig("src/pkg/b.py:foo"), _sig("src/pkg/c.py:foo")]
    assert compare(old, new)["breaking"] == ["REMOVED: src/pkg/a.py:foo"]


def test_regression_move_split_across_targets_stays_breaking():
    old = [_sig("src/pkg/a.py:foo"), _sig("src/pkg/b.py:foo")]
    new = [_sig("src/pkg/c.py:foo")]
    assert len(compare(old, new)["breaking"]) == 2
