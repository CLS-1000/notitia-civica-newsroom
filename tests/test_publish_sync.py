"""The command-line runner reports the desk Deployer's steps and exit status."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from newsroom.penfield_desk import publish_sync
from newsroom.penfield_desk.deploy import STEP_NAMES, DeployRun, Step


def _run(*states: str, commit: str | None = None) -> DeployRun:
    steps = [Step(name, state) for name, state in zip(STEP_NAMES, states, strict=True)]
    for step in steps:
        step.lines.append(f"{step.name} line")
    return DeployRun("start", steps, finished_at="end", commit=commit)


class FakeRunner:
    def __init__(self, run: DeployRun | None, *, starts: bool = True) -> None:
        self.current = run
        self._starts = starts

    def start(self) -> bool:
        return self._starts


def test_all_steps_ok_exits_zero_and_reports_commit() -> None:
    out = io.StringIO()
    runner = FakeRunner(_run("ok", "ok", "ok", "ok", commit="abc1234"))

    assert publish_sync.main([], deployer=runner, out=out) == 0
    text = out.getvalue()
    assert "== 1. Export: ok" in text
    assert "== 4. Publish: ok" in text
    assert "   Build line" in text
    assert "Published commit abc1234" in text


def test_failed_step_exits_one() -> None:
    out = io.StringIO()
    runner = FakeRunner(_run("ok", "failed", "skipped", "skipped"))

    assert publish_sync.main([], deployer=runner, out=out) == 1
    assert "== 2. Build: failed" in out.getvalue()


def test_no_push_accepts_skipped_publish() -> None:
    runner = FakeRunner(_run("ok", "ok", "ok", "skipped"))

    assert publish_sync.main(["--no-push"], deployer=runner, out=io.StringIO()) == 0


def test_skipped_publish_fails_when_push_was_wanted() -> None:
    runner = FakeRunner(_run("ok", "ok", "ok", "skipped"))

    assert publish_sync.main([], deployer=runner, out=io.StringIO()) == 1


def test_no_push_still_fails_on_an_earlier_failure() -> None:
    runner = FakeRunner(_run("failed", "skipped", "skipped", "skipped"))

    assert publish_sync.main(["--no-push"], deployer=runner, out=io.StringIO()) == 1


def test_deploy_already_running_exits_two() -> None:
    out = io.StringIO()

    assert publish_sync.main([], deployer=FakeRunner(None, starts=False), out=out) == 2
    assert "already running" in out.getvalue()


def test_real_deployer_runs_inline_and_stops_at_preflight(tmp_path: Path) -> None:
    """The real Deployer runs in the foreground; a non-checkout target fails Export."""
    out = io.StringIO()
    target = tmp_path / "not-a-checkout"
    target.mkdir()

    code = publish_sync.main(
        ["--dsn", "dbname=unused", "--target", str(target), "--no-push"], out=out
    )

    assert code == 1
    text = out.getvalue()
    assert "== 1. Export: failed" in text
    assert "is not a git checkout" in text
    assert "== 4. Publish: skipped" in text


@pytest.mark.parametrize("push", [True, False])
def test_unfinished_run_is_not_ok(push: bool) -> None:
    run = _run("ok", "ok", "ok", "ok")
    run.finished_at = None

    assert not publish_sync.finished_ok(run, push=push)
