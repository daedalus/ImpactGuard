"""tools/scan_use_before_def.py: module code run at import time that loads a
name bound only later in the file (impactguard 0.1.19: an except handler used
`_log` 120 lines before `_log = logging.getLogger(...)`)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCAN = ROOT / "tools" / "scan_use_before_def.py"
LATE_LOG = (
    "try:\n    import nope\nexcept ImportError:\n    _log.warning('x')\n_log = 1\n"
)


def scan(tmp_path, source):
    # One package dir holding mod.py; returns the finished run.
    pkg = tmp_path / "pkg"
    pkg.mkdir(exist_ok=True)
    (pkg / "mod.py").write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(SCAN), str(pkg)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_control_ordered_module_passes(tmp_path):
    # Control: the same module with `_log` bound first is clean.
    run = scan(tmp_path, "_log = 1\n" + LATE_LOG.replace("_log = 1\n", ""))
    assert run.returncode == 0, run.stdout
    assert "0 finding(s)" in run.stdout


def test_late_binding_in_handler_flagged(tmp_path):
    run = scan(tmp_path, LATE_LOG)
    assert run.returncode == 1
    assert "mod.py:4 import-time load before definition: '_log'" in run.stdout


def test_falsification_function_body_not_import_time(tmp_path):
    # A def body runs after module init: a later binding is fine there.
    run = scan(tmp_path, "def f():\n    return later\nlater = 1\n")
    assert run.returncode == 0, run.stdout
    assert "0 finding(s)" in run.stdout


def test_regression_except_as_name_credited(tmp_path):
    # `except E as exc:` binds exc for the handler; the impactguard original
    # flagged its use (quadfix: tools/tree_pipeline/extract_features.py).
    src = "errors = []\ntry:\n    pass\nexcept Exception as exc:\n    errors.append(exc)\n"
    run = scan(tmp_path, src)
    assert run.returncode == 0, run.stdout
    assert "0 finding(s)" in run.stdout


def test_adversarial_except_name_unbound_after_handler(tmp_path):
    # Python deletes the `as` name when the handler ends; a later load fails.
    src = "try:\n    pass\nexcept Exception as exc:\n    pass\nprint(exc)\n"
    run = scan(tmp_path, src)
    assert run.returncode == 1
    assert "mod.py:5" in run.stdout


def test_adversarial_except_star_handler_scanned(tmp_path):
    src = "try:\n    pass\nexcept* ValueError:\n    late()\nlate = print\n"
    run = scan(tmp_path, src)
    assert run.returncode == 1
    assert "mod.py:4" in run.stdout
