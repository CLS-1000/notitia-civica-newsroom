"""Offline tests for scripts/run_publish_sync.py."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from newsroom.penfield_desk.deploy import DeployConfig, DeployRun, Step
from scripts.run_publish_sync import ensure_live_branch, run_publish_sync

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_publish_sync.py"


def test_script_starts_when_run_directly_from_another_directory(
    tmp_path: Path,
) -> None:
    """`python scripts/run_publish_sync.py` must find the newsroom package itself.

    -I drops PYTHONPATH and the current directory, as a plain shell run would;
    --help exits before anything touches the database or the site.
    """
    result = subprocess.run(
        [sys.executable, "-I", str(SCRIPT), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "usage: run_publish_sync.py" in result.stdout


def _proc(
    rc: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["git"], returncode=rc, stdout=stdout, stderr=stderr
    )


def test_ensure_live_branch_fixes_wrong_branch_when_clean(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    calls: list[list[str]] = []

    def fake_git(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[:3] == ["git", "branch", "--show-current"]:
            return _proc(0, "claude/remove-owc\n")
        if argv[:3] == ["git", "status", "--porcelain"]:
            return _proc(0, "")
        return _proc(0, "")

    with pytest.raises(RuntimeError, match="claude/remove-owc"):
        ensure_live_branch(tmp_path, fix_branch=False, runner=fake_git)

    notes = ensure_live_branch(tmp_path, fix_branch=True, runner=fake_git)
    assert any("Switched" in n for n in notes)
    assert ["git", "switch", "main"] in calls
    assert ["git", "pull", "--ff-only", "origin", "main"] in calls


def test_ensure_live_branch_refuses_dirty_tree(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()

    def fake_git(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "branch", "--show-current"]:
            return _proc(0, "main\n")
        if argv[:3] == ["git", "status", "--porcelain"]:
            return _proc(0, " M index.html\n")
        return _proc(0, "")

    with pytest.raises(RuntimeError, match="uncommitted changes"):
        ensure_live_branch(tmp_path, fix_branch=True, runner=fake_git)


def test_run_publish_sync_invokes_deployer(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()

    def fake_git(argv: list[str], _cwd: Path) -> subprocess.CompletedProcess[str]:
        if argv[:3] == ["git", "branch", "--show-current"]:
            return _proc(0, "main\n")
        return _proc(0, "")

    class FakeDeployer:
        def __init__(self, config: DeployConfig) -> None:
            self.config = config
            self.current: DeployRun | None = None

        def start(self) -> bool:
            self.current = DeployRun(
                started_at="2026-11-27T00:00:00Z",
                finished_at="2026-11-27T00:00:05Z",
                steps=[
                    Step("Export", "ok"),
                    Step("Build", "ok"),
                    Step("Copy", "ok"),
                    Step("Publish", "ok"),
                ],
            )
            return True

    rc = run_publish_sync(
        dsn="dbname=radiant_ledger",
        target=tmp_path,
        push=False,
        runner=fake_git,
        deployer_factory=FakeDeployer,
    )
    assert rc == 0
