"""Run the Penfield Desk Publish & Deploy pipeline from the command line.

This is the desk's own Deployer (newsroom/penfield_desk/deploy.py), run in the
foreground instead of on the desk's background thread. The steps, checks and
gates are the same: sign-off preflight, export, build, copy, then commit and
push to the live site checkout on its Pages branch. Nothing is reimplemented.

Usage:
    uv run python -m newsroom.penfield_desk.publish_sync
    uv run python -m newsroom.penfield_desk.publish_sync --no-push

--no-push still exports, builds and copies the build into the site checkout,
leaving those files uncommitted there; it only skips the commit and push.

Exit status: 0 when every step finished (with --no-push, Publish is expected to
be skipped), 1 when a step failed, 2 when a deploy is already running.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, TextIO

from newsroom.harlan_eternity.signoff import DEFAULT_DSN
from newsroom.penfield_desk.deploy import (
    DEFAULT_TARGET,
    DeployConfig,
    Deployer,
    DeployRun,
)


class _Runner(Protocol):
    current: DeployRun | None

    def start(self) -> bool: ...


def _run_inline(work: Callable[[], None]) -> None:
    work()


def finished_ok(run: DeployRun, *, push: bool) -> bool:
    """True when every step is ok; without push, Publish must be the one skip."""
    if run.running:
        return False
    if push:
        return run.succeeded
    *before, publish = run.steps
    return all(step.state == "ok" for step in before) and publish.state == "skipped"


def report(run: DeployRun, out: TextIO) -> None:
    for number, step in enumerate(run.steps, start=1):
        print(f"== {number}. {step.name}: {step.state}", file=out)
        for line in step.lines:
            print(f"   {line}", file=out)
    if run.commit:
        print(f"Published commit {run.commit}", file=out)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Penfield Desk Publish & Deploy pipeline in the foreground."
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("DATABASE_URL", DEFAULT_DSN),
        help="ledger DSN (default: $DATABASE_URL, else %(default)s)",
    )
    parser.add_argument(
        "--target",
        type=Path,
        default=DEFAULT_TARGET,
        help="live site checkout (default: %(default)s)",
    )
    parser.add_argument(
        "--no-push",
        action="store_true",
        help="export, build and copy, but do not commit or push",
    )
    return parser


def main(
    argv: list[str] | None = None,
    *,
    deployer: _Runner | None = None,
    out: TextIO = sys.stdout,
) -> int:
    args = build_parser().parse_args(argv)
    push = not args.no_push
    runner: _Runner = deployer or Deployer(
        DeployConfig(dsn=args.dsn, target=args.target, push=push), spawn=_run_inline
    )
    if not runner.start():
        print("A deploy is already running.", file=out)
        return 2
    run = runner.current
    assert run is not None
    report(run, out)
    return 0 if finished_ok(run, push=push) else 1


if __name__ == "__main__":
    raise SystemExit(main())
