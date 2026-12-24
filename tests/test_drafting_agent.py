"""The drafting agent: report and editorial drafts from leads, in batches.

It runs against the real PostgreSQL fixtures in conftest.py. The automatic
drafter is a fake that returns a fixed reply; with none, every step waits for the
editor in the ledger's claude_steps, so nothing reaches the network.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from conftest import Conn

from newsroom.harlan_eternity.signoff import (
    REQUIRED_CHECKS,
    SignOffError,
    sign_and_promote_article,
)
from newsroom.penfield_desk import claude_steps, drafting_agent, lead_drafts
from newsroom.penfield_desk.app import BADGES
from newsroom.penfield_desk.claude_drafter import (
    EDITORIAL_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    ClaudeDrafter,
    DraftError,
    DraftResult,
    DraftSource,
    build_user_message,
)
from newsroom.penfield_desk.claude_steps import ClaudeStepPending
from newsroom.penfield_desk.manual_drafter import request_id

TEXTS = {
    "S-1": "The agency reported 14 closed sites in June.",
    "S-2": "The board voted 5 to 2 to delay the audit.",
}
REPORT = {
    "headline": "Agency reports 14 closed sites",
    "deck": "A count from the agency's June report.",
    "body_markdown": (
        "The agency reported 14 closed sites in June. [S-1]\n\n"
        "The board voted 5 to 2 to delay the audit. [S-2]"
    ),
    "verified_claims": [{"claim": "14 closed sites", "source_ids": ["S-1"]}],
    "uncertainty_disclosures": ["The report does not say why the sites closed."],
}
EDITORIAL = {
    "headline": "The board should finish the audit before the next vote",
    "deck": "Fourteen sites closed; the audit that would explain why is on hold.",
    "body_markdown": (
        "The agency reported 14 closed sites in June. [S-1]\n\n"
        "We think the board should finish the audit before it votes again. [S-2]\n\n"
        "Steelman: The board voted 5 to 2 to delay the audit, and a later audit "
        "could cover a full year. [S-2]"
    ),
    "verified_claims": [{"claim": "14 closed sites", "source_ids": ["S-1"]}],
    "uncertainty_disclosures": ["The records do not give the board's reasons."],
}
NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


class FakeDrafter(ClaudeDrafter):
    """Returns a fixed reply and records what it was asked."""

    def __init__(self, payload: dict[str, Any], system_prompt: str) -> None:
        super().__init__(system_prompt=system_prompt)
        self.payload = payload
        self.calls: list[tuple[str, list[DraftSource]]] = []

    def complete(self, lead_prompt: str, sources: list[DraftSource]) -> str:
        self.calls.append((lead_prompt, sources))
        return json.dumps(self.payload)

    def draft(self, lead_prompt: str, sources: list[DraftSource]) -> DraftResult:
        return DraftResult.model_validate_json(self.complete(lead_prompt, sources))


class Fakes:
    def __init__(self) -> None:
        self.made: dict[str, FakeDrafter] = {}

    def __call__(self, kind: str) -> ClaudeDrafter:
        payload, prompt = (
            (REPORT, SYSTEM_PROMPT)
            if kind == "report"
            else (EDITORIAL, EDITORIAL_SYSTEM_PROMPT)
        )
        self.made[kind] = FakeDrafter(payload, prompt)
        return self.made[kind]


def seed_sources(conn: Conn) -> None:
    for source_id, text in TEXTS.items():
        conn.execute(
            """
            INSERT INTO source_registry
                (source_id, url, domain, tier, raw_sha256, archive_path,
                 verbatim_text, retrieved_at)
            VALUES (%s, 'https://example.gov/x', 'example.gov', 'tier_1_primary',
                    %s, 'archive/x.blob', %s, now())
            ON CONFLICT DO NOTHING
            """,
            (source_id, hashlib.sha256(text.encode()).hexdigest(), text),
        )


def add_lead(conn: Conn, score: float = 75, prompt: str = "Assess this.") -> str:
    seed_sources(conn)
    record_id = uuid.uuid4()
    conn.execute(
        """
        INSERT INTO triage_records
            (record_id, adapter_name, subject_domain, anomaly_score,
             paste_ready_prompt, source_ids, public_question)
        VALUES (%s, 'ubik_oregon', 'oregon_legislature', %s, %s,
                ARRAY['S-1', 'S-2'], 'Why did 14 sites close?')
        """,
        (record_id, score, prompt),
    )
    return str(record_id)


def run(conn: Conn, tmp_path: Path, drafter: Any = None, **kwargs: Any) -> Any:
    return drafting_agent.run(
        conn,
        drafter_for=drafter or Fakes(),
        presentation_path=tmp_path / "presentation.json",
        **kwargs,
    )


def article(conn: Conn, slug: str) -> tuple[Any, ...]:
    row = conn.execute(
        """
        SELECT status::text, analysis_tier::text, human_approved, badge_type,
               headline, triage_record_id, source_ids, public_question
        FROM articles WHERE slug = %s
        """,
        (slug,),
    ).fetchone()
    assert row is not None
    return row


# --- Reports ----------------------------------------------------------------------


def test_reports_come_from_the_highest_scored_undrafted_leads(
    db: Conn, tmp_path: Path
) -> None:
    low = add_lead(db, score=40, prompt="Low.")
    high = add_lead(db, score=90, prompt="High.")
    fakes = Fakes()

    outcomes = run(db, tmp_path, fakes, limit=1)

    assert [(o.status, o.job.target) for o in outcomes] == [("drafted", high)]
    assert fakes.made["report"].calls[0][0] == "High."
    status, tier, approved, badge, headline, record, sources, question = article(
        db, outcomes[0].slug
    )
    assert (status, tier, approved) == ("drafting", "rule_based", False)
    # Both sources are primary records, so the badge is settled for the editor.
    assert (badge, headline) == ("FACT BRIEF", REPORT["headline"])
    assert str(record) == high and sources == ["S-1", "S-2"]
    assert question == "Why did 14 sites close?"
    assert lead_drafts.existing_report(db, uuid.UUID(low)) is None


def test_a_lead_with_a_report_is_not_drafted_again(db: Conn, tmp_path: Path) -> None:
    add_lead(db)
    first = run(db, tmp_path)
    assert [o.status for o in first] == ["drafted"]
    assert run(db, tmp_path) == []
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (1,)


def test_report_slug_matches_the_desk_draft_button(db: Conn, tmp_path: Path) -> None:
    record = add_lead(db)
    (outcome,) = run(db, tmp_path)
    digest = hashlib.sha256(record.encode()).hexdigest()[:8]
    assert outcome.slug == f"agency-reports-14-closed-sites-{digest}"


def test_leads_below_min_score_and_without_sources_are_left(
    db: Conn, tmp_path: Path
) -> None:
    add_lead(db, score=10)
    db.execute(
        """
        INSERT INTO triage_records
            (adapter_name, subject_domain, anomaly_score, paste_ready_prompt)
        VALUES ('ubik_oregon', 'oregon_legislature', 99, 'No sources.')
        """
    )
    assert run(db, tmp_path, min_score=50) == []


def test_dry_run_drafts_nothing(db: Conn, tmp_path: Path) -> None:
    add_lead(db)
    fakes = Fakes()
    outcomes = run(db, tmp_path, fakes, kinds=("report", "editorial"), dry_run=True)
    assert [(o.status, o.job.kind) for o in outcomes] == [
        ("planned", "report"),
        ("planned", "editorial"),
    ]
    assert fakes.made == {}
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)


def test_a_rejected_reply_writes_nothing_and_the_batch_goes_on(
    db: Conn, tmp_path: Path
) -> None:
    add_lead(db, score=90)
    add_lead(db, score=50)

    class CitesOtherFirst(FakeDrafter):
        def complete(self, lead_prompt: str, sources: list[DraftSource]) -> str:
            if not self.calls:
                self.calls.append((lead_prompt, sources))
                return json.dumps(REPORT | {"body_markdown": "Claim. [S-9]"})
            return super().complete(lead_prompt, sources)

    def flaky(kind: str) -> ClaudeDrafter:
        return CitesOtherFirst(REPORT, SYSTEM_PROMPT)

    outcomes = run(db, tmp_path, flaky)
    assert [o.status for o in outcomes] == ["waiting", "drafted"]
    assert outcomes[0].detail.startswith("/claude-steps/")
    step = claude_steps.get_step(db, outcomes[0].stem)
    assert step is not None and step.state == "reply_rejected"
    (problem,) = claude_steps.last_problems(db, step)
    assert (problem.kind, problem.items) == ("other_sources", ("S-9",))
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (1,)


def test_an_automatic_failure_waits_by_hand(db: Conn, tmp_path: Path) -> None:
    add_lead(db)

    class Down(FakeDrafter):
        def complete(self, lead_prompt: str, sources: list[DraftSource]) -> str:
            raise DraftError("could not reach the Anthropic API")

    (outcome,) = run(db, tmp_path, lambda kind: Down(REPORT, SYSTEM_PROMPT))
    assert outcome.status == "waiting"
    step = claude_steps.get_step(db, outcome.stem)
    assert step is not None and step.state == "automatic_failed"
    assert "could not reach" in step.state_detail
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)


# --- Editorials -------------------------------------------------------------------


def test_editorial_is_labeled_unlinked_and_written_with_the_editorial_prompt(
    db: Conn, tmp_path: Path
) -> None:
    record = add_lead(db)
    fakes = Fakes()

    (outcome,) = run(db, tmp_path, fakes, kinds=("editorial",))

    assert outcome.status == "drafted"
    assert fakes.made["editorial"].system_prompt == EDITORIAL_SYSTEM_PROMPT
    status, tier, approved, badge, headline, linked, _, question = article(
        db, outcome.slug
    )
    assert (status, tier, approved) == ("drafting", "rule_based", False)
    assert badge == "EDITORIAL"
    assert headline == f"Editorial: {EDITORIAL['headline']}"
    assert linked is None  # the lead's one report link stays free
    assert question == "Why did 14 sites close?"
    assert outcome.slug.endswith(lead_drafts.editorial_tag(record))
    assert outcome.slug.startswith("editorial-the-board-should")


def test_editorial_is_not_drafted_twice(db: Conn, tmp_path: Path) -> None:
    add_lead(db)
    run(db, tmp_path, kinds=("editorial",))
    assert run(db, tmp_path, kinds=("editorial",)) == []
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (1,)


def test_both_kinds_give_a_lead_one_report_and_one_editorial(
    db: Conn, tmp_path: Path
) -> None:
    record = add_lead(db)
    outcomes = run(db, tmp_path, kinds=("report", "editorial"))
    assert sorted(o.job.kind for o in outcomes if o.status == "drafted") == [
        "editorial",
        "report",
    ]
    linked = db.execute(
        "SELECT count(*) FROM articles WHERE triage_record_id = %s", (record,)
    ).fetchone()
    assert linked == (1,)


def test_label_is_not_doubled() -> None:
    assert (
        lead_drafts.labeled_headline("Editorial: Finish it") == "Editorial: Finish it"
    )
    assert lead_drafts.labeled_headline(" Finish it ") == "Editorial: Finish it"


def test_desk_offers_the_editorial_badge() -> None:
    assert "EDITORIAL" in BADGES


def sign(conn: Conn, slug: str, body: str) -> dict[str, Any]:
    conn.execute(
        "UPDATE articles SET source_roles = %s WHERE slug = %s",
        (json.dumps({"S-1": "government_record", "S-2": "government_record"}), slug),
    )
    return sign_and_promote_article(
        slug,
        body,
        ["S-1", "S-2"],
        "Desk Editor",
        dict.fromkeys(REQUIRED_CHECKS, True),
        conn=conn,
        clock=lambda: NOW,
        no_allegations_attested=True,
    )


def test_agent_editorial_can_clear_sign_off_only_through_the_editor(
    db: Conn, tmp_path: Path
) -> None:
    add_lead(db)
    (outcome,) = run(db, tmp_path, kinds=("editorial",))
    assert article(db, outcome.slug)[0] == "drafting"

    result = sign(db, outcome.slug, EDITORIAL["body_markdown"])

    assert result
    status, tier, approved = article(db, outcome.slug)[:3]
    assert (status, tier, approved) == ("published", "llm_verified", True)


def test_editorial_without_a_steelman_is_refused_at_sign_off(
    db: Conn, tmp_path: Path
) -> None:
    add_lead(db)
    (outcome,) = run(db, tmp_path, kinds=("editorial",))
    body = EDITORIAL["body_markdown"].replace("Steelman: ", "")

    with pytest.raises(SignOffError) as refused:
        sign(db, outcome.slug, body)

    assert any(issue.startswith("editorial: ") for issue in refused.value.issues)
    assert article(db, outcome.slug)[0] == "drafting"


# --- By hand (no key) ----------------------------------------------------------------


def by_hand(kind: str) -> None:
    return None


def test_by_hand_steps_wait_in_the_ledger_then_draft_from_pasted_replies(
    db: Conn, tmp_path: Path
) -> None:
    add_lead(db)

    waiting = run(db, tmp_path, by_hand, kinds=("report", "editorial"))

    assert [o.status for o in waiting] == ["waiting", "waiting"]
    steps = [claude_steps.get_step(db, o.stem) for o in waiting]
    assert all(step is not None and step.state == "by_hand" for step in steps)
    editorial = next(s for s in steps if s is not None and s.kind == "editorial")
    assert editorial.request_text.startswith(EDITORIAL_SYSTEM_PROMPT)
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)

    for step in steps:
        assert step is not None
        payload = REPORT if step.kind == "report" else EDITORIAL
        _, checked, slug = claude_steps.paste_reply(
            db, step, json.dumps(payload), "Desk Editor", tmp_path / "p.json"
        )
        assert checked.passed and slug

    assert db.execute("SELECT count(*) FROM articles").fetchone() == (2,)
    assert run(db, tmp_path, by_hand, kinds=("report", "editorial")) == []


def test_by_hand_limit_caps_waiting_steps(db: Conn, tmp_path: Path) -> None:
    for score in (90, 80, 70):
        add_lead(db, score=score, prompt=f"Lead {score}.")

    first = run(db, tmp_path, by_hand, limit=2)
    again = run(db, tmp_path, by_hand, limit=2)

    assert [o.status for o in first] == ["waiting", "waiting"]
    assert {o.job.target for o in again} == {o.job.target for o in first}
    assert db.execute("SELECT count(*) FROM claude_steps").fetchone() == (2,)


def test_report_prompt_keeps_its_old_name() -> None:
    sources = [DraftSource("S-1", "tier_1_primary", None, TEXTS["S-1"])]
    old = hashlib.sha256(
        build_user_message("Assess this.", sources).encode("utf-8")
    ).hexdigest()[:12]
    assert request_id("Assess this.", sources) == old
    assert request_id("Assess this.", sources, "editorial") != old


def test_a_waiting_step_is_still_a_draft_error() -> None:
    assert issubclass(ClaudeStepPending, DraftError)


# --- Command line -----------------------------------------------------------------


def test_cli_dry_run_lists_the_plan(
    ledger_dsn: str,
    db: Conn,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    record = add_lead(db)
    code = drafting_agent.main(["--dsn", ledger_dsn, "--kind", "both", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert out.count(record[:8]) == 2
    assert "[Drafting agent] 2 planned" in out
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)


def test_report_lines_tell_the_editor_signing_is_theirs() -> None:
    job = drafting_agent.Job("report", "lead", "abcdef12-0000", "score 75.0")
    lines = drafting_agent.report_lines(
        [drafting_agent.Outcome(job, "drafted", slug="a-slug")]
    )
    assert lines[0].startswith("drafted  report    lead abcdef12  /?article=a-slug")
    assert "signing is yours" in lines[-1]
