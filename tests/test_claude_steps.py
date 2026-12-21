"""The Claude step: by hand with no key, by itself with one, the same checks.

Every state of a step gets a test: no key, a good paste, each kind of bad paste,
an empty paste, a request that went out of date, a request too long to paste,
the automatic path and its failure, and the import of the old prompt folders.
The ledger is a throwaway clone database per test (conftest.py); nothing
reaches the network.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_phase2_workstation import (
    BASE_URL,
    DRAFT,
    FakeAnthropic,
    drafter,
    seed,
)

from newsroom.penfield_desk import claude_steps, lead_drafts, next_step
from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.claude_steps import ClaudeStepPending, check_reply
from newsroom.penfield_desk.manual_drafter import file_stem, render_prompt

EDITOR = "Desk Editor"


def lead(db: Conn) -> str:
    """A lead with two sealed sources and no draft yet."""
    record = seed(db, slug="other")
    db.execute("UPDATE articles SET triage_record_id = NULL")
    return record


def desk_app(ledger_dsn: str, factory: Any) -> TestClient:
    return TestClient(create_app(ledger_dsn, factory), base_url=BASE_URL)


@pytest.fixture
def by_hand(ledger_dsn: str, db: Conn) -> Iterator[TestClient]:
    """The desk with no key: every Claude step is the editor's."""
    with desk_app(ledger_dsn, lambda: None) as client:
        yield client


def open_step(client: TestClient, record: str) -> str:
    response = client.post(f"/leads/{record}/draft", follow_redirects=False)
    assert response.status_code == 303, response.text
    location = response.headers["location"]
    assert location.startswith("/claude-steps/")
    assert response.headers["HX-Redirect"] == location
    return location.removeprefix("/claude-steps/")


def paste(client: TestClient, step_id: str, reply: str, editor: str = EDITOR) -> Any:
    return client.post(
        f"/claude-steps/{step_id}/reply",
        data={"reply": reply, "editor_name": editor},
        follow_redirects=False,
    )


def state(db: Conn, step_id: str) -> str:
    row = db.execute(
        "SELECT state FROM claude_steps WHERE step_id = %s", (uuid.UUID(step_id),)
    ).fetchone()
    assert row is not None
    return str(row[0])


def articles(db: Conn) -> int:
    row = db.execute("SELECT count(*) FROM articles").fetchone()
    assert row is not None
    return int(row[0])


# --- No key -------------------------------------------------------------------------


def test_no_key_moves_the_lead_to_the_by_hand_step_instead_of_failing(
    by_hand: TestClient, db: Conn
) -> None:
    record = lead(db)
    before = articles(db)

    step_id = open_step(by_hand, record)

    assert state(db, step_id) == "by_hand"
    assert articles(db) == before
    page = by_hand.get(f"/claude-steps/{step_id}")
    assert page.status_code == 200
    for text in ("[Claude Step — By Hand]", "[Copy Packet]", "[Paste Reply]"):
        assert text in page.text
    assert 'data-next-step="by_hand"' in page.text
    # Clicking [Draft] again reuses the same step.
    assert open_step(by_hand, record) == step_id
    assert db.execute("SELECT count(*) FROM claude_steps").fetchone() == (1,)


def test_the_packet_is_the_exact_request_with_the_records_sources(
    by_hand: TestClient, db: Conn
) -> None:
    record = lead(db)
    step_id = open_step(by_hand, record)

    packet = by_hand.get(f"/claude-steps/{step_id}/packet").text

    fetched = lead_drafts.fetch_lead(db, uuid.UUID(record))
    assert fetched is not None
    sources = lead_drafts.lead_sources(db, list(fetched["source_ids"]))
    assert packet == render_prompt(fetched["paste_ready_prompt"], sources)
    assert '"source_id": "S-1"' in packet and '"source_id": "S-2"' in packet
    step = claude_steps.get_step(db, step_id)
    assert step is not None
    assert step.request_hash == file_stem(fetched["paste_ready_prompt"], sources)
    assert step.source_ids == ["S-1", "S-2"]


# --- Good paste -------------------------------------------------------------------------


