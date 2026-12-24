"""The Claude step of a draft, kept in the ledger and done by hand or by itself.

Every draft starts with one request to Claude (manual_drafter.render_prompt).
This module keeps that request as a step (claude_steps, migration 014) and every
reply to it (claude_step_replies), and runs the same checks on a reply whether
the editor pasted it or the desk fetched it with an API key:

    readable   one JSON object, not the request pasted back
    complete   every field the desk needs, of the right kind
    sourced    cites only the sources the record has

StepDrafter is the drafter the desk's Draft buttons and the drafting agent use.
It returns the draft from a reply that passed; with an API key it runs the step
itself; otherwise, or when that fails, it raises ClaudeStepPending and the step
waits on [Claude Step — By Hand]. A pasted reply that passes is drafted at once
(draft_from_step), through the same insert as before.

Nothing here signs or publishes: a draft lands as an ordinary 'drafting'
article and faces the gates and the editor's sign-off.

Import of the old prompt folders (data/manual_drafts) is a command:

    python -m newsroom.penfield_desk.claude_steps import DIR [DIR ...]          # dry run
    python -m newsroom.penfield_desk.claude_steps import DIR [DIR ...] --apply
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from newsroom.harlan_eternity.signoff import DEFAULT_DSN, canonical_editor
from newsroom.penfield_desk import lead_drafts
from newsroom.penfield_desk.claude_drafter import (
    OUTPUT_SCHEMA,
    ClaudeDrafter,
    DraftError,
    DraftResult,
    DraftSource,
    _invented_ids,
)
from newsroom.penfield_desk.manual_drafter import (
    EDITORIAL,
    REPORT,
    SYSTEM_PROMPTS,
    file_stem,
    render_prompt,
)

Origin = Literal["lead", "candidate"]
RanBy = Literal["by_hand", "automatic", "imported"]

WAITING: Final = ("by_hand", "reply_rejected", "automatic_failed")
#: A request longer than this is hard to paste in one go. Internal: never shown.
PASTE_LIMIT: Final = 200_000
_FENCE: Final = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$")
_REQUEST_MARKERS: Final = ("Triage lead:\n", "Sources:\n[")
REQUIRED_FIELDS: Final = tuple(OUTPUT_SCHEMA["required"])


# --- Steps ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Step:
    step_id: str
    origin: Origin
    target_id: str
    kind: str
    request_hash: str
    request_text: str
    source_ids: list[str]
    state: str
    state_detail: str = ""
    article_id: str | None = None

    @property
    def too_long(self) -> bool:
        return len(self.request_text) > PASTE_LIMIT

    @property
    def waiting(self) -> bool:
        return self.state in WAITING


class ClaudeStepPending(DraftError):
    """The step waits for the editor. Not an error: the desk shows the step."""

    def __init__(self, step: Step) -> None:
        super().__init__(
            f"the Claude step for this record waits on the editor ({step.step_id})"
        )
        self.step = step


def tables_ready(conn: psycopg.Connection[Any]) -> bool:
    """True once migration 014 is applied."""
    row = conn.execute("SELECT to_regclass('claude_steps') IS NOT NULL").fetchone()
    return bool(row and row[0])


_STEP_COLUMNS: Final = """
    s.step_id::text, s.origin, s.target_id::text, s.kind, s.request_hash,
    s.request_text, s.source_ids, s.state, s.state_detail, s.article_id::text
