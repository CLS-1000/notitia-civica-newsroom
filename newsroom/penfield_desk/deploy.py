"""Publish & Deploy: export, build, copy, and push the public site in one run.

Steps, each stopping the run if it fails:

0. Sign-off preflight: before anything is exported, every published or
   retracted article in the ledger must be llm_verified, human_approved, signed
   (editor, timestamp and proof hash) and carry every desk check ticked. One
   that does not stops the run, so nothing reaches the site without the desk.
1. Export: web_public/scripts/export_verified.py writes the verified articles to
   web_public/src/data. It exits non-zero when an article was edited after
   sign-off, so a tampered article stops the deploy here.
2. Build: rebuild the Oregon tracker index from the signed cards the Pages
   checkout already serves (stops if they disagree with summary.json), run
   ``npx astro build --base <base>`` inside web_public, then the link check,
   which fails if any internal href or src leaves the base or resolves to nothing
   in the build or the checkout.
3. Copy: every file in web_public/dist is copied over the Pages checkout. Files
   are added or replaced, never deleted, and ``.git`` is never touched, because
   the checkout also holds pages that the Astro build does not make.
4. Publish: only the copied paths are staged, committed and pushed, so stray
   files in the checkout (scripts, backups) are never published by accident.
   The run refuses to start if anything is already staged there, and refuses
   to publish if any copied path matches the checkout's .gitignore, so ignored
   working files (owc/, intake/raw/private/ and the like) cannot be published.
   Files that are tracked but now ignored are listed as a warning.

Every finished run adds one row to deploy_log (migrations/012_deploy_log.sql):
its times, result, the signed articles it set out to publish and a short error.
The [Guide] reads that table, so a failed deploy is still known after a restart.
Writing the row never changes the run's result.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

import psycopg
from psycopg.rows import dict_row

from newsroom.harlan_eternity.signoff import REQUIRED_CHECKS

REPO_ROOT: Final = Path(__file__).resolve().parents[2]
DEFAULT_TARGET: Final = Path.home() / "notitia-civica"
DEFAULT_BASE: Final = "/notitia-civica-ux"
PUBLIC_URL: Final = "https://cls-1000.github.io/notitia-civica-ux/"
#: The one repository and branch GitHub Pages serves the live site from. A deploy
#: into any other checkout -- the newsroom's own gh-pages, a feature branch of the
#: site repo -- is refused before anything is copied or pushed.
LIVE_REPO: Final = "cls-1000/notitia-civica-ux"
LIVE_BRANCH: Final = "main"
STEP_NAMES: Final = ("Export", "Build", "Copy", "Publish")
#: deploy_log.error holds at most this many characters.
ERROR_LIMIT: Final = 500
_GIT_ADD_BATCH: Final = 200

StepState = Literal["pending", "running", "ok", "failed", "skipped"]
CommandRunner = Callable[[Sequence[str], Path], "subprocess.CompletedProcess[str]"]


def run_command(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(argv), cwd=cwd, capture_output=True, text=True, check=False, timeout=900
    )


@dataclass(frozen=True, slots=True)
class DeployConfig:
    dsn: str
    web_public: Path = REPO_ROOT / "web_public"
    target: Path = DEFAULT_TARGET
    base: str = DEFAULT_BASE
    public_url: str = PUBLIC_URL
    python: str = sys.executable
    push: bool = True


@dataclass(slots=True)
class Step:
    name: str
    state: StepState = "pending"
    lines: list[str] = field(default_factory=list)


@dataclass(slots=True)
class DeployRun:
    started_at: str
    steps: list[Step]
    finished_at: str | None = None
    commit: str | None = None
    copied: list[str] = field(default_factory=list)
    #: Articles signed when the run started: the set it set out to publish.
    article_ids: list[str] = field(default_factory=list)

    @property
    def running(self) -> bool:
        return self.finished_at is None

    @property
    def succeeded(self) -> bool:
        return not self.running and all(step.state == "ok" for step in self.steps)

    @property
    def result(self) -> Literal["ok", "failed", "skipped"]:
        """How a finished run ended, as deploy_log records it."""
        if any(step.state == "failed" for step in self.steps):
            return "failed"
        if self.succeeded:
            return "ok"
        return "skipped"

    @property
    def error(self) -> str:
        """The failed step's own message, cut to fit deploy_log."""
        for step in self.steps:
            if step.state != "failed":
                continue
            message = next(
                (line for line in reversed(step.lines) if line.startswith("FAILED:")),
                "failed",
            )
            return f"{step.name}: {message.removeprefix('FAILED:').strip()}"[
                :ERROR_LIMIT
            ]
        return ""