def test_a_good_paste_creates_the_draft_right_away_and_records_the_editor(
    by_hand: TestClient, db: Conn
) -> None:
    record = lead(db)
    step_id = open_step(by_hand, record)

    response = paste(by_hand, step_id, json.dumps(DRAFT), editor=" desk editor ")

    assert response.status_code == 303
    slug = response.headers["location"].removeprefix("/?article=")
    row = db.execute(
        """
        SELECT status::text, analysis_tier::text, human_approved, triage_record_id,
               claude_step_id
        FROM articles WHERE slug = %s
        """,
        (slug,),
    ).fetchone()
    assert row is not None
    status, tier, approved, linked, step_link = row
    assert (status, tier, approved) == ("drafting", "rule_based", False)
    assert str(linked) == record and str(step_link) == step_id
    assert state(db, step_id) == "drafted"
    reply = db.execute(
        "SELECT ran_by, editor_name, passed, reply_text FROM claude_step_replies"
    ).fetchone()
    assert reply == ("by_hand", EDITOR, True, json.dumps(DRAFT))
    # The step page now just points at the draft.
    page = by_hand.get(f"/claude-steps/{step_id}").text
    assert f"/?article={slug}" in page and "[Paste Reply]" not in page


def test_a_paste_with_a_code_fence_and_words_around_it_is_read(
    by_hand: TestClient, db: Conn
) -> None:
    step_id = open_step(by_hand, lead(db))
    wrapped = f"Here is the draft:\n```json\n{json.dumps(DRAFT)}\n```\n"
    assert paste(by_hand, step_id, wrapped).status_code == 303
    assert state(db, step_id) == "drafted"


def test_a_paste_needs_a_known_editor(by_hand: TestClient, db: Conn) -> None:
    step_id = open_step(by_hand, lead(db))
    response = paste(by_hand, step_id, json.dumps(DRAFT), editor="Someone Else")
    assert response.status_code == 422
    assert state(db, step_id) == "by_hand"
    assert db.execute("SELECT count(*) FROM claude_step_replies").fetchone() == (0,)


# --- Bad pastes --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "box", "items"),
    [
        ("Sorry, I can't help with that.", "reply_unreadable", ()),
        ("[1, 2, 3]", "reply_unreadable", ()),
        (
            json.dumps({k: v for k, v in DRAFT.items() if k != "verified_claims"}),
            "reply_missing_fields",
            ("verified_claims",),
        ),
        (
            json.dumps(DRAFT | {"headline": ""}),
            "reply_missing_fields",
            ("headline",),
        ),
        (
            json.dumps(DRAFT | {"body_markdown": "A claim. [S-1] Another. [S-77]"}),
            "reply_other_sources",
            ("S-77",),
        ),
    ],
)
def test_a_bad_paste_shows_what_is_wrong_and_stays_put(
    by_hand: TestClient, db: Conn, reply: str, box: str, items: tuple[str, ...]
) -> None:
    step_id = open_step(by_hand, lead(db))
    before = articles(db)

    response = paste(by_hand, step_id, reply)

    assert response.status_code == 422
    assert f'data-next-step="{box}"' in response.text
    assert next_step.NEXT_STEPS[box].title in response.text
    for item in items:
        assert item in response.text
    assert "[Paste Reply]" in response.text  # still waiting for a good one
    assert state(db, step_id) == "reply_rejected"
    assert articles(db) == before
    kept = db.execute("SELECT passed, reply_text FROM claude_step_replies").fetchone()
    assert kept == (False, reply)
    # A good paste afterwards still drafts.
    assert paste(by_hand, step_id, json.dumps(DRAFT)).status_code == 303
    assert state(db, step_id) == "drafted"


def test_pasting_the_packet_back_is_caught(by_hand: TestClient, db: Conn) -> None:
    step_id = open_step(by_hand, lead(db))
    packet = by_hand.get(f"/claude-steps/{step_id}/packet").text

    response = paste(by_hand, step_id, packet)

    assert response.status_code == 422
    assert 'data-next-step="reply_unreadable"' in response.text
    problems = claude_steps.last_problems(db, claude_steps.get_step(db, step_id))  # type: ignore[arg-type]
    assert [p.kind for p in problems] == ["is_request"]


