"""The deploy log: one row per Publish & Deploy run, read by the [Guide].

The deployer runs against the real PostgreSQL test fixtures with fake commands,
so nothing is exported, built or pushed. The restart test builds a second,
fresh desk over the same database and checks the guide shows the same stuck
stories as the desk that ran the deploy.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_master_cockpit import FakeCommands, run_now
from test_penfield_guide import no_live
from test_phase2_workstation import BASE_URL, SLUG, FakeAnthropic, drafter, seed, sign

from newsroom.penfield_desk import guide
from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.deploy import (
    ERROR_LIMIT,
    DeployConfig,
    Deployer,
    DeployRun,
    Step,
)
from newsroom.penfield_desk.fleet import Fleet


@pytest.fixture
def site(tmp_path: Path) -> tuple[Path, Path]:
    web = tmp_path / "web_public"
    (web / "dist").mkdir(parents=True)
    (web / "package.json").write_text("{}")
    (web / "dist" / "index.html").write_text("<html>new</html>")
    target = tmp_path / "pages"
    (target / ".git").mkdir(parents=True)
    return web, target


def deployer(
    dsn: str, site: tuple[Path, Path], commands: FakeCommands, *, push: bool = True
) -> Deployer:
    web, target = site
    return Deployer(
        DeployConfig(dsn=dsn, web_public=web, target=target, python="py", push=push),
        command=commands,
        spawn=run_now,
    )


def log_rows(db: Conn) -> list[dict[str, Any]]:
    with db.cursor(row_factory=psycopg.rows.dict_row) as cursor:
        return cursor.execute(
            """
            SELECT result, article_ids::text[] AS article_ids, commit_sha, error,
                   finished_at >= started_at AS ordered
            FROM deploy_log ORDER BY deploy_id
            """
        ).fetchall()


def article_id(db: Conn) -> str:
    row = db.execute(
        "SELECT article_id::text FROM articles WHERE slug = %s", (SLUG,)
    ).fetchone()
    assert row is not None
    return str(row[0])


# --- The table ----------------------------------------------------------------------


def test_deploy_log_rows_are_never_changed(db: Conn) -> None:
    db.execute(
        "INSERT INTO deploy_log (started_at, finished_at, result) "
        "VALUES (now(), now(), 'ok')"
    )
    for statement in (
        "UPDATE deploy_log SET result = 'failed'",
        "DELETE FROM deploy_log",
        "TRUNCATE deploy_log",
    ):
        with pytest.raises(psycopg.errors.RaiseException):
            db.execute(statement)
    assert [row["result"] for row in log_rows(db)] == ["ok"]


def test_deploy_log_refuses_unknown_results_and_long_errors(db: Conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO deploy_log (started_at, finished_at, result) "
            "VALUES (now(), now(), 'maybe')"
        )
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO deploy_log (started_at, finished_at, result, error) "
            "VALUES (now(), now(), 'failed', %s)",
            ("x" * (ERROR_LIMIT + 1),),
        )


# --- The deployer writes one row per run --------------------------------------------


def test_successful_run_writes_one_ok_row_with_the_signed_stories(
    ledger_dsn: str, db: Conn, site: tuple[Path, Path]
) -> None:
    seed(db)
    sign(db)
    run_deployer = deployer(ledger_dsn, site, FakeCommands())
    assert run_deployer.start()
    assert run_deployer.current is not None and run_deployer.current.succeeded
    rows = log_rows(db)
    assert len(rows) == 1
    assert rows[0]["result"] == "ok"
    assert rows[0]["article_ids"] == [article_id(db)]
    assert rows[0]["commit_sha"] == "abc1234"
    assert rows[0]["error"] == ""
    assert rows[0]["ordered"]


def test_failed_run_writes_one_failed_row_with_a_short_error(
    ledger_dsn: str, db: Conn, site: tuple[Path, Path]
) -> None:
    seed(db)
    sign(db)
    run_deployer = deployer(ledger_dsn, site, FakeCommands(fail="check_links.mjs"))
    run_deployer.start()
    rows = log_rows(db)
    assert len(rows) == 1
    assert rows[0]["result"] == "failed"
    assert rows[0]["article_ids"] == [article_id(db)]
    assert rows[0]["commit_sha"] is None
    assert rows[0]["error"] == "Build: node exited 1"


def test_run_with_push_turned_off_is_logged_as_skipped(
    ledger_dsn: str, db: Conn, site: tuple[Path, Path]
) -> None:
    deployer(ledger_dsn, site, FakeCommands(), push=False).start()
    assert [row["result"] for row in log_rows(db)] == ["skipped"]


def test_each_run_adds_exactly_one_row(
    ledger_dsn: str, db: Conn, site: tuple[Path, Path]
) -> None:
    deployer(ledger_dsn, site, FakeCommands()).start()
    deployer(ledger_dsn, site, FakeCommands(fail="astro")).start()
    deployer(ledger_dsn, site, FakeCommands()).start()
    assert [row["result"] for row in log_rows(db)] == ["ok", "failed", "ok"]


def test_a_log_write_that_fails_leaves_the_run_unchanged(
    ledger_dsn: str,
    db: Conn,
    site: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(conn: Any, run: Any) -> None:
        raise psycopg.errors.UndefinedTable('relation "deploy_log" does not exist')

    monkeypatch.setattr("newsroom.penfield_desk.deploy.write_deploy_log", refuse)
    run_deployer = deployer(ledger_dsn, site, FakeCommands())
    run_deployer.start()
    run = run_deployer.current
    assert run is not None
    assert run.succeeded
    assert [step.state for step in run.steps] == ["ok", "ok", "ok", "ok"]
    assert "not written to the deploy log" in run.steps[-1].lines[-1]
    assert log_rows(db) == []


def test_error_text_is_cut_to_the_column_limit() -> None:
    run = DeployRun(
        started_at="2026-12-01T00:00:00+00:00",
        steps=[Step("Export", "failed", ["FAILED: " + "x" * 2000])],
        finished_at="2026-12-01T00:01:00+00:00",
    )
    assert run.result == "failed"
    assert len(run.error) == ERROR_LIMIT
    assert run.error.startswith("Export: xxx")


# --- The guide reads the log, so a restart changes nothing --------------------------


def make_desk(dsn: str, site: tuple[Path, Path], tmp_path: Path) -> TestClient:
    """A desk app as it starts: a new Deployer with no run in memory."""
    web, target = site
    app = create_app(
        dsn,
        lambda: drafter(FakeAnthropic()),
        fleet=Fleet(dsn, tmp_path / "runs.jsonl", env={}),
        deployer=Deployer(
            DeployConfig(dsn=dsn, web_public=web, target=target, python="py"),
            command=FakeCommands(fail="check_links.mjs"),
            spawn=run_now,
        ),
        archive_root=tmp_path,
    )
    return TestClient(app, base_url=BASE_URL)


def stuck_in(html: str) -> list[tuple[str, str]]:
    """(stage count, reason) pairs the guide shows for signed and exported."""
    counts = re.findall(r'data-stage="(signed|exported)">(\d+)<', html)
    reasons = re.findall(r'class="guide-reason reason-(\w+)"', html)
    return [*counts, *(("reason", item) for item in reasons)]


@pytest.fixture
def no_live_git(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The fake site checkout has no git history: nothing is live."""
    monkeypatch.setattr(guide, "live_slugs", lambda target, runner=no_live: set[str]())
    yield


