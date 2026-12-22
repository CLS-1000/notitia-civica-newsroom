"""[Add Story] and [Add Source]: a story the editor sources and approves by hand.

Runs the desk against the real PostgreSQL fixtures. Sources come from a mock
transport or an attached file, so nothing reaches the network.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from conftest import TEST_EDITOR, Conn
from fastapi.testclient import TestClient
from psycopg.rows import dict_row
from test_phase2_workstation import BASE_URL

from newsroom.penfield_desk import cockpit, editor_stories
from newsroom.penfield_desk.app import create_app
from spec1_bridge.spec1_importer import lead_id_for, parse_record

RECORD_URL = "https://www.justice.gov/opa/pr/settlement"
NEWS_URL = "https://news.example.com/story"
PAGE = (
    "<html><body><main><h1>Company Agrees To Settle</h1><p>The company agreed to pay "
    "$525 million to resolve claims about its Medicare enrollment forms, the "
    "department said.</p></main></body></html>"
)
FORM = {
    "question": "Who owned the company?",
    "reason": "Public money paid for its services.",
    "subject_domain": "science_health",
    "editor_name": TEST_EDITOR,
    "approved": "on",
    "url_1": RECORD_URL,
    "tier_1": "tier_1_primary",
}


def respond(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/blocked":
        return httpx.Response(403)
    if request.url.path == "/moved":
        return httpx.Response(302, headers={"location": NEWS_URL})
    if request.url.path == "/missing":
        body = "<html><body><main>Page not found</main></body></html>"
        return httpx.Response(200, html=body)
    return httpx.Response(200, html=PAGE)


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "evidence"


@pytest.fixture
def desk(
    ledger_dsn: str, db: Conn, root: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[TestClient]:
    real = editor_stories.register

    def offline(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(editor_stories, "register", offline)
    app = create_app(ledger_dsn, lambda: None, archive_root=root)
    with TestClient(app, base_url=BASE_URL) as client:
        yield client


def add(desk: TestClient, files: Any = None, **changes: str) -> httpx.Response:
    return desk.post(
        "/stories", data=FORM | changes, files=files, follow_redirects=False
    )


def lead(db: Conn, response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 303, response.text
    record_id = response.headers["location"].removeprefix("/stories/")
    with db.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT * FROM triage_records WHERE record_id = %s", (uuid.UUID(record_id),)
        ).fetchone()
    assert row is not None
    return row


def count(db: Conn, table: str) -> int:
    row = db.execute(
        psycopg.sql.SQL("SELECT count(*) FROM {}").format(psycopg.sql.Identifier(table))
    ).fetchone()
    assert row is not None
    return int(str(row[0]))


def refused(db: Conn, response: httpx.Response, words: str) -> None:
    """The form comes back with the reason, and the ledger is untouched."""
    assert response.status_code == 422
    assert words in response.text
    assert count(db, "triage_records") == 0
    assert count(db, "source_registry") == 0


def test_an_approved_story_becomes_a_lead_with_sealed_sources(
    desk: TestClient, db: Conn, root: Path
) -> None:
    row = lead(db, add(desk))

    assert row["adapter_name"] == "editor"
    assert row["analysis_tier"] == "rule_based"
    receipt = row["decomposition_receipt"]
    assert receipt["found_by"] == "the editor"
    assert receipt["added_by"] == TEST_EDITOR
    source = db.execute(
        "SELECT source_id, tier::text, raw_sha256, archive_path, verbatim_text "
        "FROM source_registry"
    ).fetchone()
    assert source is not None
    assert [source[0]] == row["source_ids"]
    assert source[1] == "tier_1_primary"
    assert "$525 million" in str(source[4])
    # The path is relative to the evidence root, so the vault can open it.
    blob = cockpit.resolve_blob(root, str(source[3]))
    assert blob.read_bytes() == PAGE.encode()


def test_the_story_can_be_drafted_but_nothing_is_drafted_or_published(
    desk: TestClient, db: Conn
) -> None:
    response = add(desk)
    row = lead(db, response)
    page = desk.get(response.headers["location"])
    assert page.status_code == 200
    assert "Who owned the company?" in page.text
    assert count(db, "articles") == 0

    draft = desk.post(f"/leads/{row['record_id']}/draft", follow_redirects=False)
    assert draft.headers["location"].startswith("/claude-steps/")


def test_in_automated_mode_approving_a_story_is_the_first_sign_off(
    desk: TestClient, db: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    started: list[Any] = []
    app: Any = desk.app
    monkeypatch.setattr(
        app.state.auto_desk, "start", lambda *story: started.append(story)
    )
    desk.post("/desk-mode", data={"mode": "automated"})
    row = lead(db, add(desk))

    assert started == [("lead", row["record_id"])]
    signed = db.execute("SELECT editor_name, state FROM desk_admissions").fetchall()
    assert signed == [("Desk Editor", "filling")]
    add(desk)
    assert len(started) == 1


def test_sending_the_form_twice_adds_one_story(desk: TestClient, db: Conn) -> None:
    first, second = add(desk), add(desk)
    assert first.headers["location"] == second.headers["location"]
    assert count(db, "triage_records") == 1
    assert count(db, "source_registry") == 1


@pytest.mark.parametrize(
    ("changes", "words"),
    [
        ({"approved": ""}, "Tick the approval box"),
        ({"editor_name": "Someone Else"}, "is not a desk editor"),
        ({"question": " "}, "Write the question"),
        ({"url_1": ""}, "List at least one source"),
        ({"url_1": "ftp://example.gov/x"}, "full web address"),
        ({"url_1": "not an address"}, "full web address"),
        ({"tier_1": "tier_9"}, "what kind of source"),
        ({"url_1": NEWS_URL, "tier_1": "tier_3_secondary"}, "at least one original"),
        ({"url_1": NEWS_URL}, "a government records site"),
        ({"url_1": NEWS_URL, "tier_1": "tier_2_institutional"}, "a government records"),
        (
            {"url_1": NEWS_URL, "tier_1": "tier_2_institutional", "note_1": "A lab"},
            "Without an original record",
        ),
        ({"url_1": "https://www.justice.gov/missing"}, "error notice"),
        ({"url_1": "https://www.justice.gov/moved"}, "that address led to"),
        ({"url_1": "https://www.justice.gov/blocked"}, "attach the file"),
    ],
)
def test_what_is_refused(
    desk: TestClient, db: Conn, changes: dict[str, str], words: str
) -> None:
    refused(db, add(desk, **changes), words)


def test_one_bad_source_adds_nothing(desk: TestClient, db: Conn) -> None:
    second = {"url_2": "https://www.justice.gov/blocked", "tier_2": "tier_1_primary"}
    refused(db, add(desk, **second), "Source 2")


def test_a_primary_source_off_government_sites_keeps_its_note(
    desk: TestClient, db: Conn
) -> None:
    note = "The court's own docket copy"
    row = lead(db, add(desk, url_1=NEWS_URL, note_1=note))
    metadata = row["decomposition_receipt"]["artifacts"][0]["metadata"]
    assert metadata["editor_note"] == note
    assert metadata["listed_by"] == TEST_EDITOR
    assert note in row["paste_ready_prompt"]


def test_a_saved_copy_is_sealed_and_marked_as_the_editors(
    desk: TestClient, db: Conn
) -> None:
    files = {"file_1": ("release.html", PAGE.encode(), "text/html")}
    row = lead(db, add(desk, files, url_1="https://www.justice.gov/blocked"))
    metadata = row["decomposition_receipt"]["artifacts"][0]["metadata"]
    assert metadata["custody"] == "file supplied by the editor"
    assert metadata["file_name"] == "release.html"


# --- Stories an engine found ----------------------------------------------------


def spec1_line(record_id: str = "rec-abc123", url: str = NEWS_URL) -> str:
    return json.dumps(
        {
            "record_id": record_id,
            "run_id": "run-1",
            "signal_url": url,
            "signal_source": "us_doj",
            "classification": "INVESTIGATE",
            "confidence": 0.6,
            "analysis_tier": "rule_based",
            "signal_excerpt": "Company agrees to settle.",
            "written_at": "2026-12-21T23:43:00+00:00",
            "public_question": "What did the company agree to?",
        }
    )


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "spec1_intelligence.jsonl"
    path.write_text("not json rec-abc123\n" + spec1_line() + "\n")
    monkeypatch.setenv("SPEC1_STORE_PATH", str(path))
    return path


def test_a_spec1_record_fills_the_form(desk: TestClient, store: Path) -> None:
    page = desk.get("/stories/new?spec1=rec-abc123")
    assert page.status_code == 200
    assert "What did the company agree to?" in page.text
    assert NEWS_URL in page.text
    assert 'name="spec1_id" value="rec-abc123"' in page.text


def test_a_spec1_story_stays_spec1s_with_the_editors_source(
    desk: TestClient, db: Conn, store: Path
) -> None:
    row = lead(db, add(desk, spec1_id="rec-abc123"))
    assert row["adapter_name"] == "spec1_importer"
    # The importer's own ID, so a later import doesn't add the story twice.
    assert str(row["record_id"]) == lead_id_for(parse_record(spec1_line()))
    receipt = row["decomposition_receipt"]
    assert receipt["found_by"] == "SPEC-1 (rec-abc123)"
    assert receipt["added_by"] == TEST_EDITOR
    assert receipt["origin"]["spec1_analysis_tier"] == "rule_based"
    assert row["anomaly_score"] != editor_stories.EDITOR_SCORE


def test_an_unknown_spec1_record_is_refused(
    desk: TestClient, db: Conn, store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert "has no record rec-zzz" in desk.get("/stories/new?spec1=rec-zzz").text
    refused(db, add(desk, spec1_id="rec-zzz"), "has no record rec-zzz")
    monkeypatch.delenv("SPEC1_STORE_PATH")
    refused(db, add(desk, spec1_id="rec-abc123"), "Set SPEC1_STORE_PATH")


def research_lead(db: Conn) -> str:
    lead_id = uuid.uuid4()
    receipt = {"artifacts": [{"source_id": "S-9", "origin_url": NEWS_URL}]}
    db.execute(
        """
        INSERT INTO research_leads
            (lead_id, adapter_name, subject_domain, anomaly_score, failed_gate,
             failed_reason, public_question, paste_ready_prompt, receipt)
        VALUES (%s, 'spec1_importer', 'spec1_osint', 61, 'authority',
                'no tier 1 or tier 2 source', 'Who owned it?', 'Assess.', %s)
        """,
        (lead_id, json.dumps(receipt)),
    )
    return str(lead_id)


def test_add_source_moves_a_research_lead_to_triage(desk: TestClient, db: Conn) -> None:
    lead_id = research_lead(db)
    assert f"/stories/new?research={lead_id}" in desk.get("/triage/research").text
    form = desk.get(f"/stories/new?research={lead_id}")
    assert "Who owned it?" in form.text and NEWS_URL in form.text

    row = lead(db, add(desk, research_id=lead_id))

    assert str(row["record_id"]) == lead_id
    assert row["adapter_name"] == "spec1_importer"
    assert row["subject_domain"] == "spec1_osint"
    assert row["decomposition_receipt"]["found_by"] == "SPEC-1"
    status = db.execute("SELECT status FROM research_leads").fetchone()
    assert status == ("promoted",)
    assert lead_id not in desk.get("/triage/research").text


def test_a_dismissed_or_unknown_research_lead_is_refused(
    desk: TestClient, db: Conn
) -> None:
    lead_id = research_lead(db)
    desk.post(f"/research/{lead_id}/dismiss")
    for value in (lead_id, str(uuid.uuid4()), "nonsense"):
        refused(db, add(desk, research_id=value), "no longer waiting")
