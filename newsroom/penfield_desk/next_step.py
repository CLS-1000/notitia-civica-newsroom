"""The [Next Step] box: what happened to a record, what to do, and what follows.

One text per state, used on every record page and in [Guide] -> [What To Do
Next], so the two never disagree. House rules: titles in square brackets,
American spelling, plain words, and no model names, thresholds, scores, prompts
or file paths. tests/test_claude_steps.py checks the texts.

Placeholders in a box are filled from the record: `items` lists what a check
found (missing fields, unknown source IDs, failing gates).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Final

from newsroom.penfield_desk.claude_steps import Problem, Step


@dataclass(frozen=True, slots=True)
class Box:
    title: str
    what_happened: str
    what_you_do: str
    then: str


NEXT_STEPS: Final[dict[str, Box]] = {
    "ready_to_draft": Box(
        "[Ready To Draft]",
        "This lead has passed triage and has no draft yet.",
        "Click [Draft].",
        "The desk prepares the request for Claude.",
    ),
    "candidate_ready": Box(
        "[Ready To Draft]",
        "This candidate is promoted and has no draft yet.",
        "Click [Draft].",
        "The desk prepares the request for Claude.",
    ),
    "not_promoted": Box(
        "[Not Promoted]",
        "This candidate hasn't been promoted.",
        "Promote it on [Candidates], or hold or kill it.",
        "Once it's promoted, it can be drafted.",
    ),
    "source_missing": Box(
        "[Source Missing]",
        "One of this record's sources isn't in the evidence vault.",
        "Run the harvest that collects it, or set the record aside.",
        "When every source is sealed, it can be drafted.",
    ),
    "by_hand": Box(
        "[Claude Step — By Hand]",
        "The request for Claude is ready. The desk has no key, so this step is yours.",
        "Click [Copy Packet], give it to Claude, and paste the whole reply below.",
        "The desk checks the reply and creates the draft right away.",
    ),
    "too_long": Box(
        "[Too Long To Paste]",
        "The request is too long to paste in one go.",
        "Draft from fewer sources, or set the record aside.",
        "A shorter request gets a new packet.",
    ),
    "reply_unreadable": Box(
        "[Reply Not Readable]",
        "The pasted text isn't a reply the desk can read. It may be the request itself.",
        "Paste only Claude's answer, from the first brace to the last.",
        "The desk checks it again.",
    ),
    "reply_missing_fields": Box(
        "[Reply Missing Fields]",
        "The reply is missing parts the desk needs:",
        "Ask Claude for the missing parts, then paste the full reply.",
        "The desk checks it again.",
    ),
    "reply_other_sources": Box(
        "[Reply Cites Other Sources]",
        "The reply cites sources this record doesn't have:",
        "Ask Claude to cite only the sources in the packet, then paste again.",
        "The desk checks it again.",
    ),
    "out_of_date": Box(
        "[Request Out Of Date]",
        "The record's sources changed after the packet was made.",
        "Click [Copy Packet] for the new request.",
        "The earlier reply is kept on record but isn't used.",
    ),
    "running": Box(
        "[Running By Itself]",
        "A key is set, so the desk is running this step itself.",
        "Nothing.",
        "The draft appears here when it's done.",
    ),
    "automatic_failed": Box(
        "[Automatic Step Failed]",
        "The desk couldn't finish this step itself:",
        "Do it by hand with [Copy Packet], or try again later.",
        "Either way, the reply gets the same checks.",
    ),
    "gates_failing": Box(
        "[Draft — Gates Failing]",
        "A draft exists, but a gate still fails.",
        "Fix the draft on [Editorial Desk]. The failing gates are marked there.",
        "When every gate passes, it's sign-ready.",
    ),
    "waiting_on_reply": Box(
        "[Waiting On Reply]",
        "Someone named in the story hasn't answered yet.",
        "Wait for the answer, or log it when it arrives.",
        "It can be signed once the reply is logged or the deadline passes.",
    ),
    "on_hold": Box(
        "[On Hold]",
        "This draft is on hold.",
        "Release it or leave it held.",
        "Released drafts go back to the gates.",
    ),
    "sign_ready": Box(
        "[Sign-Ready]",
        "Every gate passes.",
        "Review it and sign it.",
        "Signing locks it in the ledger. It goes live on the next deploy.",
    ),
    "signed": Box(
        "[Signed]",
        "It's signed and waiting for the next deploy.",
        "Run [Publish & Deploy].",
        "It goes live when the push lands.",
    ),
    "sync_failed": Box(
        "[Sync Failed]",
        "A deploy that included this story failed, or it isn't live after a "
        "successful deploy.",
        "Check the last deploy on [Publish & Deploy] and run it again.",
        "It goes live when the push lands.",
    ),
    "live": Box(
        "[Live on Site]",
        "It's on the public site.",
        "Nothing. Record a correction if one is needed.",
        "Corrections publish alongside it.",
    ),
    "needs_primary_source": Box(
        "[Needs Primary Source]",
        "This lead has only secondary sources.",
        "Find a primary source and click [Add Source], or dismiss the lead.",
        "With a primary source you approve, it can be drafted.",
    ),
}


@dataclass(frozen=True, slots=True)
class NextStep:
    """One box, ready to show: the state's text plus what the record adds."""

    state: str
    items: tuple[str, ...] = ()
    href: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def box(self) -> Box:
        return NEXT_STEPS[self.state]


_PROBLEM_STATES: Final = {
    "unreadable": "reply_unreadable",
    "is_request": "reply_unreadable",
    "missing_fields": "reply_missing_fields",
    "other_sources": "reply_other_sources",
}


def for_step(step: Step, problems: list[Problem] | None = None) -> NextStep:
    """The box for a Claude step that has not become a draft."""
    href = f"/claude-steps/{step.step_id}"
    if step.state == "out_of_date":
        return NextStep("out_of_date", href=href)
    if step.state == "automatic_failed":
        return NextStep("automatic_failed", (step.state_detail,), href)
    if step.state == "reply_rejected" and problems:
        first = problems[0]
        return NextStep(_PROBLEM_STATES[first.kind], first.items, href)
    if step.too_long:
        return NextStep("too_long", href=href)
    return NextStep("by_hand", href=href)


#: Guide stage or reason -> box, for drafts and published stories.
_STORY_STATES: Final = {
    ("draft", "rule_based"): "gates_failing",
    ("draft", "on_hold"): "on_hold",
    ("sign_ready", "unsigned"): "sign_ready",
    ("signed", None): "signed",
    ("exported", None): "signed",
    ("signed", "sync_failed"): "sync_failed",
    ("exported", "sync_failed"): "sync_failed",
    ("live", None): "live",
}


def for_story(
    stage: str, reason: str | None, *, reply_pending: bool = False
) -> NextStep:
    """The box for an article, from the guide's stage and reason."""
    if reply_pending and stage in {"draft", "sign_ready"}:
        return NextStep("waiting_on_reply")
    return NextStep(_STORY_STATES.get((stage, reason), "gates_failing"))


def all_text() -> list[str]:
    """Every word the boxes can show, for the house-rule tests."""
    return [
        text
        for box in NEXT_STEPS.values()
        for text in (box.title, box.what_happened, box.what_you_do, box.then)
    ]
