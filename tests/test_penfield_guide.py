"""The Penfield Desk [Guide] panel: stage counts, stuck reasons, read-only, house style.

classify() is pure and tested on its own; the loader and the route run against
the real PostgreSQL fixtures. Nothing here touches a real site checkout: the
live check gets a fake git runner or a throwaway repository.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_phase2_workstation import BASE_URL, SLUG, FakeAnthropic, drafter, seed, sign

from newsroom.penfield_desk import guide
from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.deploy import DeployConfig, Deployer
from newsroom.penfield_desk.fleet import Fleet

TEMPLATE = (
    Path(__file__).resolve().parents[1]
    / "newsroom"
    / "penfield_desk"
    / "templates"
    / "_guide.html"
)
SIGNED_AT = "2026-12-01T10:00:00Z"
ARTICLE_ID = "00000000-0000-4000-8000-000000000001"


def article(**overrides: Any) -> dict[str, Any]:
    return {
        "article_id": ARTICLE_ID,
        "slug": "story",
        "headline": "A story",
        "status": "drafting",
        "editorial_proof_hash": None,
        "signed_at": None,
        "since": datetime(2026, 12, 1, tzinfo=UTC),
    } | overrides


def signed(**overrides: Any) -> dict[str, Any]:
    return (
        article(status="published", editorial_proof_hash="a" * 64, signed_at=SIGNED_AT)
        | overrides
    )


def history(
    *, failed: set[str] | None = None, last_ok: str | None = None
) -> guide.DeployHistory:
    return guide.DeployHistory(
        failed_ids=frozenset(failed or set()),
        last_ok_finished_at=datetime.fromisoformat(last_ok) if last_ok else None,
    )


def place(
    item: dict[str, Any],
    *,
    passing: bool = False,
    exported: set[str] | None = None,
    live: set[str] | None = None,
    last: guide.DeployHistory | None = None,
) -> guide.StoryState | None:
    return guide.classify(
        item,
        gates_pass=passing,
        exported=exported or set(),
        live=live or set(),
        history=last,
    )


# --- classify: one stage per story, the furthest it reached -----------------------


def test_failing_draft_is_a_rule_based_draft() -> None:
    state = place(article())
    assert state is not None
    assert (state.stage, state.reason) == ("draft", "rule_based")


def test_held_draft_is_a_draft_on_hold_even_when_gates_pass() -> None:
    state = place(article(status="compliance_hold"), passing=True)
    assert state is not None
    assert (state.stage, state.reason) == ("draft", "on_hold")


def test_passing_unsigned_draft_is_sign_ready_and_unsigned() -> None:
    state = place(article(status="approved"), passing=True)
    assert state is not None
    assert (state.stage, state.reason) == ("sign_ready", "unsigned")


def test_published_row_without_proof_is_never_counted_as_signed() -> None:
    state = place(article(status="published"), passing=False)
    assert state is not None
    assert state.stage == "draft"


def test_signed_story_awaiting_its_first_deploy_is_not_stuck() -> None:
    state = place(signed())
    assert state is not None
    assert (state.stage, state.reason) == ("signed", None)


def test_logged_failed_deploy_that_included_the_story_is_sync_failed() -> None:
    state = place(signed(), last=history(failed={ARTICLE_ID}))
    assert state is not None
    assert (state.stage, state.reason) == ("signed", "sync_failed")


def test_failed_deploy_that_did_not_include_the_story_does_not_count() -> None:
    other = "00000000-0000-4000-8000-000000000002"
    state = place(signed(), last=history(failed={other}))
    assert state is not None
    assert state.reason is None


def test_successful_deploy_after_signing_without_the_story_live_is_sync_failed() -> (
    None
):
    state = place(signed(), last=history(last_ok="2026-12-01T11:00:00+00:00"))
    assert state is not None
    assert (state.stage, state.reason) == ("signed", "sync_failed")


def test_successful_deploy_that_finished_before_the_signature_does_not_count() -> None:
    state = place(signed(), last=history(last_ok="2026-12-01T09:00:00+00:00"))
    assert state is not None
    assert state.reason is None


def test_empty_or_missing_deploy_log_marks_nothing() -> None:
    for last in (history(), None):
        state = place(signed(), last=last)
        assert state is not None
        assert state.reason is None


def test_exported_story_not_live_after_a_successful_deploy_is_sync_failed() -> None:
    state = place(
        signed(), exported={"story"}, last=history(last_ok="2026-12-01T11:00:00+00:00")
    )
    assert state is not None
    assert (state.stage, state.reason) == ("exported", "sync_failed")


def test_live_story_is_live_and_never_stuck() -> None:
    state = place(
        signed(),
        exported={"story"},
        live={"story"},
        last=history(failed={ARTICLE_ID}, last_ok="2026-12-01T11:00:00+00:00"),
    )
    assert state is not None
    assert (state.stage, state.reason) == ("live", None)


def test_retracted_story_is_left_out() -> None:
    assert place(signed(status="retracted")) is None


def test_summarize_counts_each_story_once_and_lists_stuck_newest_first() -> None:
    states = [
        place(article(slug="a", since=datetime(2026, 12, 1, tzinfo=UTC))),
        place(article(slug="b", since=datetime(2026, 12, 3, tzinfo=UTC))),
        place(article(slug="c", status="approved"), passing=True),
        place(signed(slug="d")),
        place(signed(slug="e"), exported={"e"}),
        place(signed(slug="f"), exported={"f"}, live={"f"}),
        place(signed(slug="g", status="retracted")),
    ]
    counts, stuck = guide.summarize(states)
    assert counts == {
        "draft": 2,
        "sign_ready": 1,
        "signed": 1,
        "exported": 1,
        "live": 1,
    }
    assert [item.slug for item in stuck["draft"]] == ["b", "a"]
    assert [item.slug for item in stuck["sign_ready"]] == ["c"]
    assert stuck["signed"] == stuck["exported"] == stuck["live"] == []


# --- What the guide reads from disk ------------------------------------------------


def test_exported_slugs_reads_the_export(tmp_path: Path) -> None:
    data = tmp_path / "src" / "data"
    data.mkdir(parents=True)
    (data / "articles.json").write_text(json.dumps([{"slug": "x"}, {"slug": "y"}]))
    assert guide.exported_slugs(tmp_path) == {"x", "y"}
    assert guide.exported_slugs(tmp_path / "missing") == set()


def test_live_slugs_reads_the_pushed_branch_only(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        out = (
            "citizens-cognisance/one/index.html\n"
            "citizens-cognisance/two/index.html\n"
            "citizens-cognisance/index.html\n"
        )
        return subprocess.CompletedProcess(argv, 0, out, "")

    assert guide.live_slugs(tmp_path, runner) == {"one", "two"}
    assert calls == [
        [
            "git", "ls-tree", "-r", "--name-only", "origin/main", "--",
            "citizens-cognisance/",
        ]
    ]  # fmt: skip


def test_live_slugs_is_unknown_when_the_checkout_cannot_be_read(
    tmp_path: Path,
) -> None:
    def failing(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 128, "", "not a git repository")

    assert guide.live_slugs(tmp_path, failing) is None


def test_live_slugs_from_a_real_checkout_ignores_unpushed_commits(
    tmp_path: Path,
) -> None:
    def git(*args: str, cwd: Path) -> None:
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    remote = tmp_path / "remote.git"
    git("init", "--bare", "-b", "main", str(remote), cwd=tmp_path)
    site = tmp_path / "site"
    git("clone", str(remote), str(site), cwd=tmp_path)
    git("config", "user.email", "t@example.invalid", cwd=site)
    git("config", "user.name", "t", cwd=site)
    git("checkout", "-b", "main", cwd=site)
    page = site / "citizens-cognisance" / "pushed" / "index.html"
    page.parent.mkdir(parents=True)
    page.write_text("x")
    git("add", ".", cwd=site)
    git("commit", "-m", "pushed", cwd=site)
    git("push", "origin", "main", cwd=site)
    local = site / "citizens-cognisance" / "local" / "index.html"
    local.parent.mkdir(parents=True)
    local.write_text("x")
    git("add", ".", cwd=site)
    git("commit", "-m", "not pushed", cwd=site)

    assert guide.live_slugs(site) == {"pushed"}


# --- The loader and the route against the real ledger -------------------------------


def write_export(web_public: Path, slugs: list[str]) -> None:
    data = web_public / "src" / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "articles.json").write_text(json.dumps([{"slug": s} for s in slugs]))


def no_live(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, 0, "", "")


def test_loader_counts_the_seeded_draft_as_sign_ready(
    ledger_dsn: str, db: Conn, tmp_path: Path
) -> None:
    seed(db)
    loaded = guide.load_guide(
        ledger_dsn,
        web_public=tmp_path,
        target=tmp_path,
        runner=no_live,
    )
    assert loaded.db_ok
    assert loaded.counts["sign_ready"] == 1
    assert sum(loaded.counts.values()) == 1
    assert [item["kind"] for item in loaded.todo] == ["[Sign]"]


def test_loader_counts_a_broken_draft_as_rule_based(
    ledger_dsn: str, db: Conn, tmp_path: Path
) -> None:
    seed(db, body="An unsourced claim.")
    loaded = guide.load_guide(
        ledger_dsn, web_public=tmp_path, target=tmp_path,
        runner=no_live,
    )  # fmt: skip
    assert loaded.counts["draft"] == 1
    assert [item.reason for item in loaded.stuck["draft"]] == ["rule_based"]


def test_named_subject_without_a_reply_request_is_not_sign_ready(
    ledger_dsn: str, db: Conn, tmp_path: Path
) -> None:
    seed(db)
    db.execute("UPDATE articles SET allegation_subjects = %s", ('["Example Agency"]',))
    loaded = guide.load_guide(
        ledger_dsn, web_public=tmp_path, target=tmp_path,
        runner=no_live,
    )  # fmt: skip
    assert loaded.counts["sign_ready"] == 0
    assert [item.reason for item in loaded.stuck["draft"]] == ["rule_based"]


def test_loader_follows_a_signed_story_through_export_and_live(
    ledger_dsn: str, db: Conn, tmp_path: Path
) -> None:
    seed(db)
    sign(db)

    def counts(**kwargs: Any) -> dict[str, int]:
        return guide.load_guide(
            ledger_dsn, web_public=tmp_path, target=tmp_path,
            **kwargs,
        ).counts  # fmt: skip

    assert counts(runner=no_live)["signed"] == 1
    write_export(tmp_path, [SLUG])
    assert counts(runner=no_live)["exported"] == 1

    def live(argv: Sequence[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        out = f"citizens-cognisance/{SLUG}/index.html\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    assert counts(runner=live) == {
        "draft": 0,
        "sign_ready": 0,
        "signed": 0,
        "exported": 0,
        "live": 1,
    }


def test_loader_counts_research_leads_as_stuck_before_draft(
    ledger_dsn: str, db: Conn, tmp_path: Path
) -> None:
    db.execute(
        """
        INSERT INTO research_leads
            (lead_id, adapter_name, subject_domain, anomaly_score, failed_gate,
             failed_reason, public_question, paste_ready_prompt)
        VALUES (gen_random_uuid(), 'spec1', 'oregon', 1, 'authority',
                'secondary only', 'Who approved it?', 'Assess this.')
        """
    )
    loaded = guide.load_guide(
        ledger_dsn, web_public=tmp_path, target=tmp_path,
        runner=no_live,
    )  # fmt: skip
    assert loaded.research_stuck == 1
    # Research stays out of [What To Do Next] unless asked for.
    assert loaded.todo == []
    shown = guide.load_guide(
        ledger_dsn, web_public=tmp_path, target=tmp_path, runner=no_live,
        include_research=True,
    )  # fmt: skip
    assert [item["kind"] for item in shown.todo] == ["[Research]"]


def test_loader_reports_a_down_database_instead_of_raising(tmp_path: Path) -> None:
    loaded = guide.load_guide(
        "postgresql://nobody@127.0.0.1:1/none",
        web_public=tmp_path,
        target=tmp_path,
        runner=no_live,
    )
    assert not loaded.db_ok


def test_loader_connection_refuses_writes(
    ledger_dsn: str, db: Conn, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The guide's own connection is read-only: a write attempt is refused."""
    seed(db)
    attempted: list[str] = []
    real = guide.gates_pass

    def try_write(conn: psycopg.Connection[Any], item: Any) -> bool:
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            conn.execute("UPDATE articles SET status = 'published'")
        attempted.append(item["slug"])
        conn.rollback()
        conn.read_only = True
        return real(conn, item)

    monkeypatch.setattr(guide, "gates_pass", try_write)
    guide.load_guide(
        ledger_dsn, web_public=tmp_path, target=tmp_path,
        runner=no_live,
    )  # fmt: skip
    assert attempted == [SLUG]
    row = db.execute("SELECT status::text FROM articles").fetchone()
    assert row == ("drafting",)