"""


def _step(row: dict[str, Any]) -> Step:
    return Step(
        step_id=row["step_id"],
        origin=row["origin"],
        target_id=row["target_id"],
        kind=row["kind"],
        request_hash=row["request_hash"],
        request_text=row["request_text"],
        source_ids=list(row["source_ids"]),
        state=row["state"],
        state_detail=row["state_detail"],
        article_id=row["article_id"],
    )


def get_step(conn: psycopg.Connection[Any], step_id: str | uuid.UUID) -> Step | None:
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            f"SELECT {_STEP_COLUMNS} FROM claude_steps s WHERE s.step_id = %s",
            (uuid.UUID(str(step_id)),),
        ).fetchone()
    return None if row is None else _step(row)


def latest_step(
    conn: psycopg.Connection[Any], origin: Origin, target_id: str, kind: str = REPORT
) -> Step | None:
    """The record's current step: the newest that is not out of date."""
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            f"""
            SELECT {_STEP_COLUMNS} FROM claude_steps s
            WHERE origin = %s AND target_id = %s AND kind = %s
              AND state <> 'out_of_date'
            ORDER BY updated_at DESC, created_at DESC LIMIT 1
            """,
            (origin, uuid.UUID(target_id), kind),
        ).fetchone()
    return None if row is None else _step(row)


def waiting_steps(
    conn: psycopg.Connection[Any], limit: int = 200
) -> list[dict[str, Any]]:
    """Steps waiting on the editor, newest first, with what each is for."""
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            f"""
            SELECT {_STEP_COLUMNS}, s.updated_at, char_length(s.request_text) AS size,
                   coalesce(t.public_question, c.title, '') AS label
            FROM claude_steps s
            LEFT JOIN triage_records t ON s.origin = 'lead' AND t.record_id = s.target_id
            LEFT JOIN story_candidates c
                   ON s.origin = 'candidate' AND c.candidate_id = s.target_id
            WHERE s.state = ANY(%s)
            ORDER BY s.updated_at DESC
            LIMIT %s
            """,
            (list(WAITING), limit),
        ).fetchall()


def prepare_step(
    conn: psycopg.Connection[Any],
    *,
    origin: Origin,
    target_id: str,
    kind: str,
    lead_prompt: str,
    sources: list[DraftSource],
) -> Step:
    """The step for this exact request, created if new.

    The request is named by what it sends (manual_drafter.file_stem), so the
    same lead and sources give the same step, and a changed request gives a new
    one: any earlier waiting step for the record is then out of date.
    """
    if kind not in SYSTEM_PROMPTS:
        raise ValueError(f"unknown draft kind {kind!r}")
    request_hash = file_stem(lead_prompt, sources, kind)
    target = uuid.UUID(target_id)
    with conn.transaction():
        conn.execute(
            """
            INSERT INTO claude_steps
                (origin, target_id, kind, request_hash, request_text, source_ids)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (origin, target_id, kind, request_hash) DO NOTHING
            """,
            (
                origin,
                target,
                kind,
                request_hash,
                render_prompt(lead_prompt, sources, SYSTEM_PROMPTS[kind]),
                sorted({source.source_id for source in sources}),
            ),
        )
        conn.execute(
            """
            UPDATE claude_steps
            SET state = 'out_of_date', updated_at = now(),
                state_detail = 'the record changed after this request was made'
            WHERE origin = %s AND target_id = %s AND kind = %s
              AND request_hash <> %s AND state = ANY(%s)
            """,
            (origin, target, kind, request_hash, list(WAITING)),
        )
        with conn.cursor(row_factory=dict_row) as cursor:
            row = cursor.execute(
                f"""
                SELECT {_STEP_COLUMNS} FROM claude_steps s
                WHERE origin = %s AND target_id = %s AND kind = %s AND request_hash = %s
                """,
                (origin, target, kind, request_hash),
            ).fetchone()
    assert row is not None
    return _step(row)


def _set_state(
    conn: psycopg.Connection[Any], step: Step, state: str, detail: str = ""
) -> Step:
    conn.execute(
        """
        UPDATE claude_steps SET state = %s, state_detail = %s, updated_at = now()
        WHERE step_id = %s AND state <> 'drafted'
        """,
        (state, detail, uuid.UUID(step.step_id)),
    )
    refreshed = get_step(conn, step.step_id)
    assert refreshed is not None
    return refreshed


# --- Checking a reply ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Problem:
    """One reason a reply cannot become a draft."""

    kind: Literal["unreadable", "is_request", "missing_fields", "other_sources"]
    items: tuple[str, ...] = ()

    def as_json(self) -> dict[str, Any]:
        return {"kind": self.kind, "items": list(self.items)}


