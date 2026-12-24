"""Manual and automated desk modes: two sign-offs, and the desk's work between.

The ledger is a throwaway clone database per test (conftest.py). Claude is a
stand-in, and the background worker runs at once, so nothing reaches the network.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_phase2_workstation import BASE_URL, DRAFT, ROLES, SOURCES, TEXTS, seed

from newsroom.penfield_desk import claude_plan, desk_mode, form_filler
from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.claude_drafter import (
    OUTPUT_SCHEMA,
    ClaudeDrafter,
    DraftError,
)
from newsroom.penfield_desk.claude_plan import ClaudePlanDrafter, automated_drafter
from newsroom.penfield_desk.deploy import DeployConfig, Deployer
from newsroom.penfield_desk.draft_fixer import FIX_PROMPT
from newsroom.penfield_desk.form_filler import parse_suggestions

EDITOR = "Desk Editor"
FORM: dict[str, Any] = {
    "source_roles": [{"source_id": key, "role": role} for key, role in ROLES.items()],
    "series": "cib",
    "stage": "developing",
    "jurisdiction": "or",
    "topics": ["budgets", "audits"],
    "private_person": False,
    "allegation_subjects": [],
}


class FakeClaude(ClaudeDrafter):
    """Answers the draft and the form, or fails either one."""

    def __init__(
        self,
        draft: Any = DRAFT,
        form: Any = FORM,
        during_form: Any = None,
        fixes: list[Any] | None = None,
        during_fix: Any = None,
    ) -> None:
        super().__init__()
        self.replies = {"draft": draft, "form": form}
        self.fixes = list(fixes or [])
        self.during_fix = during_fix
        self.messages: list[str] = []
        self.during_form = during_form
        self.asked: list[str] = []

    def ask(self, system: str, message: str, schema: dict[str, Any]) -> str:
        which = "draft" if schema == OUTPUT_SCHEMA else "form"
        if system == FIX_PROMPT:
            which = "fix"
        self.asked.append(which)
        self.messages.append(message)
        if which == "fix" and self.during_fix is not None:
            self.during_fix()
        if which == "form" and self.during_form is not None:
            self.during_form()
        reply = self.fixes.pop(0) if which == "fix" else self.replies[which]
        if isinstance(reply, Exception):
            raise reply
        return reply if isinstance(reply, str) else json.dumps(reply)


class Desk:
    def __init__(self, dsn: str, web: Path) -> None:
        self.claude: FakeClaude | None = FakeClaude()
        self.jobs: list[Any] = []
        self.hold = False
        self.framing = web / "src" / "data" / "presentation.json"
        self.app = create_app(
            dsn,
            lambda: None,
            deployer=Deployer(DeployConfig(dsn=dsn, web_public=web)),
            auto_drafter=lambda: self.claude,
            auto_submit=self.submit,
        )
        self.http = TestClient(self.app, base_url=BASE_URL)

    def submit(self, job: Any) -> None:
        if self.hold:
            self.jobs.append(job)
        else:
            job()

    def automated(self) -> None:
        assert self.http.post("/desk-mode", data={"mode": "automated"}).is_success

    def sign_in(self, record: str, editor: str = EDITOR) -> Any:
        return self.http.post(
            f"/leads/{record}/sign-in",
            data={"editor_name": editor},
            follow_redirects=False,
        )


@pytest.fixture
def desk(ledger_dsn: str, db: Conn, tmp_path: Path) -> Iterator[Desk]:
    yield Desk(ledger_dsn, tmp_path / "web")


@pytest.fixture
def record(db: Conn) -> str:
    """A lead with two sealed sources and no draft yet.

    S-1 is on a host the desk does not know, so its role is Claude's to suggest.
    S-2 is on a government host, so the desk sets its role itself.
    """
    db.execute(
        """
        INSERT INTO source_registry
            (source_id, url, domain, tier, raw_sha256, archive_path,
             verbatim_text, retrieved_at)
        VALUES ('S-1', 'https://example.org/x', 'example.org', 'tier_1_primary',
                %s, 'archive/x.blob', %s, now())
        """,
        (hashlib.sha256(TEXTS["S-1"].encode()).hexdigest(), TEXTS["S-1"]),
    )
    found = seed(db, slug="other")
    db.execute("UPDATE articles SET triage_record_id = NULL")
    return found


def draft_of(db: Conn, record: str) -> dict[str, Any] | None:
    with db.cursor(row_factory=psycopg.rows.dict_row) as cursor:
        return cursor.execute(
            "SELECT * FROM articles WHERE triage_record_id = %s", (record,)
        ).fetchone()


def admitted(db: Conn, record: str) -> dict[str, Any] | None:
    return desk_mode.admission(db, "lead", uuid.UUID(record))


# --- The switch ---------------------------------------------------------------


def test_the_desk_starts_in_manual_mode_and_works_as_before(
    desk: Desk, db: Conn, record: str
) -> None:
    assert desk_mode.current_mode(db) == "manual"
    page = desk.http.get(f"/triage/{record}").text
    assert "Promote to Desk" in page and "[Sign In Story]" not in page

    assert desk.sign_in(record).status_code == 409
    assert admitted(db, record) is None and draft_of(db, record) is None


def test_the_switch_changes_the_mode_and_back(desk: Desk, db: Conn) -> None:
    desk.automated()
    assert desk_mode.current_mode(db) == "automated"
    assert 'data-mode="automated"' in desk.http.get("/triage").text
    desk.http.post("/desk-mode", data={"mode": "manual"})
    assert desk_mode.current_mode(db) == "manual"
    assert desk.http.post("/desk-mode", data={"mode": "other"}).status_code == 422


def test_automated_mode_starts_nothing_without_a_sign_off(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.automated()
    page = desk.http.get(f"/triage/{record}").text
    assert "[Sign In Story]" in page and "Promote to Desk" not in page
    assert "[Review And Sign In]" in desk.http.get("/").text
    assert desk.claude is not None and desk.claude.asked == []
    assert draft_of(db, record) is None


# --- Between the sign-offs ------------------------------------------------------


def test_signing_in_drafts_the_story_and_fills_its_form(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.automated()
    assert desk.sign_in(record, " desk editor ").status_code == 303

    signed = admitted(db, record)
    assert signed is not None
    assert signed["editor_name"] == EDITOR and signed["state"] == "filled"
    draft = draft_of(db, record)
    assert draft is not None
    assert draft["headline"] == DRAFT["headline"]
    assert draft["source_roles"] == ROLES
    framing = json.loads(desk.framing.read_text())[draft["slug"]]
    assert framing["series"] == "cib" and framing["topics"] == ["budgets", "audits"]

    panel = desk.http.get("/desk-mode").text
    assert "[Waiting For Your Final Sign-Off]" in panel and "Checks pass." in panel
    page = desk.http.get(f"/?article={draft['slug']}").text
    assert "[First Sign-Off]" in page and "source roles" in page


def test_nothing_is_signed_or_ticked_for_the_editor(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None
    assert draft["status"] == "drafting" and draft["analysis_tier"] == "rule_based"
    assert not draft["human_approved"] and draft["editorial_proof_hash"] is None
    assert not draft["no_allegations_attested"]
    assert not draft["no_open_questions_confirmed"]
    page = desk.http.get(f"/?article={draft['slug']}").text
    for line in page.splitlines():
        if 'name="check__' in line:
            assert " checked>" not in line
    refused = desk.http.post(
        f"/articles/{draft['slug']}/sign",
        data={"body_markdown": draft["body_markdown"], "editor_name": EDITOR},
    )
    assert refused.status_code == 422


def test_what_the_editor_typed_while_claude_worked_is_kept(
    desk: Desk, db: Conn, record: str
) -> None:
    def type_a_role() -> None:
        db.execute(
            "UPDATE articles SET source_roles = %s WHERE triage_record_id = %s",
            (json.dumps({"S-1": "advocacy"}), record),
        )

    desk.claude = FakeClaude(during_form=type_a_role)
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None
    assert draft["source_roles"] == ROLES | {"S-1": "advocacy"}


def test_claude_cannot_change_a_role_the_host_settles(
    desk: Desk, db: Conn, record: str
) -> None:
    """Relabeling a government record could slip a draft past the role ceiling."""
    form = FORM | {
        "source_roles": [
            {"source_id": "S-1", "role": "industry"},
            {"source_id": "S-2", "role": "independent_expert"},
        ]
    }
    desk.claude = FakeClaude(form=form)
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None
    assert draft["source_roles"] == {"S-1": "industry", "S-2": "government_record"}


def test_a_story_signed_in_twice_is_drafted_once(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.automated()
    desk.sign_in(record)
    desk.sign_in(record)
    assert desk.claude is not None and desk.claude.asked == ["draft", "form"]


def test_a_candidate_page_offers_the_first_sign_off(desk: Desk) -> None:
    desk.automated()
    missing = desk.http.post(
        f"/candidates/{uuid.uuid4()}/sign-in", data={"editor_name": EDITOR}
    )
    assert missing.status_code == 404
    assert desk.http.get("/candidates").status_code == 200


# --- Ready to sign --------------------------------------------------------------

BAD_BODY = (
    'The director said "we will bring the program back" at a hearing. [S-1]\n\n'
    "County records list 14 closed sites."
)
BAD = DRAFT | {
    "headline": "Will the program return?",
    "body_markdown": BAD_BODY,
    "uncertainty_disclosures": [],
}


def test_the_desk_fixes_what_the_checks_catch(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.claude = FakeClaude(draft=BAD, fixes=[DRAFT])
    desk.automated()
    desk.sign_in(record)
    assert desk.claude.asked == ["draft", "fix", "form"]
    sent = json.loads(desk.claude.messages[1])
    assert "headline contains a question mark" in sent["problems"]
    assert len(sent["problems"]) == 4

    draft = draft_of(db, record)
    assert draft is not None
    assert draft["headline"] == DRAFT["headline"]
    assert draft["body_markdown"] == DRAFT["body_markdown"]
    assert draft["status"] == "drafting" and not draft["no_allegations_attested"]
    assert "Checks pass." in desk.http.get("/desk-mode").text
    page = desk.http.get(f"/?article={draft['slug']}").text
    assert "The desk reworded the draft to fix" in page
    # The first draft stays on record beside the fix.
    count = db.execute("SELECT count(*) FROM claude_step_replies").fetchone()
    assert count == (2,)


def test_a_clean_draft_is_not_sent_back(desk: Desk, db: Conn, record: str) -> None:
    desk.automated()
    desk.sign_in(record)
    assert desk.claude is not None and desk.claude.asked == ["draft", "form"]


def test_the_desk_stops_after_two_tries_and_leaves_the_draft(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.claude = FakeClaude(draft=BAD, fixes=[BAD, "not json", DRAFT])
    desk.automated()
    desk.sign_in(record)
    assert desk.claude.asked == ["draft", "fix", "fix", "form"]
    draft = draft_of(db, record)
    assert draft is not None and draft["body_markdown"] == BAD_BODY
    assert "A check still fails." in desk.http.get("/desk-mode").text


def test_a_failed_fix_still_fills_in_the_form(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.claude = FakeClaude(draft=BAD, fixes=[DraftError("over the limit")])
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None
    assert draft["body_markdown"] == BAD_BODY and draft["source_roles"] == ROLES


@pytest.mark.parametrize(
    "fix",
    [
        DRAFT,  # the accusation is gone
        DRAFT | {"body_markdown": "Records list theft at 14 sites. [S-2]"},
    ],
    ids=["drops the accusation", "drops a source"],
)
def test_a_fix_may_not_soften_the_story(
    desk: Desk, db: Conn, record: str, fix: dict[str, Any]
) -> None:
    body = "The Department reported theft. [S-1]\n\nRecords list 14 closed sites. [S-2]"
    bad = DRAFT | {"headline": "Was it theft?", "body_markdown": body}
    desk.claude = FakeClaude(draft=bad, fixes=[fix, fix])
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None and draft["body_markdown"] == body


def test_a_fix_never_replaces_what_the_editor_typed(
    desk: Desk, db: Conn, record: str
) -> None:
    def type_a_headline() -> None:
        db.execute(
            "UPDATE articles SET headline = 'Mine' WHERE triage_record_id = %s",
            (record,),
        )

    desk.claude = FakeClaude(draft=BAD, fixes=[DRAFT], during_fix=type_a_headline)
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None
    assert draft["headline"] == "Mine" and draft["body_markdown"] == BAD_BODY


def test_a_report_on_records_alone_becomes_a_fact_brief(
    desk: Desk, db: Conn, record: str
) -> None:
    form = FORM | {"source_roles": [{"source_id": "S-1", "role": "government_record"}]}
    desk.claude = FakeClaude(form=form)
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None and draft["badge_type"] == "FACT BRIEF"
    assert "Checks pass." in desk.http.get("/desk-mode").text
    assert "badge" in desk.http.get(f"/?article={draft['slug']}").text


def test_the_badge_stays_when_a_fact_brief_would_not_pass_either(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.claude = FakeClaude(form=FORM | {"source_roles": []})
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None and draft["badge_type"] == "ANALYSIS"
    assert "A check still fails." in desk.http.get("/desk-mode").text


# --- When the desk can't finish -----------------------------------------------------


def test_a_failed_draft_waits_with_the_reason_and_can_be_tried_again(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.claude = FakeClaude(draft=DraftError("Claude took too long to answer"))
    desk.automated()
    desk.sign_in(record)
    first = admitted(db, record)
    assert first is not None and first["state"] == "needs_you"
    page = desk.http.get(f"/stories/{record}").text
    assert "Claude took too long to answer" in page and "[Try Again]" in page
    assert "[Needs You]" in desk.http.get("/triage").text

    desk.claude = FakeClaude()
    desk.sign_in(record)
    again = admitted(db, record)
    assert again is not None and again["state"] == "filled"
    assert again["signed_in_at"] == first["signed_in_at"]
    assert draft_of(db, record) is not None


def test_no_claude_on_this_computer_sends_the_step_to_the_editor(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.claude = None
    desk.automated()
    desk.sign_in(record)
    page = desk.http.get(f"/stories/{record}").text
    assert "by hand" in page and "[Open Step]" in page


def test_a_failed_form_still_leaves_the_draft(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.claude = FakeClaude(form="not json")
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None and draft["source_roles"] == {"S-2": "government_record"}
    page = desk.http.get(f"/?article={draft['slug']}").text
    assert "the form is yours to fill in" in page


@pytest.mark.parametrize("editor", ["", "Somebody Else"])
def test_only_a_desk_editor_signs_a_story_in(
    desk: Desk, db: Conn, record: str, editor: str
) -> None:
    desk.automated()
    assert desk.sign_in(record, editor).status_code == 409
    assert admitted(db, record) is None


def test_a_story_with_a_missing_source_is_not_signed_in(
    desk: Desk, db: Conn, record: str
) -> None:
    db.execute(
        "UPDATE triage_records SET source_ids = ARRAY['S-1', 'S-99'] "
        "WHERE record_id = %s",
        (record,),
    )
    desk.automated()
    assert desk.sign_in(record).status_code == 409
    assert admitted(db, record) is None


def test_a_story_left_half_done_is_picked_up_on_the_next_start(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.hold = True
    desk.automated()
    desk.sign_in(record)
    assert "[Desk Is Filling In]" in desk.http.get("/desk-mode").text
    assert draft_of(db, record) is None

    desk.hold = False
    assert desk.app.state.auto_desk.resume() == 1
    assert draft_of(db, record) is not None


# --- The record -------------------------------------------------------------------


def test_the_first_sign_off_cannot_be_changed_or_deleted(
    desk: Desk, db: Conn, record: str
) -> None:
    desk.automated()
    desk.sign_in(record)
    for statement in (
        "UPDATE desk_admissions SET editor_name = 'Other'",
        "DELETE FROM desk_admissions",
        "TRUNCATE desk_admissions",
    ):
        with pytest.raises(psycopg.errors.RaiseException):
            db.execute(statement)


def test_without_the_migration_the_desk_is_manual(
    desk: Desk, db: Conn, record: str
) -> None:
    db.execute("DROP TABLE desk_admissions, desk_settings")
    assert "[Desk Mode]" not in desk.http.get("/triage").text
    assert "Promote to Desk" in desk.http.get(f"/triage/{record}").text
    assert desk.http.post("/desk-mode", data={"mode": "automated"}).status_code == 503
    assert desk.http.get("/").status_code == 200


# --- What a suggestion may do ---------------------------------------------------------


def test_suggestions_the_form_does_not_allow_are_dropped() -> None:
    reply = {
        "source_roles": [
            {"source_id": "S-1", "role": "official"},
            {"source_id": "S-9", "role": "official"},
            {"source_id": "S-2", "role": "king"},
        ],
        "series": "front-page",
        "stage": "developing",
        "jurisdiction": "../etc",
        "topics": ["Budgets", "bad topic!", "budgets"],
        "private_person": "yes",
        "allegation_subjects": ["Acme Corp", "Nobody Named"],
    }
    found = parse_suggestions(
        json.dumps(reply), ["S-1", "S-2"], "Acme Corp overbilled."
    )
    assert found == {
        "source_roles": {"S-1": "official"},
        "private_person": False,
        "allegation_subjects": ["Acme Corp"],
        "series": "",
        "stage": "developing",
        "jurisdiction": "",
        "topics": ["budgets"],
    }


def test_an_accused_subject_blocks_sign_off_until_the_editor_acts(
    desk: Desk, db: Conn, record: str
) -> None:
    named = DRAFT["body_markdown"].split()[1].strip(".,")
    desk.claude = FakeClaude(form=FORM | {"allegation_subjects": [named]})
    desk.automated()
    desk.sign_in(record)
    draft = draft_of(db, record)
    assert draft is not None and draft["allegation_subjects"] == [named]


# --- Claude through the editor's plan ---------------------------------------------------


def fake_claude(
    monkeypatch: pytest.MonkeyPatch, stdout: str, code: int = 0
) -> list[Any]:
    calls: list[Any] = []

    def run(command: list[str], **options: Any) -> Any:
        calls.append((command, options, os.listdir(options["cwd"])))
        return subprocess.CompletedProcess(command, code, stdout, "")

    monkeypatch.setattr(claude_plan, "claude_command", lambda: "/bin/claude")
    monkeypatch.setattr(claude_plan.subprocess, "run", run)
    return calls


def test_the_plan_call_can_only_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-real")
    reply = json.dumps({"is_error": False, "result": json.dumps(DRAFT)})
    calls = fake_claude(monkeypatch, reply)

    draft = ClaudePlanDrafter().draft("Assess this.", SOURCES)

    assert draft.headline == DRAFT["headline"]
    command, options, folder = calls[0]
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in command and folder == []
    assert "ANTHROPIC_API_KEY" not in options["env"]
    assert SOURCES[0].text not in " ".join(command)
    assert "Assess this." in options["input"]


@pytest.mark.parametrize(
    ("stdout", "code"),
    [
        (json.dumps({"is_error": True, "result": "Not logged in"}), 0),
        (json.dumps({"is_error": False, "result": "hello"}), 1),
        (json.dumps({"is_error": False, "result": ""}), 0),
        ("no json", 0),
    ],
)
def test_a_plan_call_that_failed_is_never_a_draft(
    monkeypatch: pytest.MonkeyPatch, stdout: str, code: int
) -> None:
    fake_claude(monkeypatch, stdout, code)
    with pytest.raises(DraftError):
        ClaudePlanDrafter().ask("s", "m", form_filler.FORM_SCHEMA)


def test_which_claude_automated_mode_uses(monkeypatch: pytest.MonkeyPatch) -> None:
    """The editor's plan first (rule of 2026-12-23), the API key only without it."""
    monkeypatch.setattr(claude_plan, "claude_command", lambda: None)
    assert automated_drafter() is None
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "x" * 40)
    assert type(automated_drafter()) is ClaudeDrafter
    monkeypatch.setattr(claude_plan, "claude_command", lambda: "/bin/claude")
    assert isinstance(automated_drafter(), ClaudePlanDrafter)  # the plan beats the key
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert isinstance(automated_drafter(), ClaudePlanDrafter)


