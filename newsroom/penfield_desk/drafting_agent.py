"""Drafting agent: report and editorial drafts from the desk's data, in batches.

    python -m newsroom.penfield_desk.drafting_agent                    # 5 reports
    python -m newsroom.penfield_desk.drafting_agent --kind both --limit 10
    python -m newsroom.penfield_desk.drafting_agent --kind editorial --lead <uuid>
    python -m newsroom.penfield_desk.drafting_agent --candidates       # + promoted
    python -m newsroom.penfield_desk.drafting_agent --dry-run          # list only

It works the desk's own queue. A report comes from a triage lead that has no
draft yet, highest anomaly score first, or from a story candidate the editor
promoted (--candidates). An editorial comes from a triage lead that has no
editorial yet. Every draft goes through the same drafter and the same insert as
the desk's Draft button, so it lands as an ordinary 'drafting' article at
analysis_tier 'rule_based' and faces the same gates. The agent drafts and
decides nothing: it never signs, approves, exports or publishes, and it never
touches research leads, which have no primary source.

Every draft goes through its Claude step, kept in the ledger
(newsroom.penfield_desk.claude_steps). The step runs by itself on the editor's
own Claude plan (Claude Code, signed in), else with a real ANTHROPIC_API_KEY. Without one it waits for the editor on the desk's [Claude Step —
By Hand] page, which drafts as soon as a good reply is pasted. A step that is
still waiting stays in the agent's queue: --limit caps how many may wait at once
for each kind, so running it again without replies prepares no new ones.
"""

from __future__ import annotations

import argparse
import os
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal

import psycopg
from psycopg.rows import dict_row

from newsroom.harlan_eternity.signoff import DEFAULT_DSN
from newsroom.penfield_desk import claude_steps, lead_drafts
from newsroom.penfield_desk.candidates import CandidateDraftRefused
from newsroom.penfield_desk.claude_drafter import ClaudeDrafter, DraftError
from newsroom.penfield_desk.claude_plan import drafter_for as default_drafter_for
from newsroom.penfield_desk.claude_steps import ClaudeStepPending
from newsroom.penfield_desk.deploy import REPO_ROOT
from newsroom.penfield_desk.manual_drafter import EDITORIAL, REPORT
from newsroom.story_builder import store

DEFAULT_LIMIT: Final = 5
DEFAULT_PRESENTATION: Final = (
    REPO_ROOT / "web_public" / "src" / "data" / "presentation.json"
)

Kind = Literal["report", "editorial"]
Origin = Literal["lead", "candidate"]
Status = Literal["drafted", "waiting", "exists", "skipped", "failed", "planned"]
#: The automatic drafter for a kind, or None when steps are done by hand.
DrafterFor = Callable[[str], ClaudeDrafter | None]


@dataclass(frozen=True, slots=True)
class Job:
    kind: Kind
    origin: Origin
    target: str
    label: str = ""


@dataclass(frozen=True, slots=True)
class Outcome:
    job: Job
    status: Status
    slug: str | None = None
    detail: str = ""
    stem: str | None = None


# --- Choosing work -----------------------------------------------------------


def leads_without_report(
    conn: psycopg.Connection[Any], *, limit: int, min_score: float
) -> list[Job]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT t.record_id, t.anomaly_score, t.public_question
            FROM triage_records t
            WHERE cardinality(t.source_ids) > 0 AND t.anomaly_score >= %s
              AND NOT EXISTS (
                  SELECT 1 FROM articles a WHERE a.triage_record_id = t.record_id
              )
            ORDER BY t.anomaly_score DESC, t.created_at DESC, t.record_id
            LIMIT %s
            """,
            (min_score, limit),
        ).fetchall()
    return [_lead_job(REPORT, row) for row in rows]


def leads_without_editorial(
    conn: psycopg.Connection[Any], *, limit: int, min_score: float
) -> list[Job]:
    tags = {
        str(row[0]).rsplit("-", 1)[-1]
        for row in conn.execute(
            "SELECT slug FROM articles WHERE slug ~ '-ed[0-9a-f]{10}$'"
        ).fetchall()
    }
    jobs: list[Job] = []
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT record_id, anomaly_score, public_question
            FROM triage_records
            WHERE cardinality(source_ids) > 0 AND anomaly_score >= %s
            ORDER BY anomaly_score DESC, created_at DESC, record_id
            """,
            (min_score,),
        )
        for row in rows:
            if len(jobs) >= limit:
                break
            if lead_drafts.editorial_tag(row["record_id"]) not in tags:
                jobs.append(_lead_job(EDITORIAL, row))
    return jobs