@dataclass(frozen=True, slots=True)
class Checked:
    draft: DraftResult | None
    problems: tuple[Problem, ...] = ()

    @property
    def passed(self) -> bool:
        return self.draft is not None and not self.problems


def _json_object(text: str) -> str:
    """The reply's JSON object, without a code fence or words around it."""
    body = _FENCE.sub("", text.strip())
    start, end = body.find("{"), body.rfind("}")
    return body[start : end + 1] if 0 <= start < end else body


def check_reply(text: str, allowed_ids: Sequence[str]) -> Checked:
    """Run the desk's checks on a reply, pasted or automatic."""
    if all(marker in text for marker in _REQUEST_MARKERS):
        return Checked(None, (Problem("is_request"),))
    try:
        data = json.loads(_json_object(text))
    except ValueError:
        return Checked(None, (Problem("unreadable"),))
    if not isinstance(data, dict):
        return Checked(None, (Problem("unreadable"),))
    try:
        draft = DraftResult.model_validate(data)
    except ValidationError as error:
        fields = sorted(
            {str(item["loc"][0]) for item in error.errors() if item.get("loc")}
            | {name for name in REQUIRED_FIELDS if name not in data}
        )
        return Checked(None, (Problem("missing_fields", tuple(fields)),))
    invented = _invented_ids(draft, set(allowed_ids))
    if invented:
        return Checked(None, (Problem("other_sources", tuple(invented)),))
    return Checked(draft)