def test_restart_shows_the_same_sync_failed_story(
    ledger_dsn: str,
    db: Conn,
    site: tuple[Path, Path],
    tmp_path: Path,
    no_live_git: None,
) -> None:
    seed(db)
    sign(db)
    with make_desk(ledger_dsn, site, tmp_path) as first:
        first.post("/publish/deploy")
        before = first.get("/guide").text
    assert [row["result"] for row in log_rows(db)] == ["failed"]
    assert 'data-stage="signed">1<' in before
    assert "sync failed" in before

    # A fresh desk: new app, new Deployer, nothing in memory, the same log rows.
    with make_desk(ledger_dsn, site, tmp_path) as restarted:
        app_deployer = restarted.app.state.deployer  # type: ignore[attr-defined]
        assert app_deployer.current is None
        after = restarted.get("/guide").text
    assert stuck_in(after) == stuck_in(before)
    assert "sync failed" in after


def test_restart_after_a_successful_deploy_still_flags_a_story_not_live(
    ledger_dsn: str,
    db: Conn,
    site: tuple[Path, Path],
    tmp_path: Path,
    no_live_git: None,
) -> None:
    seed(db)
    sign(db)
    deployer(ledger_dsn, site, FakeCommands()).start()
    assert [row["result"] for row in log_rows(db)] == ["ok"]
    with make_desk(ledger_dsn, site, tmp_path) as fresh:
        html = fresh.get("/guide").text
    assert 'data-stage="signed">1<' in html
    assert "reason-sync_failed" in html


def test_signed_story_with_no_logged_deploy_is_not_stuck(
    ledger_dsn: str,
    db: Conn,
    site: tuple[Path, Path],
    tmp_path: Path,
    no_live_git: None,
) -> None:
    seed(db)
    sign(db)
    with make_desk(ledger_dsn, site, tmp_path) as fresh:
        html = fresh.get("/guide").text
    assert 'data-stage="signed">1<' in html
    assert "reason-sync_failed" not in html


def test_guide_without_the_deploy_log_table_still_renders(
    ledger_dsn: str,
    db: Conn,
    site: tuple[Path, Path],
    tmp_path: Path,
    no_live_git: None,
) -> None:
    """Before migration 012 is applied the panel works and says why."""
    seed(db)
    sign(db)
    db.execute("ALTER TABLE deploy_log RENAME TO deploy_log_moved")
    loaded = guide.load_guide(
        ledger_dsn, web_public=tmp_path, target=tmp_path, runner=no_live
    )
    assert loaded.db_ok
    assert not loaded.deploy_log_known
    assert loaded.counts["signed"] == 1
    with make_desk(ledger_dsn, site, tmp_path) as fresh:
        html = fresh.get("/guide").text
    assert "deploy history isn't set up yet" in html