@pytest.fixture
def desk(ledger_dsn: str, db: Conn, tmp_path: Path) -> Iterator[TestClient]:
    deployer = Deployer(
        DeployConfig(dsn=ledger_dsn, web_public=tmp_path, target=tmp_path),
        spawn=lambda work: work(),
    )
    app = create_app(
        ledger_dsn,
        lambda: drafter(FakeAnthropic()),
        fleet=Fleet(ledger_dsn, tmp_path / "runs.jsonl", env={}),
        deployer=deployer,
        archive_root=tmp_path,
    )
    with TestClient(app, base_url=BASE_URL) as client:
        yield client


@pytest.mark.parametrize(
    "path", ["/", "/fleet", "/triage", "/triage/research", "/candidates", "/vault",
             "/publish", "/dossiers"],
)  # fmt: skip
def test_every_desk_page_has_the_guide_button(desk: TestClient, path: str) -> None:
    html = desk.get(path).text
    assert 'hx-get="/guide"' in html
    assert ">[GUIDE]<" in html
    assert 'id="guide-panel"' in html


def test_guide_route_shows_the_counts(desk: TestClient, db: Conn) -> None:
    seed(db)
    html = desk.get("/guide").text
    for title in (
        "[Where Stories Are]",
        "[What To Do Next]",
        "[How Publishing Works]",
        "[Desk Controls]",
    ):
        assert title in html
    assert 'data-stage="sign_ready">1<' in html
    assert 'data-stage="draft">0<' in html