def test_batch_agent_drafts_on_the_plan_for_both_kinds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(claude_plan, "claude_command", lambda: "/bin/claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "x" * 40)
    for kind in ("report", "editorial"):
        assert isinstance(claude_plan.drafter_for(kind), ClaudePlanDrafter)
    with pytest.raises(ValueError):
        claude_plan.drafter_for("poem")


def test_manual_draft_button_never_spends_the_key_when_the_plan_is_here(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-" + "x" * 40)
    monkeypatch.setattr(claude_plan, "claude_command", lambda: "/bin/claude")
    assert (
        claude_plan.manual_button_drafter() is None
    )  # the step page offers the membership
    monkeypatch.setattr(claude_plan, "claude_command", lambda: None)
    assert type(claude_plan.manual_button_drafter()) is ClaudeDrafter


def test_manual_mode_offers_the_membership_and_uses_it_only_when_asked(
    ledger_dsn: str, db: Conn, record: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = json.dumps({"is_error": False, "result": json.dumps(DRAFT)})
    calls = fake_claude(monkeypatch, reply)
    http = TestClient(create_app(ledger_dsn, lambda: None), base_url=BASE_URL)

    step = http.post(f"/leads/{record}/draft", follow_redirects=False).headers[
        "location"
    ]
    page = http.get(step).text
    assert "[Run With My Claude Membership]" in page and "[Copy Packet]" in page
    assert calls == []

    done = http.post(f"{step}/run", follow_redirects=False)
    assert done.headers["location"].startswith("/?article=")
    assert len(calls) == 1 and draft_of(db, record) is not None


def test_without_claude_code_the_step_is_by_hand_only(
    ledger_dsn: str, db: Conn, record: str
) -> None:
    http = TestClient(create_app(ledger_dsn, lambda: None), base_url=BASE_URL)
    step = http.post(f"/leads/{record}/draft", follow_redirects=False).headers[
        "location"
    ]
    assert "Membership]" not in http.get(step).text
    assert http.post(f"{step}/run").status_code == 409