def test_an_empty_paste_is_refused_without_a_record(
    by_hand: TestClient, db: Conn
) -> None:
    step_id = open_step(by_hand, lead(db))
    response = paste(by_hand, step_id, "   ")
    assert response.status_code == 422
    assert "Paste Claude's reply first." in response.text
    assert db.execute("SELECT count(*) FROM claude_step_replies").fetchone() == (0,)
    assert state(db, step_id) == "by_hand"


def test_check_reply_reports_every_missing_field() -> None:
    checked = check_reply(json.dumps({"headline": "Only this"}), ["S-1"])
    assert not checked.passed
    (problem,) = checked.problems
    assert problem.kind == "missing_fields"
    assert set(problem.items) == {
        "deck",
        "body_markdown",
        "verified_claims",
        "uncertainty_disclosures",
    }


# --- Out of date and too long --------------------------------------------------------


def test_a_changed_record_makes_the_old_request_out_of_date(
    by_hand: TestClient, db: Conn
) -> None:
    record = lead(db)
    old = open_step(by_hand, record)
    db.execute(
        "UPDATE triage_records SET paste_ready_prompt = 'Assess this again.' "
        "WHERE record_id = %s",
        (uuid.UUID(record),),
    )

    new = open_step(by_hand, record)

    assert new != old
    assert state(db, old) == "out_of_date"
    assert state(db, new) == "by_hand"
    page = by_hand.get(f"/claude-steps/{old}").text
    assert 'data-next-step="out_of_date"' in page
    assert f"/claude-steps/{new}" in page
    refused = paste(by_hand, old, json.dumps(DRAFT))
    assert refused.status_code == 409
    assert db.execute("SELECT count(*) FROM claude_step_replies").fetchone() == (0,)


def test_a_paste_for_a_request_that_changed_meanwhile_is_kept_but_not_used(
    by_hand: TestClient, db: Conn
) -> None:
    record = lead(db)
    step_id = open_step(by_hand, record)
    db.execute(
        "UPDATE triage_records SET paste_ready_prompt = 'Changed.' WHERE record_id = %s",
        (uuid.UUID(record),),
    )
    before = articles(db)

    response = paste(by_hand, step_id, json.dumps(DRAFT))

    assert response.status_code == 422
    assert state(db, step_id) == "out_of_date"
    assert articles(db) == before
    assert db.execute("SELECT count(*) FROM claude_step_replies").fetchone() == (1,)


def test_a_request_too_long_to_paste_says_so(
    by_hand: TestClient, db: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claude_steps, "PASTE_LIMIT", 10)
    step_id = open_step(by_hand, lead(db))
    page = by_hand.get(f"/claude-steps/{step_id}").text
    assert 'data-next-step="too_long"' in page


# --- With a key ---------------------------------------------------------------------------


def test_with_a_key_the_same_step_runs_by_itself(ledger_dsn: str, db: Conn) -> None:
    record = lead(db)
    fake = FakeAnthropic()
    with desk_app(ledger_dsn, lambda: drafter(fake)) as client:
        response = client.post(f"/leads/{record}/draft", follow_redirects=False)

    assert response.status_code == 303
    slug = response.headers["location"].removeprefix("/?article=")
    assert len(fake.calls) == 1
    row = db.execute(
        "SELECT ran_by, editor_name, passed FROM claude_step_replies"
    ).fetchone()
    assert row == ("automatic", None, True)
    step = db.execute("SELECT step_id::text, state FROM claude_steps").fetchone()
    assert step is not None and step[1] == "drafted"
    linked = db.execute(
        "SELECT claude_step_id::text FROM articles WHERE slug = %s", (slug,)
    ).fetchone()
    assert linked == (step[0],)


def test_a_key_set_later_runs_a_waiting_step_with_the_same_checks(
    ledger_dsn: str, db: Conn
) -> None:
    record = lead(db)
    with desk_app(ledger_dsn, lambda: None) as client:
        step_id = open_step(client, record)
        assert "[Run By Itself]" not in client.get(f"/claude-steps/{step_id}").text

    bad = FakeAnthropic(DRAFT | {"body_markdown": "Claim. [S-5]"})
    with desk_app(ledger_dsn, lambda: drafter(bad)) as client:
        assert "[Run By Itself]" in client.get(f"/claude-steps/{step_id}").text
        rejected = client.post(f"/claude-steps/{step_id}/run", follow_redirects=False)
        assert rejected.headers["location"] == f"/claude-steps/{step_id}"
    assert state(db, step_id) == "reply_rejected"

    good = FakeAnthropic()
    with desk_app(ledger_dsn, lambda: drafter(good)) as client:
        response = client.post(f"/leads/{record}/draft", follow_redirects=False)
    assert response.headers["location"].startswith("/?article=")
    assert state(db, step_id) == "drafted"
    ran = db.execute(
        "SELECT ran_by, passed FROM claude_step_replies ORDER BY received_at"
    ).fetchall()
    assert ran == [("automatic", False), ("automatic", True)]


