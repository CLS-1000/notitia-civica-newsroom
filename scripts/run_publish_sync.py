#!/usr/bin/env python3
"""Pre-flight, optional WSB generation, and public-site Publish & Sync runner."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

# Run as `python scripts/run_publish_sync.py`, Python puts scripts/ (not the repo
# root) on sys.path, so the newsroom imports below would fail without this.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from newsroom.penfield_desk.deploy import (
    DEFAULT_TARGET,
    LIVE_BRANCH,
    DeployConfig,
    Deployer,
    DeployRun,
    signoff_problems,
)
from newsroom.story_builder import store, world_state_brief
from platform_api.settings import REPO_ROOT, Settings

EDGE_SYNC_STATE = REPO_ROOT / "data" / "edge_sync_state.json"

# DATABASE_URL like the rest of the desk; RADIANT_DSN still works for older setups.
DEFAULT_DSN = (
    os.environ.get("DATABASE_URL")
    or os.environ.get("RADIANT_DSN")
    or "dbname=radiant_ledger"
)
CommandFn = Callable[[Sequence[str], Path], subprocess.CompletedProcess[str]]


def _run_git(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), cwd=cwd, capture_output=True, text=True, check=False, timeout=120
    )


def ensure_live_branch(
    target: Path,
    *,
    fix_branch: bool = False,
    pull: bool = True,
    runner: CommandFn = _run_git,
) -> list[str]:
    """Verify target is clean on LIVE_BRANCH (switching/pulling if fix_branch=True)."""
    notes: list[str] = []
    if not (target / ".git").exists():
        raise RuntimeError(f"{target} is not a git checkout")

    branch = runner(["git", "branch", "--show-current"], target)
    current = branch.stdout.strip() if branch.returncode == 0 else ""

    status = runner(["git", "status", "--porcelain"], target)
    if status.returncode != 0:
        raise RuntimeError(f"git status failed in {target}: {status.stderr.strip()}")
    if status.stdout.strip():
        raise RuntimeError(f"{target} has uncommitted changes; clean or commit first")

    if current != LIVE_BRANCH:
        if not fix_branch:
            raise RuntimeError(
                f"{target} is on branch {current or '(detached)'}; "
                f"check out {LIVE_BRANCH} or pass --fix-branch"
            )
        sw = runner(["git", "switch", LIVE_BRANCH], target)
        if sw.returncode != 0:
            raise RuntimeError(f"git switch {LIVE_BRANCH} failed: {sw.stderr.strip()}")
        notes.append(
            f"Switched {target} from {current or '(detached)'} to {LIVE_BRANCH}."
        )

    if pull:
        pl = runner(["git", "pull", "--ff-only", "origin", LIVE_BRANCH], target)
        if pl.returncode != 0:
            raise RuntimeError(f"git pull --ff-only failed: {pl.stderr.strip()}")
        notes.append(f"Synced {target} ({LIVE_BRANCH}) with origin/{LIVE_BRANCH}.")
    return notes


def run_edge_sync(*, dsn: str, dry_run: bool = False) -> int:
    """Push newly signed articles and editions to the edge, when it is configured."""
    from platform_api import edge_sync
    from platform_api.ledger import GatewayLedger

    settings = Settings.from_env()
    if settings.edge_sync_url is None or settings.sync_ingest_token is None:
        print(
            "Edge sync skipped: EDGE_SYNC_URL and SYNC_INGEST_TOKEN are not both set."
        )
        return 0
    result = edge_sync.push(
        dsn=dsn,
        url=settings.edge_sync_url,
        token=settings.sync_ingest_token,
        archive_root=settings.archive_root,
        dossier_dir=settings.dossier_dir,
        state_path=EDGE_SYNC_STATE,
        ledger=GatewayLedger(settings.ledger_path),
        dry_run=dry_run,
    )
    verb = (
        "Sent" if result["sent"] else ("Would send" if dry_run else "Nothing new for")
    )
    print(
        f"{verb} the edge: {len(result['articles'])} articles, "
        f"{len(result['editions'])} dossier editions, {result['blobs']} payloads."
    )
    if result["blobs_not_sent"]:
        print(
            f"  Payloads not sent (missing, changed or too large): {', '.join(result['blobs_not_sent'])}"
        )
    if result.get("edge"):
        print(f"  Edge inserted: {result['edge']['inserted']}")
    return 0


def run_publish_sync(
    *,
    dsn: str = DEFAULT_DSN,
    target: Path = DEFAULT_TARGET,
    fix_branch: bool = False,
    run_wsb: bool = False,
    push: bool = True,
    dry_run: bool = False,
    runner: CommandFn = _run_git,
    deployer_factory: Callable[[DeployConfig], Any] = Deployer,
    edge_sync: bool = False,  # only the CLI turns it on; library callers never push
) -> int:
    for note in ensure_live_branch(
        target, fix_branch=fix_branch, pull=not dry_run, runner=runner
    ):
        print(note)

    if run_wsb:
        with psycopg.connect(dsn) as conn:
            cand = world_state_brief.build(conn, datetime.now(UTC))
            if cand is None:
                print("WSB skipped: fewer than MIN_ITEMS triage leads in window.")
            else:
                cid, added = store.save_candidate(conn, cand)
                conn.commit()
                print(f"WSB candidate {cid} ({cand.title!r}, added={added}).")

    if dry_run:
        with psycopg.connect(dsn, autocommit=True) as conn:
            problems = signoff_problems(conn)
        if problems:
            print("Sign-off preflight issues:", file=sys.stderr)
            for problem in problems:
                print(f"  - {problem}", file=sys.stderr)
            return 1
        print(
            "Dry-run preflight passed: target branch clean and all public articles signed."
        )
        return run_edge_sync(dsn=dsn, dry_run=True) if edge_sync else 0

    config = DeployConfig(dsn=dsn, target=target, push=push)
    deployer = deployer_factory(config)
    if not deployer.start():
        print("Deploy already running.", file=sys.stderr)
        return 1
    while deployer.current is not None and deployer.current.running:
        time.sleep(0.2)
    run: DeployRun | None = deployer.current
    if run is None:
        print("Deploy produced no run state.", file=sys.stderr)
        return 1
    for step in run.steps:
        print(f"[{step.state.upper()}] {step.name}")
        for line in step.lines:
            print(f"  {line}")
    if not run.succeeded:
        return 1
    return run_edge_sync(dsn=dsn) if edge_sync else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dsn", default=DEFAULT_DSN)
    parser.add_argument("--target", type=Path, default=DEFAULT_TARGET)
    parser.add_argument("--fix-branch", action="store_true")
    parser.add_argument("--wsb", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--no-edge-sync", action="store_true", help="do not push to EDGE_SYNC_URL"
    )
    parser.add_argument(
        "--edge-sync-only",
        action="store_true",
        help="only push newly signed items to the edge; no site deploy",
    )
    args = parser.parse_args(argv)
    try:
        if args.edge_sync_only:
            return run_edge_sync(dsn=args.dsn, dry_run=args.dry_run)
        return run_publish_sync(
            dsn=args.dsn,
            target=args.target,
            fix_branch=args.fix_branch,
            run_wsb=args.wsb,
            push=not args.no_push,
            dry_run=args.dry_run,
            edge_sync=not args.no_edge_sync,
        )
    except RuntimeError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
