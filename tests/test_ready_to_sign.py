"""Every draft reaches the editor ready to sign, with the checks left as strict."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from conftest import Conn
from test_desk_mode import (
    BAD,
    DRAFT,
    EDITOR,
    Desk,
    FakeClaude,
    desk,
    draft_of,
    record,
)
from test_phase2_workstation import ALL_CHECKS

from newsroom.dors_venabili.gatekeeper import verify_grounding
from newsroom.penfield_desk.draft_fixer import repair_quotes

__all__ = ["desk", "record"]

SOURCE = (
    "The practitioner must have a practice agreement with a physician in his or her "
    "practice and maintain a copy of the patient’s identification card provided."
)


def passes(body: str) -> bool:
    return bool(verify_grounding(body, {"S-1": SOURCE})["passed"])


@pytest.mark.parametrize(
    ("body", "fixed"),
    [
        (
            'It "must have a practice agreement with a physician." [S-1]',
            'It "must have a practice agreement with a physician". [S-1]',
        ),
        (
            'It must "maintain a copy of the patient\'s identification card." [S-1]',
            'It must "maintain a copy of the patient’s identification card". [S-1]',
        ),
    ],
    ids=["period inside the marks", "straight apostrophe"],
)
def test_punctuation_alone_no_longer_blocks_a_quote(body: str, fixed: str) -> None:
    assert not passes(body)
    assert repair_quotes(body, {"S-1": SOURCE}) == fixed
    assert passes(fixed)


@pytest.mark.parametrize(
    "body",
    [
        'It "must have an agreement with a physician." [S-1]',
        'It "must have a practice agreement." [S-9]',
        'It "must have a practice agreement." And "unbalanced. [S-1]',
        'It "must have a practice agreement" today. [S-1]\n\nNext. [S-1]',
    ],
    ids=["other words", "unknown source", "unbalanced", "already right"],
)
def test_nothing_else_about_a_quote_is_changed(body: str) -> None:
    repaired = repair_quotes(body, {"S-1": SOURCE})
    assert repaired == body or passes(repaired) == passes(body)
    if "an agreement" in body:
        assert repaired == body and not passes(body)


def one_record_draft() -> dict[str, Any]:
    first = DRAFT["body_markdown"].split("\n\n")[0]
    tag = re.findall(r"\[S-\d+\]", first)[0]
    return DRAFT | {"body_markdown": f"Records list the finding. {tag}"}


def by_hand(desk: Desk, record: str, draft: dict[str, Any]) -> None:
    """Manual mode: [Draft], then paste Claude's reply."""
    sent = desk.http.post(f"/leads/{record}/draft", follow_redirects=False)
    step = sent.headers["location"]
    done = desk.http.post(
        f"{step}/reply",
        data={"reply": json.dumps(draft), "editor_name": EDITOR},
        follow_redirects=False,
    )
    assert done.status_code == 303


def form_of(draft: dict[str, Any], **extra: str) -> dict[str, str]:
    return {
        "headline": draft["headline"],
        "badge_type": draft["badge_type"],
        "body_markdown": draft["body_markdown"],
        "uncertainty_disclosures": "\n".join(draft["uncertainty_disclosures"]),
        "allegation_subjects": "",
        "editor_name": EDITOR,
        **{f"role__{key}": role for key, role in draft["source_roles"].items()},
        **extra,
    }


def test_a_one_record_draft_is_ready_in_manual_mode_too(
    desk: Desk, db: Conn, record: str
) -> None:
    by_hand(desk, record, one_record_draft())
    draft = draft_of(db, record)
    assert draft is not None and draft["badge_type"] == "FACT BRIEF"
    page = desk.http.get(f"/?article={draft['slug']}").text
    assert "The draft is ready." in page and "[Fix This Draft]" not in page
    assert 'data-gate="right_of_reply" data-waiting' in page

    ticks = {f"check__{name}": "on" for name in ALL_CHECKS}
    url = f"/articles/{draft['slug']}/sign"
    # Every box is still needed: the desk ticks none of them.
    assert desk.http.post(url, data=form_of(draft)).status_code == 422
    assert desk.http.post(url, data=form_of(draft, **ticks)).status_code == 422
    signed = desk.http.post(
        url, data=form_of(draft, **ticks, no_allegations_attested="on")
    )
    assert signed.status_code == 200
    after = draft_of(db, record)
    assert after is not None and after["status"] == "published"


def test_older_drafts_are_tidied_when_the_desk_starts(
    desk: Desk, db: Conn, record: str
) -> None:
    by_hand(desk, record, one_record_draft())
    db.execute("UPDATE articles SET badge_type = 'ANALYSIS' WHERE status = 'drafting'")
    desk.app.state.auto_desk.resume()
    draft = draft_of(db, record)
    assert draft is not None and draft["badge_type"] == "FACT BRIEF"


def test_a_named_subject_is_a_failure_not_a_missing_tick(
    desk: Desk, db: Conn, record: str
) -> None:
    by_hand(desk, record, one_record_draft())
    db.execute("UPDATE articles SET allegation_subjects = '[\"Acme\"]'")
    draft = draft_of(db, record)
    assert draft is not None
    page = desk.http.get(f"/?article={draft['slug']}").text
    assert "data-waiting" not in page and "The draft is ready." not in page


def test_the_fix_button_fixes_a_draft_and_ticks_nothing(
    desk: Desk, db: Conn, record: str
) -> None:
    by_hand(desk, record, BAD)
    draft = draft_of(db, record)
    assert draft is not None
    page = desk.http.get(f"/?article={draft['slug']}").text
    assert "[Fix This Draft]" in page
    desk.claude = FakeClaude(fixes=[DRAFT])
    url = f"/articles/{draft['slug']}/fix"
    done = desk.http.post(url, data=form_of(draft), follow_redirects=False)
    assert done.status_code == 303
    after = draft_of(db, record)
    assert after is not None and after["headline"] == DRAFT["headline"]
    assert after["status"] == "drafting" and not after["no_allegations_attested"]


def test_the_fix_button_says_so_when_it_cannot_help(
    desk: Desk, db: Conn, record: str
) -> None:
    by_hand(desk, record, BAD)
    draft = draft_of(db, record)
    assert draft is not None
    desk.claude = None
    refused = desk.http.post(f"/articles/{draft['slug']}/fix", data=form_of(draft))
    assert refused.status_code == 409 and "Your edits are saved" in refused.text


def test_a_held_story_is_not_tidied(desk: Desk, db: Conn, record: str) -> None:
    by_hand(desk, record, one_record_draft())
    db.execute(
        "UPDATE articles SET badge_type = 'ANALYSIS', status = 'compliance_hold'"
    )
    desk.app.state.auto_desk.resume()
    held = draft_of(db, record)
    assert held is not None and held["badge_type"] == "ANALYSIS"
