"""The drafting agent: report and editorial drafts from leads, in batches.

It runs against the real PostgreSQL fixtures in conftest.py. The drafter is a
fake that returns a fixed draft, or the desk's own ManualDrafter writing hand-mode
prompts into a temporary folder, so nothing reaches the network.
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
from newsroom.penfield_desk import drafting_agent, lead_drafts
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
from newsroom.penfield_desk.manual_drafter import (
    ManualDrafter,
    ManualDraftPending,
    request_id,
)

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
    """Returns a fixed draft and records what it was asked."""

    def __init__(self, payload: dict[str, Any], system_prompt: str) -> None:
        super().__init__(system_prompt=system_prompt)
        self.payload = payload
        self.calls: list[tuple[str, list[DraftSource]]] = []

    def draft(self, lead_prompt: str, sources: list[DraftSource]) -> DraftResult:
        self.calls.append((lead_prompt, sources))
        return DraftResult.model_validate(self.payload)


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
        queue_path=tmp_path / "manual" / "agent_queue.json",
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
    assert (badge, headline) == ("ANALYSIS", REPORT["headline"])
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


def test_a_failed_draft_writes_nothing_and_the_batch_goes_on(
    db: Conn, tmp_path: Path
) -> None:
    add_lead(db, score=90)
    add_lead(db, score=50)

    class FailsFirst(FakeDrafter):
        def draft(self, lead_prompt: str, sources: list[DraftSource]) -> DraftResult:
            if not self.calls:
                self.calls.append((lead_prompt, sources))
                raise DraftError("draft cited unknown sources: S-9")
            return super().draft(lead_prompt, sources)

    def flaky(kind: str) -> ClaudeDrafter:
        return FailsFirst(REPORT, SYSTEM_PROMPT)

    outcomes = run(db, tmp_path, flaky)
    assert [o.status for o in outcomes] == ["failed", "drafted"]
    assert "S-9" in outcomes[0].detail
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (1,)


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


# --- Hand mode --------------------------------------------------------------------


def manual(tmp_path: Path) -> Any:
    return lambda kind: ManualDrafter(tmp_path / "manual", kind=kind)


def test_hand_mode_writes_prompts_then_drafts_from_replies(
    db: Conn, tmp_path: Path
) -> None:
    add_lead(db)
    root = tmp_path / "manual"

    waiting = run(db, tmp_path, manual(tmp_path), kinds=("report", "editorial"))

    assert [o.status for o in waiting] == ["waiting", "waiting"]
    prompts = sorted(path.name for path in root.glob("*.prompt.md"))
    assert len(prompts) == 2
    assert sum(name.startswith("editorial-") for name in prompts) == 1
    editorial_prompt = next(root.glob("editorial-*.prompt.md")).read_text()
    assert editorial_prompt.startswith(EDITORIAL_SYSTEM_PROMPT)
    queue = json.loads((root / "agent_queue.json").read_text())
    assert sorted(job["kind"] for job in queue.values()) == ["editorial", "report"]
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)

    for outcome in waiting:
        payload = REPORT if outcome.job.kind == "report" else EDITORIAL
        (root / f"{outcome.stem}.reply.json").write_text(json.dumps(payload))

    drafted = run(db, tmp_path, manual(tmp_path), kinds=("report", "editorial"))

    assert sorted((o.status, o.job.kind) for o in drafted) == [
        ("drafted", "editorial"),
        ("drafted", "report"),
    ]
    assert json.loads((root / "agent_queue.json").read_text()) == {}
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (2,)


def test_hand_mode_limit_caps_waiting_prompts(db: Conn, tmp_path: Path) -> None:
    for score in (90, 80, 70):
        add_lead(db, score=score, prompt=f"Lead {score}.")
    root = tmp_path / "manual"

    first = run(db, tmp_path, manual(tmp_path), limit=2)
    again = run(db, tmp_path, manual(tmp_path), limit=2)

    assert [o.status for o in first] == ["waiting", "waiting"]
    assert {o.job.target for o in again} == {o.job.target for o in first}
    assert len(list(root.glob("*.prompt.md"))) == 2


def test_report_prompt_keeps_its_old_name() -> None:
    sources = [DraftSource("S-1", "tier_1_primary", None, TEXTS["S-1"])]
    old = hashlib.sha256(
        build_user_message("Assess this.", sources).encode("utf-8")
    ).hexdigest()[:12]
    assert request_id("Assess this.", sources) == old
    assert request_id("Assess this.", sources, "editorial") != old


def test_hand_mode_pending_is_still_a_draft_error(tmp_path: Path) -> None:
    sources = [DraftSource("S-1", "tier_1_primary", None, TEXTS["S-1"])]
    with pytest.raises(ManualDraftPending, match="Manual mode") as pending:
        ManualDrafter(tmp_path, kind="editorial").draft("Assess this.", sources)
    assert pending.value.prompt_path.name.startswith("editorial-")
    with pytest.raises(ValueError, match="unknown draft kind"):
        ManualDrafter(tmp_path, kind="poem")


# --- Command line -----------------------------------------------------------------


def test_cli_dry_run_lists_the_plan(
    ledger_dsn: str,
    db: Conn,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(drafting_agent, "MANUAL_DIR", tmp_path)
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