def promoted_candidates(conn: psycopg.Connection[Any], *, limit: int) -> list[Job]:
    rows = [
        row
        for row in store.list_candidates(conn)
        if row["decision"] == "promoted" and not row["article_slug"]
    ]
    return [
        Job(REPORT, "candidate", str(row["candidate_id"]), str(row["title"]))
        for row in rows[:limit]
    ]


def _lead_job(kind: Kind, row: dict[str, Any]) -> Job:
    label = str(row.get("public_question") or "").strip()
    score = row.get("anomaly_score")
    if score is not None:
        label = f"score {float(score):.1f}" + (f", {label}" if label else "")
    return Job(kind, "lead", str(row["record_id"]), label)


# --- Waiting steps ------------------------------------------------------------------


def waiting_jobs(conn: psycopg.Connection[Any]) -> list[Job]:
    """Jobs whose Claude step still waits on the editor, oldest first."""
    rows = conn.execute(
        """
        SELECT kind, origin, target_id::text FROM claude_steps
        WHERE state = ANY(%s) ORDER BY created_at
        """,
        (list(claude_steps.WAITING),),
    ).fetchall()
    return [Job(row[0], row[1], row[2]) for row in rows]


# --- Drafting ------------------------------------------------------------------


def draft_job(
    conn: psycopg.Connection[Any],
    job: Job,
    automatic: ClaudeDrafter | None,
    presentation_path: Path,
) -> Outcome:
    """Draft one job through its Claude step. Never raises for a bad draft."""
    try:
        if job.origin == "candidate":
            return _draft_candidate(conn, job, automatic, presentation_path)
        return _draft_lead(conn, job, automatic)
    except ClaudeStepPending as pending:
        return Outcome(
            job,
            "waiting",
            detail=f"/claude-steps/{pending.step.step_id}",
            stem=pending.step.step_id,
        )
    except DraftError as error:
        return Outcome(job, "failed", detail=str(error))


def _draft_lead(
    conn: psycopg.Connection[Any], job: Job, automatic: ClaudeDrafter | None
) -> Outcome:
    record_id = uuid.UUID(job.target)
    lead = lead_drafts.fetch_lead(conn, record_id)
    if lead is None:
        return Outcome(job, "skipped", detail="no such lead")
    existing = (
        lead_drafts.existing_report(conn, record_id)
        if job.kind == REPORT
        else lead_drafts.existing_editorial(conn, record_id)
    )
    if existing is not None:
        return Outcome(job, "exists", slug=existing)
    if not lead_drafts.lead_sources(conn, list(lead["source_ids"])):
        return Outcome(job, "skipped", detail="the lead's sources are not sealed")
    slug = claude_steps.draft_lead(conn, record_id, kind=job.kind, automatic=automatic)
    return Outcome(job, "drafted", slug=slug)


def _draft_candidate(
    conn: psycopg.Connection[Any],
    job: Job,
    automatic: ClaudeDrafter | None,
    presentation_path: Path,
) -> Outcome:
    candidate = store.get_candidate(conn, uuid.UUID(job.target))
    if candidate is None:
        return Outcome(job, "skipped", detail="no such candidate")
    if candidate["article_slug"]:
        return Outcome(job, "exists", slug=str(candidate["article_slug"]))
    try:
        slug = claude_steps.draft_candidate_step(
            conn, uuid.UUID(job.target), presentation_path, automatic=automatic
        )
    except CandidateDraftRefused as refusal:
        return Outcome(job, "skipped", detail=str(refusal))
    return Outcome(job, "drafted", slug=slug)


def plan(
    conn: psycopg.Connection[Any],
    *,
    kinds: Sequence[Kind],
    limit: int,
    min_score: float = 0.0,
    leads: Sequence[str] = (),
    candidates: bool = False,
    queued: Sequence[Job] = (),
) -> list[Job]:
    """The jobs for this run: waiting Claude steps first, then new work.

    Waiting steps count toward each kind's limit.
    """
    jobs: list[Job] = list(dict.fromkeys(queued))
    if leads:
        jobs += [Job(kind, "lead", lead) for kind in kinds for lead in leads]
        return list(dict.fromkeys(jobs))
    for kind in kinds:
        room = max(0, limit - sum(1 for job in queued if job.kind == kind))
        if not room:
            continue
        busy = {job.target for job in queued if job.kind == kind}
        finder = leads_without_report if kind == REPORT else leads_without_editorial
        found = finder(conn, limit=room + len(busy), min_score=min_score)
        jobs += [job for job in found if job.target not in busy][:room]
    if candidates and REPORT in kinds:
        room = max(0, limit - sum(1 for job in queued if job.origin == "candidate"))
        busy = {job.target for job in queued if job.origin == "candidate"}
        found = promoted_candidates(conn, limit=room + len(busy))
        jobs += [job for job in found if job.target not in busy][:room]
    return list(dict.fromkeys(jobs))