def test_an_automatic_failure_falls_back_to_the_by_hand_step(
    ledger_dsn: str, db: Conn
) -> None:
    import anthropic
    import httpx as httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    down = FakeAnthropic(error=anthropic.APIConnectionError(request=request))
    record = lead(db)
    with desk_app(ledger_dsn, lambda: drafter(down)) as client:
        step_id = open_step(client, record)
        page = client.get(f"/claude-steps/{step_id}").text
        assert 'data-next-step="automatic_failed"' in page
        assert "could not reach" in page
        # The editor can still do it by hand, with the same checks.
        assert paste(client, step_id, json.dumps(DRAFT)).status_code == 303
    assert state(db, step_id) == "drafted"


def test_the_run_button_needs_a_key(by_hand: TestClient, db: Conn) -> None:
    step_id = open_step(by_hand, lead(db))
    assert by_hand.post(f"/claude-steps/{step_id}/run").status_code == 409


# --- The ledger keeps every reply ---------------------------------------------------------


def test_replies_are_never_changed_or_deleted_and_steps_are_kept(
    by_hand: TestClient, db: Conn
) -> None:
    step_id = open_step(by_hand, lead(db))
    paste(by_hand, step_id, "not a reply")
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("UPDATE claude_step_replies SET passed = true")
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("DELETE FROM claude_step_replies")
    with pytest.raises(psycopg.errors.RaiseException):
        db.execute("DELETE FROM claude_steps")


def test_a_by_hand_reply_must_name_the_editor(by_hand: TestClient, db: Conn) -> None:
    step_id = open_step(by_hand, lead(db))
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            """
            INSERT INTO claude_step_replies (step_id, ran_by, reply_text, passed)
            VALUES (%s, 'by_hand', '{}', false)
            """,
            (uuid.UUID(step_id),),
        )


# --- [Next Step] on records and in the guide ------------------------------------------------


def test_the_lead_shows_its_next_step_before_and_after_drafting(
    by_hand: TestClient, db: Conn
) -> None:
    record = lead(db)
    assert 'data-next-step="ready_to_draft"' in by_hand.get(f"/triage/{record}").text
    step_id = open_step(by_hand, record)
    detail = by_hand.get(f"/triage/{record}").text
    assert 'data-next-step="by_hand"' in detail
    assert f"/claude-steps/{step_id}" in detail


def test_a_lead_with_a_missing_source_says_so(by_hand: TestClient, db: Conn) -> None:
    record = lead(db)
    db.execute(
        "UPDATE triage_records SET source_ids = ARRAY['S-1', 'S-404'] "
        "WHERE record_id = %s",
        (uuid.UUID(record),),
    )
    assert 'data-next-step="source_missing"' in by_hand.get(f"/triage/{record}").text


def test_the_draft_page_shows_its_next_step(by_hand: TestClient, db: Conn) -> None:
    seed(db)
    page = by_hand.get("/?article=budget-shortfall").text
    assert 'data-next-step="sign_ready"' in page
    assert "Signing locks it in the ledger. It goes live on the next deploy." in page


def test_the_guide_lists_waiting_steps_with_the_same_text(
    by_hand: TestClient, db: Conn
) -> None:
    step_id = open_step(by_hand, lead(db))
    paste(by_hand, step_id, json.dumps(DRAFT | {"body_markdown": "X. [S-77]"}))

    panel = by_hand.get("/guide").text
    page = by_hand.get(f"/claude-steps/{step_id}").text

    box = next_step.NEXT_STEPS["reply_other_sources"]
    assert "[Claude Step]" in panel and f"/claude-steps/{step_id}" in panel
    for text in (box.title, box.what_happened, box.what_you_do, box.then):
        assert text.replace("'", "&#39;") in panel
        assert text.replace("'", "&#39;") in page
    assert "S-77" in panel
    waiting = by_hand.get("/claude-steps").text
    assert f"/claude-steps/{step_id}" in waiting