class DeployError(RuntimeError):
    pass


def signoff_problems(conn: psycopg.Connection[Any]) -> list[str]:
    """Name every public article that did not come through a complete desk sign-off.

    Public means published or retracted, the two statuses the export reads.
    """
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT slug, status::text AS status, analysis_tier::text AS tier,
                   human_approved, editor_name, signed_at, editorial_proof_hash,
                   sign_off_checks
            FROM articles
            WHERE status IN ('published', 'retracted')
            ORDER BY slug
            """
        ).fetchall()
    problems: list[str] = []
    for row in rows:
        issues: list[str] = []
        if row["tier"] != "llm_verified":
            issues.append(f"analysis_tier is {row['tier']}")
        if row["human_approved"] is not True:
            issues.append("not human_approved")
        if not (row["editor_name"] or "").strip():
            issues.append("no editor signature")
        if not row["signed_at"]:
            issues.append("no signed_at")
        if not row["editorial_proof_hash"]:
            issues.append("no proof hash")
        checks = (
            row["sign_off_checks"] if isinstance(row["sign_off_checks"], dict) else {}
        )
        unticked = [name for name in REQUIRED_CHECKS if checks.get(name) is not True]
        if unticked:
            issues.append(f"desk checks not ticked: {', '.join(unticked)}")
        if issues:
            problems.append(f"{row['slug']} ({row['status']}): {'; '.join(issues)}")
    return problems


def signed_article_ids(conn: psycopg.Connection[Any]) -> list[str]:
    """Articles that are signed and published: the ones a deploy exports."""
    rows = conn.execute(
        """
        SELECT article_id::text FROM articles
        WHERE status = 'published' AND editorial_proof_hash IS NOT NULL
        ORDER BY article_id
        """
    ).fetchall()
    return [str(row[0]) for row in rows]


def write_deploy_log(conn: psycopg.Connection[Any], run: DeployRun) -> None:
    """Add the one deploy_log row for a finished run."""
    conn.execute(
        """
        INSERT INTO deploy_log
            (started_at, finished_at, result, article_ids, commit_sha, error)
        VALUES (%s, %s, %s, %s::uuid[], %s, %s)
        """,
        (
            run.started_at,
            run.finished_at,
            run.result,
            run.article_ids,
            run.commit,
            run.error,
        ),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _tail(text: str, limit: int = 40) -> list[str]:
    lines = [line for line in text.splitlines() if line.strip()]
    return lines[-limit:]


class Deployer:
    """Runs one deploy at a time on a background thread."""

    def __init__(
        self,
        config: DeployConfig,
        *,
        command: CommandRunner = run_command,
        spawn: Callable[[Callable[[], None]], None] | None = None,
    ) -> None:
        self.config = config
        self._command = command
        self._spawn = spawn or _spawn_thread
        self._lock = threading.Lock()
        self.current: DeployRun | None = None

    def start(self) -> bool:
        with self._lock:
            if self.current is not None and self.current.running:
                return False
            self.current = DeployRun(_now(), [Step(name) for name in STEP_NAMES])
            run = self.current
        self._spawn(lambda: self._execute(run))
        return True

    # --- Steps ----------------------------------------------------------------

    def _execute(self, run: DeployRun) -> None:
        actions: list[Callable[[Step], None]] = [
            self._export,
            self._build,
            lambda step: self._copy(step, run),
            lambda step: self._publish(step, run),
        ]
        run.article_ids = self._signed_ids()
        failed = False
        for step, action in zip(run.steps, actions, strict=True):
            if failed:
                step.state = "skipped"
                continue
            step.state = "running"
            try:
                action(step)
            except (DeployError, OSError, subprocess.SubprocessError) as error:
                step.lines.append(f"FAILED: {error}")
                step.state = "failed"
                failed = True
            else:
                if step.state == "running":
                    step.state = "ok"
        run.finished_at = _now()
        self._log(run)

    def _signed_ids(self) -> list[str]:
        """Read the signed articles at the start; an unreadable ledger gives none.

        The sign-off preflight reads the same ledger and stops the run if it is
        down, so an empty list here never hides a deploy that went out.
        """
        try:
            with psycopg.connect(self.config.dsn, connect_timeout=3) as conn:
                return signed_article_ids(conn)
        except psycopg.Error:
            return []

    def _log(self, run: DeployRun) -> None:
        """Write the run's deploy_log row. A failure is noted, never raised."""
        try:
            with psycopg.connect(
                self.config.dsn, autocommit=True, connect_timeout=3
            ) as conn:
                write_deploy_log(conn, run)
        except psycopg.Error as error:
            first = str(error).strip().splitlines()[0] if str(error).strip() else ""
            run.steps[-1].lines.append(
                f"WARNING: this run was not written to the deploy log: {first}"
            )

    def _check(self, step: Step, argv: Sequence[str], cwd: Path) -> str:
        step.lines.append("$ " + " ".join(argv))
        result = self._command(argv, cwd)
        step.lines.extend(_tail(result.stdout))
        step.lines.extend(_tail(result.stderr))
        if result.returncode != 0:
            raise DeployError(f"{argv[0]} exited {result.returncode}")
        return result.stdout

    def _export(self, step: Step) -> None:
        web = self.config.web_public
        self._preflight()
        self._signoff_preflight(step)
        self._check(
            step,
            [
                self.config.python,
                str(web / "scripts" / "export_verified.py"),
                "--dsn",
                self.config.dsn,
                "--out",
                str(web / "src" / "data"),
            ],
            REPO_ROOT,
        )

    def _build(self, step: Step) -> None:
        web = self.config.web_public
        oregon = self.config.target / "oregon"
        if oregon.is_dir():
            self._check(
                step,
                [
                    self.config.python,
                    str(web / "scripts" / "build_oregon_index.py"),
                    "--source",
                    str(oregon),
                ],
                web,
            )
        self._check(step, ["npx", "astro", "build", "--base", self.config.base], web)
        self._check(
            step,
            [
                "node",
                "scripts/check_links.mjs",
                "--base",
                self.config.base,
                "--pages-dir",
                str(self.config.target),
            ],
            web,
        )

    def _copy(self, step: Step, run: DeployRun) -> None:
        dist = self.config.web_public / "dist"
        target = self.config.target
        if not (dist / "index.html").is_file():
            raise DeployError(f"{dist} has no index.html; the build made no site")
        copied: list[str] = []
        for source in sorted(dist.rglob("*")):
            relative = source.relative_to(dist)
            if relative.parts[0] == ".git":
                raise DeployError("dist contains .git; refusing to copy it")
            if source.is_dir():
                continue
            destination = target / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)
            copied.append(relative.as_posix())
        run.copied = copied
        step.lines.append(f"Copied {len(copied)} files into {target} (.git untouched)")

    def _publish(self, step: Step, run: DeployRun) -> None:
        target = self.config.target
        if not self.config.push:
            step.lines.append("Push disabled; files copied but not committed.")
            step.state = "skipped"
            return
        self._refuse_ignored(step, run.copied)
        self._warn_tracked_ignored(step)
        for start in range(0, len(run.copied), _GIT_ADD_BATCH):
            batch = run.copied[start : start + _GIT_ADD_BATCH]
            self._check(step, ["git", "add", "--", *batch], target)
        staged = self._command(["git", "diff", "--cached", "--quiet"], target)
        if staged.returncode == 0:
            step.lines.append("No changes to publish; the live site is current.")
            return
        message = f"deploy(public): publish Astro build from Penfield Desk {_now()}"
        self._check(step, ["git", "commit", "-m", message], target)
        run.commit = self._check(
            step, ["git", "rev-parse", "--short", "HEAD"], target
        ).strip()
        self._check(step, ["git", "push", "origin", f"HEAD:{LIVE_BRANCH}"], target)

    def _refuse_ignored(self, step: Step, paths: Sequence[str]) -> None:
        """Stop if any path about to be published matches the checkout's .gitignore."""
        ignored: list[str] = []
        for start in range(0, len(paths), _GIT_ADD_BATCH):
            batch = list(paths[start : start + _GIT_ADD_BATCH])
            result = self._command(
                ["git", "check-ignore", "--no-index", "--", *batch], self.config.target
            )
            if result.returncode == 0:
                ignored.extend(line for line in result.stdout.splitlines() if line)
            elif result.returncode != 1:
                raise DeployError(f"git check-ignore exited {result.returncode}")
        if ignored:
            step.lines.extend(f"ignored: {path}" for path in ignored[:20])
            raise DeployError(
                f"{len(ignored)} copied paths match .gitignore in the checkout; "
                "refusing to publish them"
            )

    def _warn_tracked_ignored(self, step: Step) -> None:
        """List files that are public although .gitignore now excludes them."""
        result = self._command(
            ["git", "ls-files", "--cached", "--ignored", "--exclude-standard"],
            self.config.target,
        )
        tracked = [line for line in result.stdout.splitlines() if line]
        if result.returncode == 0 and tracked:
            step.lines.append(
                f"WARNING: {len(tracked)} tracked files match .gitignore and are still "
                "public; remove them with git rm --cached:"
            )
            step.lines.extend(f"  {path}" for path in tracked[:20])

    def _signoff_preflight(self, step: Step) -> None:
        try:
            with psycopg.connect(self.config.dsn, autocommit=True) as conn:
                problems = signoff_problems(conn)
        except psycopg.Error as error:
            raise DeployError(f"sign-off preflight could not read the ledger: {error}")
        if problems:
            step.lines.append("Sign-off preflight refused these articles:")
            step.lines.extend(f"  {item}" for item in problems[:20])
            raise DeployError(
                f"{len(problems)} public article(s) lack a complete desk sign-off"
            )
        step.lines.append("Sign-off preflight: every public article is signed.")

    def _require_live_site(self, target: Path) -> None:
        """Refuse unless `target` is the live site repo checked out on its Pages branch."""
        remote = self._command(["git", "remote", "get-url", "origin"], target)
        repo = _github_repo(remote.stdout) if remote.returncode == 0 else None
        if repo != LIVE_REPO:
            shown = remote.stdout.strip() or "no origin remote"
            raise DeployError(
                f"{target} is not the live site: origin is {shown}, "
                f"expected github.com/{LIVE_REPO}"
            )
        branch = self._command(["git", "branch", "--show-current"], target)
        current = branch.stdout.strip() if branch.returncode == 0 else ""
        if current != LIVE_BRANCH:
            raise DeployError(
                f"{target} is on branch {current or '(detached)'}; the live site "
                f"publishes from {LIVE_BRANCH}. Check out {LIVE_BRANCH} first."
            )

    def _preflight(self) -> None:
        target = self.config.target
        if not (target / ".git").exists():
            raise DeployError(f"{target} is not a git checkout")
        if not (self.config.web_public / "package.json").is_file():
            raise DeployError(f"{self.config.web_public} is not the Astro project")
        self._require_live_site(target)
        if self.config.push:
            staged = self._command(["git", "diff", "--cached", "--quiet"], target)
            if staged.returncode != 0:
                raise DeployError(
                    f"{target} already has staged changes; commit or unstage them "
                    "first so the deploy commit holds only the build"
                )


def _github_repo(remote_url: str) -> str | None:
    """`owner/name` (lowercased) from a github.com https or ssh remote URL, else None."""
    url = remote_url.strip()
    for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/"):
        if url.lower().startswith(prefix):
            path = url[len(prefix) :].rstrip("/")
            path = path.removesuffix(".git")
            return path.lower() if path.count("/") == 1 else None
    return None


def _spawn_thread(work: Callable[[], None]) -> None:
    threading.Thread(target=work, daemon=True, name="deploy").start()