def test_guide_has_no_write_route(desk: TestClient) -> None:
    assert desk.post("/guide").status_code == 405
    routes = [r for r in desk.app.routes if getattr(r, "path", "").startswith("/guide")]
    assert all(r.methods == {"GET"} for r in routes)  # type: ignore[attr-defined]


# --- House rules for the panel's text ----------------------------------------------


def visible_text() -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    text = re.sub(r"\{%.*?%\}|\{\{.*?\}\}", " ", text, flags=re.DOTALL)
    text = re.sub(r"<[^>]+>", " ", text)
    return text


def test_guide_text_has_no_model_names_paths_or_scores() -> None:
    text = visible_text().lower()
    for banned in (
        "llama", "qwen", "claude", "ollama", "sonnet", "gpt", "gemini", "prompt",
        "threshold", "score", ".py", ".json", ".html", "~/", "llm",
    ):  # fmt: skip
        assert banned not in text, banned
    assert not re.search(r"\d", text), "no numbers in the guide's fixed text"


def test_guide_text_uses_american_spelling() -> None:
    text = visible_text().lower()
    for british in (
        "behaviour",
        "colour",
        "organis",
        "recognis",
        "licence",
        "catalogue",
    ):
        assert british not in text, british


def test_guide_titles_are_bracketed() -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    headings = re.findall(r"<(h1|h2|dt)[^>]*>(.*?)</\1>", html)
    assert headings
    for _, title in headings:
        assert re.fullmatch(r"\[[^\[\]]+\]", title.strip()), title
    for label in guide.STAGE_LABELS.values():
        assert re.fullmatch(r"\[[^\[\]]+\]", label), label


def test_research_is_one_line_until_shown(desk: TestClient, db: Conn) -> None:
    db.execute(
        """
        INSERT INTO research_leads
            (lead_id, adapter_name, subject_domain, anomaly_score, failed_gate,
             failed_reason, public_question, paste_ready_prompt)
        VALUES (gen_random_uuid(), 'spec1', 'oregon', 1, 'authority',
                'secondary only', 'Who approved it?', 'Assess this.')
        """
    )
    html = desk.get("/guide").text
    assert "<b data-research-count>1</b> lead needs a primary source." in html
    assert 'hx-get="/guide?research=1"' in html and "[Show Research]" in html
    assert "Find a primary source: Who approved it?" not in html

    shown = desk.get("/guide?research=1").text
    assert "Find a primary source: Who approved it?" in shown
    assert "[Hide Research]" in shown


def test_no_research_line_when_nothing_needs_a_source(desk: TestClient) -> None:
    assert "[Show Research]" not in desk.get("/guide").text