def test_a_drafted_step_leaves_the_guide(by_hand: TestClient, db: Conn) -> None:
    step_id = open_step(by_hand, lead(db))
    paste(by_hand, step_id, json.dumps(DRAFT))
    assert f"/claude-steps/{step_id}" not in by_hand.get("/guide").text


def box_text() -> str:
    return " ".join(next_step.all_text())


def test_next_step_text_follows_the_house_rules() -> None:
    text = box_text().lower()
    for banned in (
        "sonnet", "opus", "haiku", "fable", "llama", "qwen", "gpt", "gemini",
        "ollama", "llm", "prompt", "threshold", "score", ".py", ".json", ".md",
        "~/", "data/",
    ):  # fmt: skip
        assert banned not in text, banned
    assert not re.search(r"\d", text), "no numbers in the box text"
    for british in ("behaviour", "colour", "organis", "recognis", "licence", "cancell"):
        assert british not in text, british
    for box in next_step.NEXT_STEPS.values():
        assert re.fullmatch(r"\[[^\[\]]+\]", box.title), box.title


def test_the_sign_ready_box_uses_the_agreed_text() -> None:
    box = next_step.NEXT_STEPS["sign_ready"]
    assert (
        box.then == "Signing locks it in the ledger. It goes live on the next deploy."
    )


def test_every_story_stage_has_a_box() -> None:
    for stage, reason in (
        ("draft", "rule_based"),
        ("draft", "on_hold"),
        ("sign_ready", "unsigned"),
        ("signed", None),
        ("exported", None),
        ("signed", "sync_failed"),
        ("live", None),
    ):
        assert next_step.for_story(stage, reason).state in next_step.NEXT_STEPS
    assert next_step.for_story("draft", "rule_based", reply_pending=True).state == (
        "waiting_on_reply"
    )


# --- Without migration 014 ------------------------------------------------------------------


def drop_step_tables(db: Conn) -> None:
    db.execute("ALTER TABLE articles DROP COLUMN claude_step_id")
    db.execute("DROP TABLE claude_step_replies, claude_steps")


def test_without_the_migration_no_key_is_a_clear_refusal(
    by_hand: TestClient, db: Conn
) -> None:
    record = lead(db)
    drop_step_tables(db)
    response = by_hand.post(f"/leads/{record}/draft")
    assert response.status_code == 503
    assert "isn't set up" in response.text
    assert by_hand.get("/guide").status_code == 200


def test_without_the_migration_a_key_still_drafts(ledger_dsn: str, db: Conn) -> None:
    record = lead(db)
    drop_step_tables(db)
    with desk_app(ledger_dsn, lambda: drafter(FakeAnthropic())) as client:
        response = client.post(f"/leads/{record}/draft", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/?article=")


# --- Import of the old prompt folders ----------------------------------------------------------


def old_prompt(db: Conn, record: str, folder: Path) -> str:
    """Write the prompt file the old hand mode would have written."""
    fetched = lead_drafts.fetch_lead(db, uuid.UUID(record))
    assert fetched is not None
    sources = lead_drafts.lead_sources(db, list(fetched["source_ids"]))
    stem = file_stem(fetched["paste_ready_prompt"], sources)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{stem}.prompt.md").write_text(
        render_prompt(fetched["paste_ready_prompt"], sources)
    )
    return stem


def test_import_dry_run_reports_and_writes_nothing(db: Conn, tmp_path: Path) -> None:
    record = lead(db)
    main, other = tmp_path / "main", tmp_path / "other"
    stem = old_prompt(db, record, main)
    old_prompt(db, record, other)  # the same request in both folders
    (main / f"{stem}.reply.json").write_text(json.dumps(DRAFT))
    (main / "abcdef123456.prompt.md").write_text("A request for a lead that is gone.")

    report = claude_steps.import_folders(
        db, [main, other], apply=False, presentation_path=tmp_path / "p.json"
    )

    assert report.steps == [f"{main}/{stem}.prompt.md"]
    assert report.replies == [f"{main}/{stem}.prompt.md"]
    assert report.duplicates == [f"{other}/{stem}.prompt.md"]
    assert report.unmatched == [f"{main}/abcdef123456.prompt.md"]
    assert report.drafted == {} and report.rejected == {}
    assert db.execute("SELECT count(*) FROM claude_steps").fetchone() == (0,)