def record_reply(
    conn: psycopg.Connection[Any],
    step: Step,
    text: str,
    *,
    ran_by: RanBy,
    editor_name: str | None = None,
) -> tuple[Step, Checked]:
    """Check a reply, keep it with the step, and move the step on."""
    checked = check_reply(text, step.source_ids)
    conn.execute(
        """
        INSERT INTO claude_step_replies
            (step_id, ran_by, editor_name, reply_text, passed, problems)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            uuid.UUID(step.step_id),
            ran_by,
            editor_name,
            text,
            checked.passed,
            Jsonb([problem.as_json() for problem in checked.problems]),
        ),
    )
    if checked.passed:
        return step, checked
    first = checked.problems[0]
    return _set_state(conn, step, "reply_rejected", first.kind), checked


def accepted_draft(conn: psycopg.Connection[Any], step: Step) -> DraftResult | None:
    """The draft from the step's newest reply that passed, if any."""
    row = conn.execute(
        """
        SELECT reply_text FROM claude_step_replies
        WHERE step_id = %s AND passed ORDER BY received_at DESC LIMIT 1
        """,
        (uuid.UUID(step.step_id),),
    ).fetchone()
    if row is None:
        return None
    return check_reply(str(row[0]), step.source_ids).draft


def last_problems(conn: psycopg.Connection[Any], step: Step) -> list[Problem]:
    row = conn.execute(
        """
        SELECT problems FROM claude_step_replies
        WHERE step_id = %s ORDER BY received_at DESC LIMIT 1
        """,
        (uuid.UUID(step.step_id),),
    ).fetchone()
    if row is None or row[0] is None:
        return []
    return [Problem(item["kind"], tuple(item.get("items") or [])) for item in row[0]]


def replies(conn: psycopg.Connection[Any], step: Step) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT ran_by, editor_name, passed, problems, received_at
            FROM claude_step_replies WHERE step_id = %s ORDER BY received_at DESC
            """,
            (uuid.UUID(step.step_id),),
        ).fetchall()


def retire_waiting(
    conn: psycopg.Connection[Any], origin: Origin, target_id: str, kind: str
) -> None:
    """The record has a draft already: its waiting steps are no longer needed."""
    conn.execute(
        """
        UPDATE claude_steps
        SET state = 'out_of_date', updated_at = now(),
            state_detail = 'the record was drafted another way'
        WHERE origin = %s AND target_id = %s AND kind = %s AND state = ANY(%s)
        """,
        (origin, uuid.UUID(target_id), kind, list(WAITING)),
    )


def mark_drafted(conn: psycopg.Connection[Any], step: Step, slug: str) -> None:
    """Tie the new draft to the step whose reply it came from."""
    row = conn.execute(
        "SELECT article_id FROM articles WHERE slug = %s", (slug,)
    ).fetchone()
    assert row is not None, slug
    conn.execute(
        "UPDATE articles SET claude_step_id = %s WHERE article_id = %s",
        (uuid.UUID(step.step_id), row[0]),
    )
    conn.execute(
        """
        UPDATE claude_steps
        SET state = 'drafted', state_detail = '', article_id = %s, updated_at = now()
        WHERE step_id = %s
        """,
        (row[0], uuid.UUID(step.step_id)),
    )


# --- The drafter the desk uses ----------------------------------------------------------


class StepDrafter:
    """A drafter that keeps the Claude step in the ledger.

    automatic is the API drafter when a key is set, else None. After draft()
    returns, the caller inserts the article and calls finish(slug).
    """

    def __init__(
        self,
        conn: psycopg.Connection[Any],
        *,
        origin: Origin,
        target_id: str,
        kind: str = REPORT,
        automatic: ClaudeDrafter | None = None,
    ) -> None:
        self.conn = conn
        self.origin: Origin = origin
        self.target_id = target_id
        self.kind = kind
        self.automatic = automatic
        self.step: Step | None = None

    def draft(self, lead_prompt: str, sources: list[DraftSource]) -> DraftResult:
        if not sources:
            raise DraftError("a draft needs at least one source")
        step = prepare_step(
            self.conn,
            origin=self.origin,
            target_id=self.target_id,
            kind=self.kind,
            lead_prompt=lead_prompt,
            sources=sources,
        )
        self.step = step
        ready = accepted_draft(self.conn, step)
        if ready is not None:
            return ready
        if self.automatic is None:
            raise ClaudeStepPending(step)
        try:
            text = self.automatic.complete(lead_prompt, sources)
        except DraftError as error:
            self.step = _set_state(self.conn, step, "automatic_failed", str(error))
            raise ClaudeStepPending(self.step) from error
        self.step, checked = record_reply(self.conn, step, text, ran_by="automatic")
        if checked.draft is None:
            raise ClaudeStepPending(self.step)
        return checked.draft

    def finish(self, slug: str) -> None:
        if self.step is not None:
            mark_drafted(self.conn, self.step, slug)


# --- Drafting a record from its step ----------------------------------------------------


def draft_lead(
    conn: psycopg.Connection[Any],
    record_id: uuid.UUID,
    *,
    kind: str = REPORT,
    automatic: ClaudeDrafter | None = None,
) -> str:
    """Draft a lead through its step and return the slug; ClaudeStepPending if waiting."""
    from newsroom.penfield_desk.draft_fixer import tidy_draft

    lead = lead_drafts.fetch_lead(conn, record_id)
    if lead is None:
        raise LookupError("no such lead")
    existing = (
        lead_drafts.existing_report(conn, record_id)
        if kind == REPORT
        else lead_drafts.existing_editorial(conn, record_id)
    )
    if existing is not None:
        retire_waiting(conn, "lead", str(record_id), kind)
        return existing
    sources = lead_drafts.lead_sources(conn, list(lead["source_ids"]))
    drafter = StepDrafter(
        conn, origin="lead", target_id=str(record_id), kind=kind, automatic=automatic
    )
    draft = drafter.draft(lead["paste_ready_prompt"], sources)
    insert = (
        lead_drafts.insert_report if kind == REPORT else lead_drafts.insert_editorial
    )
    slug = insert(conn, lead, sources, draft)
    drafter.finish(slug)
    tidy_draft(conn, slug)
    return slug


def draft_candidate_step(
    conn: psycopg.Connection[Any],
    candidate_id: uuid.UUID,
    presentation_path: Path,
    *,
    automatic: ClaudeDrafter | None = None,
) -> str:
    """Draft a promoted candidate through its step; ClaudeStepPending if waiting."""
    from newsroom.penfield_desk.candidates import draft_candidate
    from newsroom.penfield_desk.draft_fixer import tidy_draft
    from newsroom.story_builder import store

    candidate = store.get_candidate(conn, candidate_id)
    if candidate is None:
        raise LookupError("no such candidate")
    if candidate["article_slug"]:
        retire_waiting(conn, "candidate", str(candidate_id), REPORT)
        return str(candidate["article_slug"])
    drafter = StepDrafter(
        conn, origin="candidate", target_id=str(candidate_id), automatic=automatic
    )
    slug = draft_candidate(conn, candidate, drafter, presentation_path)
    drafter.finish(slug)
    tidy_draft(conn, slug)
    return slug


def draft_from_step(
    conn: psycopg.Connection[Any], step: Step, presentation_path: Path
) -> str:
    """Make the draft for a step whose reply passed, at once."""
    if step.origin == "lead":
        return draft_lead(conn, uuid.UUID(step.target_id), kind=step.kind)
    return draft_candidate_step(conn, uuid.UUID(step.target_id), presentation_path)


def paste_reply(
    conn: psycopg.Connection[Any],
    step: Step,
    text: str,
    editor_name: str,
    presentation_path: Path,
) -> tuple[Step, Checked, str | None]:
    """Keep a pasted reply; when it passes, create the draft right away.

    Returns the step as it now stands, the check, and the new draft's slug.
    """
    editor = canonical_editor(editor_name)
    if editor is None:
        raise ValueError("editor")
    step, checked = record_reply(conn, step, text, ran_by="by_hand", editor_name=editor)
    if not checked.passed:
        return step, checked, None
    try:
        slug = draft_from_step(conn, step, presentation_path)
    except ClaudeStepPending:
        # The record changed after the packet was made: this step is now out of
        # date and keeps its reply; a newer step waits instead.
        stale = get_step(conn, step.step_id)
        assert stale is not None
        return stale, checked, None
    refreshed = get_step(conn, step.step_id)
    assert refreshed is not None
    return refreshed, checked, slug


# --- Import of the old prompt folders -------------------------------------------------


@dataclass
class ImportReport:
    """What an import found, by prompt file."""

    steps: list[str] = field(default_factory=list)
    replies: list[str] = field(default_factory=list)
    drafted: dict[str, str] = field(default_factory=dict)
    rejected: dict[str, str] = field(default_factory=dict)
    already_drafted: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)

    def summary(self) -> dict[str, Any]:
        return {
            "steps": len(self.steps),
            "replies": len(self.replies),
            "drafted": self.drafted,
            "rejected": self.rejected,
            "already_drafted": len(self.already_drafted),
            "unmatched": self.unmatched,
            "duplicates": len(self.duplicates),
        }


@dataclass(frozen=True, slots=True)
class _Target:
    origin: Origin
    target_id: str
    kind: str
    lead_prompt: str
    sources: tuple[DraftSource, ...]
    drafted: bool


def _targets(conn: psycopg.Connection[Any]) -> dict[str, _Target]:
    """Every request the desk would make today, by its old file name."""
    from newsroom.penfield_desk.candidates import drafting_sources
    from newsroom.story_builder import drafting, store

    found: dict[str, _Target] = {}
    with conn.cursor(row_factory=dict_row) as cursor:
        leads = cursor.execute(
            """
            SELECT record_id, paste_ready_prompt, source_ids,
                   EXISTS (SELECT 1 FROM articles a
                           WHERE a.triage_record_id = t.record_id) AS has_report
            FROM triage_records t WHERE cardinality(source_ids) > 0
            """
        ).fetchall()
    for lead in leads:
        sources = lead_drafts.lead_sources(conn, list(lead["source_ids"]))
        if not sources:
            continue
        for kind in (REPORT, EDITORIAL):
            drafted = (
                bool(lead["has_report"])
                if kind == REPORT
                else lead_drafts.existing_editorial(conn, lead["record_id"]) is not None
            )
            stem = file_stem(lead["paste_ready_prompt"], sources, kind)
            found[stem] = _Target(
                "lead",
                str(lead["record_id"]),
                kind,
                lead["paste_ready_prompt"],
                tuple(sources),
                drafted,
            )
    for candidate in store.list_candidates(conn, include_killed=True):
        full = store.get_candidate(conn, candidate["candidate_id"])
        if full is None:
            continue
        sealed = drafting_sources(conn, full)
        if not sealed:
            continue
        draft_sources = drafting.draft_sources(full, sealed)
        prompt = drafting.lead_prompt(full)
        stem = file_stem(prompt, draft_sources, REPORT)
        found[stem] = _Target(
            "candidate",
            str(full["candidate_id"]),
            REPORT,
            prompt,
            tuple(draft_sources),
            bool(full["article_slug"]),
        )
    return found


def import_folders(
    conn: psycopg.Connection[Any],
    folders: Sequence[Path],
    *,
    apply: bool = False,
    presentation_path: Path,
) -> ImportReport:
    """Bring old prompt files and their replies into the ledger.

    A prompt is matched to the lead or candidate whose request has the same
    name today. A reply is checked like any pasted reply, as ran_by 'imported';
    one that passes becomes a draft. Without apply nothing is written.
    """
    report = ImportReport()
    targets = _targets(conn)
    seen: set[str] = set()
    for folder in folders:
        for prompt in sorted(Path(folder).glob("*.prompt.md")):
            stem = prompt.name.removesuffix(".prompt.md")
            label = str(prompt)
            if stem in seen:
                report.duplicates.append(label)
                continue
            seen.add(stem)
            target = targets.get(stem)
            if target is None:
                report.unmatched.append(label)
                continue
            if target.drafted:
                report.already_drafted.append(label)
                continue
            report.steps.append(label)
            reply_path = prompt.with_name(f"{stem}.reply.json")
            reply = (
                reply_path.read_text(encoding="utf-8").strip()
                if reply_path.exists()
                else ""
            )
            if reply:
                report.replies.append(label)
            if not apply:
                if reply:
                    checked = check_reply(
                        reply, [source.source_id for source in target.sources]
                    )
                    if not checked.passed:
                        report.rejected[label] = checked.problems[0].kind
                continue
            step = prepare_step(
                conn,
                origin=target.origin,
                target_id=target.target_id,
                kind=target.kind,
                lead_prompt=target.lead_prompt,
                sources=list(target.sources),
            )
            if not reply:
                continue
            step, checked = record_reply(conn, step, reply, ran_by="imported")
            if not checked.passed:
                report.rejected[label] = checked.problems[0].kind
                continue
            report.drafted[label] = draft_from_step(conn, step, presentation_path)
    return report


def main(argv: Sequence[str] | None = None) -> int:
    from newsroom.penfield_desk.drafting_agent import DEFAULT_PRESENTATION

    parser = argparse.ArgumentParser(
        description="Claude steps: import old prompt folders."
    )
    sub = parser.add_subparsers(dest="command", required=True)
    imp = sub.add_parser("import", help="bring data/manual_drafts folders in")
    imp.add_argument("folders", nargs="+", type=Path)
    imp.add_argument("--apply", action="store_true", help="write (default: dry run)")
    imp.add_argument("--dsn", default=os.environ.get("DATABASE_URL", DEFAULT_DSN))
    args = parser.parse_args(argv)

    # A dry run reads in one read-only transaction; --apply commits as it goes.
    with psycopg.connect(args.dsn, autocommit=args.apply) as conn:
        if not args.apply:
            conn.read_only = True
        if not tables_ready(conn):
            print(
                "claude_steps is missing: apply migrations/014_claude_steps.sql first.",
                file=sys.stderr,
            )
            return 2
        report = import_folders(
            conn, args.folders, apply=args.apply, presentation_path=DEFAULT_PRESENTATION
        )
        if not args.apply:
            conn.rollback()
    print(json.dumps(report.summary() | {"applied": args.apply}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
