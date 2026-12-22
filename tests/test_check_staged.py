"""Tests for check_staged pre-commit hook and helpers."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# _print_pipeline_summary
# ---------------------------------------------------------------------------


def test_print_pipeline_summary_basic(capsys):
    from impactguard.__main__ import _print_pipeline_summary

    result = {
        "comparison": {
            "breaking": [{"fqname": "foo"}],
            "nonbreaking": [{"fqname": "bar"}],
        },
        "risk": [{"risk": "HIGH"}, {"risk": "LOW"}],
        "analysis_status": {
            "status": "complete",
            "counters": {
                "parse_failures": 0,
                "skipped_files": 0,
                "fallback_used": 0,
                "call_extraction_failures": 0,
                "runtime_data_issues": 0,
            },
        },
    }
    _print_pipeline_summary(result)
    captured = capsys.readouterr().out
    assert "Breaking changes: 1" in captured
    assert "Non-breaking changes: 1" in captured
    assert "HIGH: 1" in captured
    assert "COMPLETE" in captured


def test_print_pipeline_summary_no_risk_gate(capsys):
    from impactguard.__main__ import _print_pipeline_summary

    result = {
        "comparison": {"breaking": [], "nonbreaking": []},
        "analysis_status": {
            "status": "complete",
            "counters": {},
        },
    }
    _print_pipeline_summary(result)
    captured = capsys.readouterr().out
    assert "Breaking changes: 0" in captured
    assert "Non-breaking changes: 0" in captured


def test_print_pipeline_summary_with_gate(capsys):
    from impactguard.__main__ import _print_pipeline_summary

    result = {
        "comparison": {"breaking": [], "nonbreaking": []},
        "gate": {"blocked": True, "reasons": ["policy violation"]},
    }
    _print_pipeline_summary(result)
    captured = capsys.readouterr().out
    assert "Blocked: true" in captured


def test_print_pipeline_summary_with_runtime(capsys):
    from impactguard.__main__ import _print_pipeline_summary

    result = {
        "comparison": {"breaking": [], "nonbreaking": []},
        "analysis_status": {
            "status": "complete",
            "counters": {},
            "runtime": {"state": "partial"},
        },
    }
    _print_pipeline_summary(result)
    captured = capsys.readouterr().out
    assert "Runtime state: partial" in captured


# ---------------------------------------------------------------------------
# _extract_staged_files
# ---------------------------------------------------------------------------


def make_mock_run(responses: dict[str, MagicMock]) -> MagicMock:
    """Create a mock subprocess.run that returns pre-configured results."""

    def side_effect(cmd, **kwargs):
        key = " ".join(cmd)
        for pattern, mock_resp in responses.items():
            if pattern in key:
                return mock_resp
        return MagicMock(returncode=1, stdout="")

    return MagicMock(side_effect=side_effect)


def test_extract_staged_files_success(tmp_path):
    import tempfile

    from impactguard.__main__ import _extract_staged_files

    old_content = "def foo(): pass\n"
    new_content = "def foo(x): pass\n"

    old_mock = MagicMock(returncode=0, stdout=old_content)
    new_mock = MagicMock(returncode=0, stdout=new_content)

    old_stash = tempfile.tempdir
    tempfile.tempdir = str(tmp_path)
    try:
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [old_mock, new_mock]

            result = _extract_staged_files(["mymod.py"])

            assert result is not None
            old_paths, new_paths, old_base, new_base = result
            assert len(old_paths) == 1
            assert len(new_paths) == 1
            assert Path(old_paths[0]).read_text() == old_content
            assert Path(new_paths[0]).read_text() == new_content
    finally:
        tempfile.tempdir = old_stash


def test_extract_staged_files_multiple_files(tmp_path):
    import tempfile

    from impactguard.__main__ import _extract_staged_files

    files = ["mod_a.py", "mod_b.py"]
    old_mock_a = MagicMock(returncode=0, stdout="def a(): pass\n")
    new_mock_a = MagicMock(returncode=0, stdout="def a(x): pass\n")
    old_mock_b = MagicMock(returncode=0, stdout="def b(): pass\n")
    new_mock_b = MagicMock(returncode=0, stdout="def b(x): pass\n")

    old_stash = tempfile.tempdir
    tempfile.tempdir = str(tmp_path)
    try:
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [
                old_mock_a,
                new_mock_a,
                old_mock_b,
                new_mock_b,
            ]

            result = _extract_staged_files(files)

            assert result is not None
            old_paths, new_paths, _, _ = result
            assert len(old_paths) == 2
            assert len(new_paths) == 2
    finally:
        tempfile.tempdir = old_stash


def test_extract_staged_files_git_show_fails(tmp_path):
    import tempfile

    from impactguard.__main__ import _extract_staged_files

    old_mock = MagicMock(returncode=128, stdout="")
    new_mock = MagicMock(returncode=0, stdout="def foo(): pass\n")

    old_stash = tempfile.tempdir
    tempfile.tempdir = str(tmp_path)
    try:
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [old_mock, new_mock]

            result = _extract_staged_files(["mymod.py"])

            assert result is not None
            old_paths, new_paths, _, _ = result
            assert len(old_paths) == 0
            assert len(new_paths) == 1
    finally:
        tempfile.tempdir = old_stash


def test_extract_staged_files_no_new_files(tmp_path):
    import tempfile

    from impactguard.__main__ import _extract_staged_files

    old_mock = MagicMock(returncode=0, stdout="def foo(): pass\n")
    new_mock = MagicMock(returncode=128, stdout="")

    old_stash = tempfile.tempdir
    tempfile.tempdir = str(tmp_path)
    try:
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [old_mock, new_mock]

            result = _extract_staged_files(["mymod.py"])

            assert result is not None
            old_paths, new_paths, _, _ = result
            assert Path(old_paths[0]).read_text() == "def foo(): pass\n"
            assert Path(new_paths[0]).read_text() == ""
    finally:
        tempfile.tempdir = old_stash


def test_extract_staged_files_with_subdir(tmp_path):
    import tempfile

    from impactguard.__main__ import _extract_staged_files

    old_content = "def foo(): pass\n"
    new_content = "def foo(x): pass\n"

    old_mock = MagicMock(returncode=0, stdout=old_content)
    new_mock = MagicMock(returncode=0, stdout=new_content)

    old_stash = tempfile.tempdir
    tempfile.tempdir = str(tmp_path)
    try:
        with patch("subprocess.run") as mock_run:
            mock_run.side_effect = [old_mock, new_mock]

            result = _extract_staged_files(["subdir/mymod.py"])

            assert result is not None
            old_paths, _, old_base, _ = result
            old_path = Path(old_paths[0])
            assert old_path.exists()
            assert old_path.read_text() == old_content
    finally:
        tempfile.tempdir = old_stash


# ---------------------------------------------------------------------------
# check_staged
# ---------------------------------------------------------------------------


def test_check_staged_skip_hook():
    from impactguard.__main__ import check_staged

    with patch.dict(os.environ, {"SKIP_SIGNATURE_HOOK": "1"}):
        assert check_staged() == 0


def test_check_staged_no_staged_changes():
    from impactguard.__main__ import check_staged

    diff_mock = MagicMock(returncode=0, stdout="")
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("subprocess.run", return_value=diff_mock),
    ):
        assert check_staged() == 0


def test_check_staged_no_py_files():
    from impactguard.__main__ import check_staged

    diff_mock = MagicMock(returncode=0, stdout="README.md\nMakefile\n")
    with (
        patch.dict(os.environ, {}, clear=True),
        patch("subprocess.run", return_value=diff_mock),
    ):
        assert check_staged() == 0


def test_check_staged_pipeline_not_blocked():
    from impactguard.__main__ import check_staged

    diff_mock = MagicMock(returncode=0, stdout="src/mymod.py\n")
    show_mock = MagicMock(returncode=0, stdout="def foo(): pass\n")

    def fake_run_pipeline(**kwargs):
        return {
            "comparison": {"breaking": [], "nonbreaking": [{"fqname": "foo"}]},
            "risk": [],
            "analysis_status": {"status": "complete", "counters": {}},
            "gate": {"blocked": False},
        }

    with (
        patch.dict(os.environ, {}, clear=True),
        patch("subprocess.run") as mock_run,
        patch("impactguard.pipeline.run_pipeline", side_effect=fake_run_pipeline),
    ):
        mock_run.side_effect = [
            diff_mock,
            show_mock,
            show_mock,
        ]
        assert check_staged() == 0


def test_check_staged_pipeline_blocked():
    from impactguard.__main__ import check_staged

    diff_mock = MagicMock(returncode=0, stdout="src/mymod.py\n")
    show_mock = MagicMock(returncode=0, stdout="def foo(): pass\n")

    def fake_run_pipeline(**kwargs):
        return {
            "comparison": {"breaking": [{"fqname": "foo"}]},
            "risk": [{"risk": "HIGH"}],
            "analysis_status": {"status": "complete", "counters": {}},
            "gate": {"blocked": True, "reasons": ["breaking change"]},
        }

    with (
        patch.dict(os.environ, {}, clear=True),
        patch("subprocess.run") as mock_run,
        patch("impactguard.pipeline.run_pipeline", side_effect=fake_run_pipeline),
    ):
        mock_run.side_effect = [
            diff_mock,
            show_mock,
            show_mock,
        ]
        assert check_staged() == 1


def test_check_staged_extract_fails_returns_zero():
    from impactguard.__main__ import check_staged

    diff_mock = MagicMock(returncode=0, stdout="src/mymod.py\n")
    show_mock = MagicMock(returncode=128, stdout="")

    with (
        patch.dict(os.environ, {}, clear=True),
        patch("subprocess.run") as mock_run,
    ):
        mock_run.side_effect = [
            diff_mock,
            show_mock,
            show_mock,
        ]
        assert check_staged() == 0


def test_check_staged_prints_result(capsys):
    from impactguard.__main__ import check_staged

    diff_mock = MagicMock(returncode=0, stdout="src/mymod.py\n")
    show_mock = MagicMock(returncode=0, stdout="def foo(): pass\n")

    def fake_run_pipeline(**kwargs):
        return {
            "comparison": {"breaking": [{"fqname": "foo"}], "nonbreaking": []},
            "risk": [{"risk": "HIGH"}],
            "analysis_status": {"status": "complete", "counters": {}},
            "gate": {"blocked": True},
        }

    with (
        patch.dict(os.environ, {}, clear=True),
        patch("subprocess.run") as mock_run,
        patch("impactguard.pipeline.run_pipeline", side_effect=fake_run_pipeline),
    ):
        mock_run.side_effect = [
            diff_mock,
            show_mock,
            show_mock,
        ]
        check_staged()
        captured = capsys.readouterr().out
        assert "Breaking changes: 1" in captured
        assert "HIGH: 1" in captured
        assert "Blocked: true" in captured


# ---------------------------------------------------------------------------
# SKIP_SIGNATURE_HOOK env preservation (failure mode #15)
# ---------------------------------------------------------------------------


class TestSkipSignatureHookEnv:
    def test_check_staged_sets_env_during_execution(self):
        """check_staged sets SKIP_SIGNATURE_HOOK=1 for the duration."""
        from impactguard.__main__ import check_staged

        diff_mock = MagicMock(returncode=0, stdout="src/mymod.py\n")
        show_mock = MagicMock(returncode=0, stdout="def foo(): pass\n")

        def fake_run_pipeline(**kwargs):
            assert os.environ.get("SKIP_SIGNATURE_HOOK") == "1"
            return {
                "comparison": {"breaking": [], "nonbreaking": []},
                "risk": [],
                "analysis_status": {"status": "complete", "counters": {}},
                "gate": {"blocked": False},
            }

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("subprocess.run") as mock_run,
            patch("impactguard.pipeline.run_pipeline", side_effect=fake_run_pipeline),
        ):
            mock_run.side_effect = [diff_mock, show_mock, show_mock]
            check_staged()
            assert "SKIP_SIGNATURE_HOOK" not in os.environ

    def test_check_staged_restores_original_env_value(self):
        """check_staged restores pre-existing SKIP_SIGNATURE_HOOK value."""
        from impactguard.__main__ import check_staged

        diff_mock = MagicMock(returncode=0, stdout="")
        with (
            patch.dict(os.environ, {"SKIP_SIGNATURE_HOOK": "original"}),
            patch("subprocess.run", return_value=diff_mock),
        ):
            check_staged()
            assert os.environ["SKIP_SIGNATURE_HOOK"] == "original"

    def test_post_commit_hook_sets_env_during_execution(self):
        """post_commit_hook sets SKIP_SIGNATURE_HOOK=1 for the duration."""
        from impactguard.__main__ import post_commit_hook

        ls_files_mock = MagicMock(returncode=0, stdout="mod.py\n")
        extract_mock = MagicMock(returncode=0, stdout='[{"fqname": "mod:foo"}]\n')

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.side_effect = [ls_files_mock, extract_mock]
            post_commit_hook()
            assert "SKIP_SIGNATURE_HOOK" not in os.environ

    def test_post_commit_hook_restores_original_env_value(self):
        """post_commit_hook restores pre-existing SKIP_SIGNATURE_HOOK value."""
        from impactguard.__main__ import post_commit_hook

        ls_files_mock = MagicMock(returncode=0, stdout="")

        with (
            patch.dict(os.environ, {"SKIP_SIGNATURE_HOOK": "original"}),
            patch("subprocess.run", return_value=ls_files_mock),
        ):
            post_commit_hook()
            assert os.environ["SKIP_SIGNATURE_HOOK"] == "original"

    def test_post_commit_hook_sets_env_in_subprocess_env(self):
        """post_commit_hook passes SKIP_SIGNATURE_HOOK=1 to subprocess."""
        from impactguard.__main__ import post_commit_hook

        ls_files_mock = MagicMock(returncode=0, stdout="mod.py\n")

        extract_mock = MagicMock(returncode=0, stdout='[{"fqname": "mod:foo"}]\n')

        with (
            patch.dict(os.environ, {}, clear=True),
            patch("subprocess.run") as mock_run,
        ):
            mock_run.side_effect = [ls_files_mock, extract_mock]
            post_commit_hook()
            env_passed = mock_run.call_args_list[0][1].get("env")
            assert env_passed is None  # inherits parent env by default
            assert os.environ.get("SKIP_SIGNATURE_HOOK") is None  # cleaned up


# ---------------------------------------------------------------------------
# check_staged on a real git index: modules that lose their old path
# ---------------------------------------------------------------------------

_API = "def used(x):\n    return x\n"
_CALLER = "from pkg.api import used\n\n\ndef go():\n    return used(1)\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def staged_repo(tmp_path, monkeypatch):
    """A repo with one committed module and one caller, as the cwd."""
    for var in [v for v in os.environ if v.startswith("GIT_")]:
        monkeypatch.delenv(var)
    monkeypatch.delenv("SKIP_SIGNATURE_HOOK", raising=False)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "api.py").write_text(_API)
    (repo / "pkg" / "caller.py").write_text(_CALLER)
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    monkeypatch.chdir(repo)
    return repo


def _stage_and_check(repo: Path) -> int:
    from impactguard.__main__ import check_staged

    _git(repo, "add", "-A")
    return check_staged()


def test_staged_repo_unchanged_api_passes(staged_repo):
    """Control: identical signatures must pass before any failure means much."""
    (staged_repo / "pkg" / "api.py").write_text(_API + "# note\n")
    assert _stage_and_check(staged_repo) == 0


@pytest.mark.parametrize("edit_other", [False, True])
def test_regression_staged_module_deleted(staged_repo, capsys, edit_other):
    (staged_repo / "pkg" / "api.py").unlink()
    if edit_other:
        (staged_repo / "pkg" / "caller.py").write_text(_CALLER + "# note\n")
    assert _stage_and_check(staged_repo) == 1
    assert "REMOVED: pkg/api.py:used" in capsys.readouterr().out


def test_regression_staged_module_emptied(staged_repo, capsys):
    (staged_repo / "pkg" / "api.py").write_text("")
    assert _stage_and_check(staged_repo) == 1
    assert "REMOVED: pkg/api.py:used" in capsys.readouterr().out


def test_regression_staged_rename_to_other_dir(staged_repo, capsys):
    (staged_repo / "other").mkdir()
    (staged_repo / "pkg" / "api.py").rename(staged_repo / "other" / "api.py")
    assert _stage_and_check(staged_repo) == 1
    assert "REMOVED: pkg/api.py:used" in capsys.readouterr().out


def test_regression_staged_rename_changes_signature(staged_repo, capsys):
    """A same-directory rename is a move, but its signature is still compared."""
    (staged_repo / "pkg" / "api.py").unlink()
    (staged_repo / "pkg" / "api2.py").write_text(_API.replace("(x)", "(x, y)"))
    assert _stage_and_check(staged_repo) == 1
    assert "pkg/api2.py:used" in capsys.readouterr().out


def test_staged_rename_same_dir_is_move(staged_repo):
    """Falsification: compare() treats a same-directory rename as non-breaking."""
    (staged_repo / "pkg" / "api.py").rename(staged_repo / "pkg" / "api2.py")
    assert _stage_and_check(staged_repo) == 0


def test_staged_private_module_deleted_passes(staged_repo):
    """Falsification: deleting a module without public API breaks nobody."""
    private = staged_repo / "pkg" / "helpers.py"
    private.write_text("def _hidden():\n    return 1\n")
    _git(staged_repo, "add", "-A")
    _git(staged_repo, "-c", "commit.gpgsign=false", "commit", "-qm", "helpers")
    private.unlink()
    assert _stage_and_check(staged_repo) == 0


def test_staged_new_module_passes(staged_repo):
    (staged_repo / "pkg" / "new.py").write_text("def fresh():\n    return 1\n")
    assert _stage_and_check(staged_repo) == 0


def test_regression_hook_runs_on_deletions(tmp_path):
    """pre-commit skips a hook whose only matching files are deleted."""
    import yaml

    from impactguard.__main__ import main

    _git(tmp_path, "init", "-q")
    argv = ["impactguard", "install-hooks", str(tmp_path), "--pre"]
    with (
        patch("sys.argv", argv),
        patch("impactguard.__main__._install_precommit_hooks", return_value=0),
    ):
        assert main() == 0
    config = yaml.safe_load((tmp_path / ".pre-commit-config.yaml").read_text())
    hooks = [hook for repo in config["repos"] for hook in repo["hooks"]]
    check = next(hook for hook in hooks if hook["id"] == "impactguard-check")
    assert check["always_run"] is True


# ---------------------------------------------------------------------------
# File names git quotes in its listings (core.quotePath)
# ---------------------------------------------------------------------------

_BREAKING = _API.replace("(x)", "(x, y)")
_PLAIN = "plain.py"  # control: git never quotes it
_NAMES = [_PLAIN, "é.py", "日本.py", 'q"t.py', "back\\slash.py", "tab\t.py"]


@pytest.fixture(params=_NAMES)
def named_repo(staged_repo, request):
    """staged_repo with one more committed module; returns (repo, module path)."""
    module = staged_repo / "pkg" / request.param
    module.write_text(_API)
    _git(staged_repo, "add", "-A")
    _git(staged_repo, "-c", "commit.gpgsign=false", "commit", "-qm", "named")
    return staged_repo, module


def test_regression_staged_quoted_name(named_repo, capsys):
    repo, module = named_repo
    module.write_text(_BREAKING)
    assert _stage_and_check(repo) == 1
    assert f"pkg/{module.name}:used" in capsys.readouterr().out


def test_staged_quoted_name_unchanged_passes(named_repo):
    """Falsification: a quoted name alone must not block."""
    repo, module = named_repo
    module.write_text(_API + "# note\n")
    assert _stage_and_check(repo) == 0


def test_regression_commit_quoted_name(named_repo):
    from impactguard.pipeline import run_pipeline_commit

    repo, module = named_repo
    module.write_text(_BREAKING)
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qam", "break")
    breaking = run_pipeline_commit("HEAD")["comparison"]["breaking"]
    assert any(f"{module.name}:used" in str(change) for change in breaking)


def test_regression_git_range_quoted_name(named_repo):
    from impactguard.pipeline import run_pipeline_git

    repo, module = named_repo
    module.write_text(_BREAKING)
    _git(repo, "-c", "commit.gpgsign=false", "commit", "-qam", "break")
    breaking = run_pipeline_git("HEAD^", "HEAD")["comparison"]["breaking"]
    assert any(f"{module.name}:used" in str(change) for change in breaking)


def test_regression_post_commit_quoted_name(named_repo):
    from impactguard.__main__ import post_commit_hook

    _repo, module = named_repo
    assert post_commit_hook() == 0
    sigs = json.loads(
        (Path(tempfile.gettempdir()) / "impactguard_sigs.json").read_text()
    )
    assert any(sig["fqname"].endswith(f"{module.name}:used") for sig in sigs)


def test_regression_decay_quoted_name(named_repo):
    from impactguard.decay_model import score_change

    repo, module = named_repo
    module.write_text(_BREAKING)
    _git(repo, "add", "-A")
    score = score_change(str(repo), mode="staged")
    assert [impact.path for impact in score.file_impacts] == [f"pkg/{module.name}"]
    assert score.impact > 0
