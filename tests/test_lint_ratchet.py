"""tools/lint_ratchet.sh: only findings missing from .github/<tool>-baseline.txt
fail, and a linter crash fails instead of reading as "no findings".

Each test runs the script in a temp project whose `uv` is a stub: the linter
call prints a scripted report and exits with a scripted status; the script's
own `uv run python` step runs the real interpreter."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "lint_ratchet.sh"
FOUND, CRASHED = 1, 2  # linter exit codes: findings, crash
TRACEBACK = "Traceback (most recent call last):\n"
LIZARD_OLD = "src/impactguard/cache.py:10: warning: get has 20 NLOC, 16 CCN"
LIZARD_NEW = "src/impactguard/cache.py:99: warning: put has 30 NLOC, 17 CCN"
MYPY_OLD = (
    'src/impactguard/cache.py:7: error: "object" has no attribute "x"  [attr-defined]'
)
PROSPECTOR_MSG = {
    "location": {"path": "src/impactguard/cache.py"},
    "source": "pylint",
    "code": "unused-variable",
    "message": "Unused variable 'x' at 12",
}
PROSPECTOR_BASELINE = (
    "src/impactguard/cache.py: pylint unused-variable: Unused variable 'x' at N\n"
)

# `uv run --locked --extra lint <cmd> ...`: $5 is the command
STUB = """#!/bin/sh
if [ "$5" = python ]; then shift 5; exec "{python}" "$@"; fi
cat "{report}"
exit {status}
"""


def _ratchet(tmp_path, tool, report, status, baseline):
    # A project dir with the baseline and a `uv` stub on PATH; returns the run.
    (tmp_path / ".github").mkdir(exist_ok=True)
    (tmp_path / ".github" / f"{tool}-baseline.txt").write_text(
        baseline, encoding="utf-8"
    )
    (tmp_path / "report.txt").write_text(report, encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "uv"
    stub.write_text(
        STUB.format(
            python=sys.executable, report=tmp_path / "report.txt", status=status
        ),
        encoding="utf-8",
    )
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"}
    return subprocess.run(
        ["bash", str(SCRIPT), tool],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_control_baseline_findings_pass(tmp_path):
    # Control: the baseline's own findings pass, so a failure below is the ratchet's.
    run = _ratchet(
        tmp_path, "lizard", LIZARD_OLD + "\n", FOUND, "src/impactguard/cache.py get\n"
    )
    assert run.returncode == 0, run.stdout + run.stderr


def test_lizard_new_finding_fails(tmp_path):
    report = f"{LIZARD_OLD}\n{LIZARD_NEW}\n"
    run = _ratchet(tmp_path, "lizard", report, FOUND, "src/impactguard/cache.py get\n")
    assert run.returncode == 1
    assert "src/impactguard/cache.py put" in run.stdout


def test_mypy_line_numbers_ignored(tmp_path):
    # Moving code shifts line numbers; identity is file + message.
    baseline = (
        'src/impactguard/cache.py: "object" has no attribute "x"  [attr-defined]\n'
    )
    run = _ratchet(
        tmp_path, "mypy", MYPY_OLD.replace(":7:", ":700:") + "\n", FOUND, baseline
    )
    assert run.returncode == 0, run.stdout + run.stderr


def test_prospector_baseline_finding_passes(tmp_path):
    report = json.dumps({"messages": [PROSPECTOR_MSG]})
    run = _ratchet(tmp_path, "prospector", report, FOUND, PROSPECTOR_BASELINE)
    assert run.returncode == 0, run.stdout + run.stderr


def test_fixed_finding_reported(tmp_path):
    run = _ratchet(tmp_path, "lizard", "", 0, "src/impactguard/cache.py get\n")
    assert run.returncode == 0
    assert "delete from" in run.stdout


@pytest.mark.parametrize("status", [FOUND, CRASHED])
@pytest.mark.parametrize("tool", ["lizard", "mypy", "prospector"])
def test_regression_linter_crash_fails(tmp_path, tool, status):
    # An uncaught Python exception exits 1, the "findings" status: a crash with
    # no finding in its report passed the ratchet as "nothing new".
    run = _ratchet(tmp_path, tool, TRACEBACK, status, "")
    assert run.returncode != 0
    assert "crashed" in run.stderr


def test_adversarial_unknown_tool_rejected(tmp_path):
    run = _ratchet(tmp_path, "pylint", "", 0, "")
    assert run.returncode == CRASHED
    assert "unknown tool" in run.stderr