def run(
    conn: psycopg.Connection[Any],
    *,
    kinds: Sequence[Kind] = (REPORT,),
    limit: int = DEFAULT_LIMIT,
    min_score: float = 0.0,
    leads: Sequence[str] = (),
    candidates: bool = False,
    dry_run: bool = False,
    drafter_for: DrafterFor = default_drafter_for,
    presentation_path: Path = DEFAULT_PRESENTATION,
) -> list[Outcome]:
    """Draft a batch and return what happened to each job."""
    jobs = plan(
        conn,
        kinds=kinds,
        limit=limit,
        min_score=min_score,
        leads=leads,
        candidates=candidates,
        queued=waiting_jobs(conn),
    )
    if dry_run:
        return [Outcome(job, "planned") for job in jobs]

    drafters: dict[str, ClaudeDrafter | None] = {}
    outcomes: list[Outcome] = []
    for job in jobs:
        if job.kind not in drafters:
            drafters[job.kind] = drafter_for(job.kind)
        outcomes.append(draft_job(conn, job, drafters[job.kind], presentation_path))
    return outcomes


# --- Command line -----------------------------------------------------------------


def report_lines(outcomes: Sequence[Outcome]) -> list[str]:
    lines = []
    for outcome in outcomes:
        job = outcome.job
        what = f"{outcome.status:<8} {job.kind:<9} {job.origin} {job.target[:8]}"
        if outcome.slug:
            what += f"  /?article={outcome.slug}"
        elif outcome.detail:
            what += f"  {outcome.detail}"
        elif job.label:
            what += f"  {job.label[:70]}"
        lines.append(what)
    counts: dict[str, int] = {}
    for outcome in outcomes:
        counts[outcome.status] = counts.get(outcome.status, 0) + 1
    summary = ", ".join(f"{count} {status}" for status, count in counts.items())
    lines.append(f"[Drafting agent] {summary or 'nothing to draft'}")
    if counts.get("waiting"):
        lines.append(
            "By hand: open each waiting step on the desk, copy its packet to "
            "Claude and paste the reply back. A good reply drafts at once."
        )
    if counts.get("drafted"):
        lines.append(
            "Nothing was signed or published. Review each draft on the desk; "
            "signing is yours."
        )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--kind",
        choices=("report", "editorial", "both"),
        default="report",
        help="what to draft (default: report)",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_LIMIT,
        help="leads per kind this run; in hand mode, prompts that may wait at once",
    )
    parser.add_argument(
        "--lead",
        action="append",
        default=[],
        type=uuid.UUID,
        help="draft this lead (repeatable); skips choosing by score",
    )
    parser.add_argument(
        "--candidates",
        action="store_true",
        help="also draft reports from story candidates you promoted",
    )
    parser.add_argument(
        "--min-score", type=float, default=0.0, help="skip leads scored below this"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="list what would be drafted, draft none"
    )
    parser.add_argument(
        "--dsn",
        default=os.environ.get("DATABASE_URL", DEFAULT_DSN),
        help="ledger DSN (default: $DATABASE_URL)",
    )
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    kinds: tuple[Kind, ...] = (
        (REPORT, EDITORIAL) if args.kind == "both" else (args.kind,)
    )

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        if not claude_steps.tables_ready(conn):
            print(
                "claude_steps is missing: apply migrations/014_claude_steps.sql first.",
                file=sys.stderr,
            )
            return 2
        outcomes = run(
            conn,
            kinds=kinds,
            limit=args.limit,
            min_score=args.min_score,
            leads=[str(lead) for lead in args.lead],
            candidates=args.candidates,
            dry_run=args.dry_run,
        )
    for line in report_lines(outcomes):
        print(line)
    return 1 if any(outcome.status == "failed" for outcome in outcomes) else 0


if __name__ == "__main__":
    sys.exit(main())