def test_import_brings_waiting_prompts_and_good_replies_in(
    db: Conn, tmp_path: Path
) -> None:
    waiting_record = lead(db)
    replied = seed(db, slug="second", headline="Second story")
    db.execute("UPDATE articles SET triage_record_id = NULL WHERE slug = 'second'")
    db.execute(
        "UPDATE triage_records SET paste_ready_prompt = 'Second.' WHERE record_id = %s",
        (uuid.UUID(replied),),
    )
    bad_record = seed(db, slug="third")
    db.execute("UPDATE articles SET triage_record_id = NULL WHERE slug = 'third'")
    db.execute(
        "UPDATE triage_records SET paste_ready_prompt = 'Third.' WHERE record_id = %s",
        (uuid.UUID(bad_record),),
    )
    folder = tmp_path / "manual_drafts"
    old_prompt(db, waiting_record, folder)
    good = old_prompt(db, replied, folder)
    bad = old_prompt(db, bad_record, folder)
    (folder / f"{good}.reply.json").write_text(json.dumps(DRAFT))
    (folder / f"{bad}.reply.json").write_text("Triage lead:\n...\nSources:\n[...]")
    before = articles(db)

    report = claude_steps.import_folders(
        db, [folder], apply=True, presentation_path=tmp_path / "p.json"
    )

    assert len(report.steps) == 3
    assert list(report.drafted) == [f"{folder}/{good}.prompt.md"]
    assert report.rejected == {f"{folder}/{bad}.prompt.md": "is_request"}
    assert articles(db) == before + 1
    states = dict(
        db.execute("SELECT target_id::text, state FROM claude_steps").fetchall()
    )
    assert states == {
        waiting_record: "by_hand",
        replied: "drafted",
        bad_record: "reply_rejected",
    }
    ran_by = db.execute("SELECT DISTINCT ran_by FROM claude_step_replies").fetchall()
    assert ran_by == [("imported",)]
    # Running it again adds nothing.
    again = claude_steps.import_folders(
        db, [folder], apply=True, presentation_path=tmp_path / "p.json"
    )
    assert again.already_drafted == [f"{folder}/{good}.prompt.md"]
    assert db.execute("SELECT count(*) FROM claude_steps").fetchone() == (3,)


def test_import_command_dry_run_is_read_only(
    ledger_dsn: str, db: Conn, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old_prompt(db, lead(db), tmp_path / "manual_drafts")
    code = claude_steps.main(
        ["import", str(tmp_path / "manual_drafts"), "--dsn", ledger_dsn]
    )
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["steps"] == 1 and out["applied"] is False
    assert db.execute("SELECT count(*) FROM claude_steps").fetchone() == (0,)


def test_step_drafter_without_sources_is_a_draft_error(db: Conn) -> None:
    step_drafter = claude_steps.StepDrafter(
        db, origin="lead", target_id=str(uuid.uuid4())
    )
    with pytest.raises(claude_steps.DraftError, match="at least one source"):
        step_drafter.draft("Assess this.", [])
    assert issubclass(ClaudeStepPending, claude_steps.DraftError)


def test_steps_and_replies_refuse_truncate(db: Conn) -> None:
    for table in ("claude_step_replies", "claude_steps"):
        with pytest.raises(psycopg.errors.RaiseException):
            db.execute(f"TRUNCATE {table} CASCADE".encode())


def test_a_step_for_a_record_drafted_another_way_leaves_the_queue(
    by_hand: TestClient, db: Conn, tmp_path: Path
) -> None:
    record = lead(db)
    step_id = open_step(by_hand, record)
    db.execute(
        "UPDATE articles SET triage_record_id = %s WHERE slug = 'other'",
        (uuid.UUID(record),),
    )

    assert claude_steps.draft_lead(db, uuid.UUID(record)) == "other"

    assert state(db, step_id) == "out_of_date"
    assert f"/claude-steps/{step_id}" not in by_hand.get("/guide").text
