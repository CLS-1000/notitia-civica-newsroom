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

With a real ANTHROPIC_API_KEY it drafts through the API. Without one it works
in hand mode: it writes each request to data/manual_drafts (MANUAL_DRAFT_DIR),
and remembers which lead each prompt belongs to in agent_queue.json there. Save
Claude's JSON reply beside a prompt, run the agent again, and it drafts every
request that has a reply. --limit caps how many hand-mode prompts may wait at
once for each kind, so running it again without replies writes no new ones.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final, Literal

import psycopg
from psycopg.rows import dict_row

from newsroom.harlan_eternity.signoff import DEFAULT_DSN
from newsroom.penfield_desk import lead_drafts
from newsroom.penfield_desk.candidates import CandidateDraftRefused, draft_candidate
from newsroom.penfield_desk.claude_drafter import ClaudeDrafter, DraftError
from newsroom.penfield_desk.deploy import REPO_ROOT
from newsroom.penfield_desk.manual_drafter import (
    EDITORIAL,
    MANUAL_DIR,
    REPORT,
    ManualDraftPending,
)
from newsroom.penfield_desk.manual_drafter import drafter_for as default_drafter_for
from newsroom.story_builder import store

DEFAULT_LIMIT: Final = 5
QUEUE_FILE: Final = "agent_queue.json"
DEFAULT_PRESENTATION: Final = (
    REPO_ROOT / "web_public" / "src" / "data" / "presentation.json"
)

Kind = Literal["report", "editorial"]
Origin = Literal["lead", "candidate"]
Status = Literal["drafted", "waiting", "exists", "skipped", "failed", "planned"]
DrafterFor = Callable[[str], ClaudeDrafter]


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


# --- Hand-mode queue -----------------------------------------------------------


def load_queue(path: Path) -> dict[str, Job]:
    """Prompts written in earlier runs, by file stem, that still wait for a reply."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {stem: Job(**fields) for stem, fields in data.items()}


def save_queue(path: Path, queue: dict[str, Job]) -> None:
    if not queue and not path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {stem: asdict(job) for stem, job in sorted(queue.items())}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


# --- Drafting ------------------------------------------------------------------


def draft_job(
    conn: psycopg.Connection[Any],
    job: Job,
    drafter: ClaudeDrafter,
    presentation_path: Path,
) -> Outcome:
    """Draft one job through the desk's own path. Never raises for a bad draft."""
    try:
        if job.origin == "candidate":
            return _draft_candidate(conn, job, drafter, presentation_path)
        return _draft_lead(conn, job, drafter)
    except ManualDraftPending as pending:
        stem = pending.prompt_path.name.removesuffix(".prompt.md")
        return Outcome(job, "waiting", detail=str(pending.prompt_path), stem=stem)
    except DraftError as error:
        return Outcome(job, "failed", detail=str(error))


def _draft_lead(
    conn: psycopg.Connection[Any], job: Job, drafter: ClaudeDrafter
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
    sources = lead_drafts.lead_sources(conn, list(lead["source_ids"]))
    if not sources:
        return Outcome(job, "skipped", detail="the lead's sources are not sealed")
    draft = drafter.draft(lead["paste_ready_prompt"], sources)
    insert = (
        lead_drafts.insert_report
        if job.kind == REPORT
        else lead_drafts.insert_editorial
    )
    return Outcome(job, "drafted", slug=insert(conn, lead, sources, draft))


def _draft_candidate(
    conn: psycopg.Connection[Any],
    job: Job,
    drafter: ClaudeDrafter,
    presentation_path: Path,
) -> Outcome:
    candidate = store.get_candidate(conn, uuid.UUID(job.target))
    if candidate is None:
        return Outcome(job, "skipped", detail="no such candidate")
    if candidate["article_slug"]:
        return Outcome(job, "exists", slug=str(candidate["article_slug"]))
    try:
        slug = draft_candidate(conn, candidate, drafter, presentation_path)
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
    """The jobs for this run: queued hand-mode work first, then new work.

    Waiting hand-mode prompts count toward each kind's limit.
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
    queue_path: Path | None = None,
    presentation_path: Path = DEFAULT_PRESENTATION,
) -> list[Outcome]:
    """Draft a batch and return what happened to each job."""
    path = queue_path or (MANUAL_DIR / QUEUE_FILE)
    queue = load_queue(path)
    jobs = plan(
        conn,
        kinds=kinds,
        limit=limit,
        min_score=min_score,
        leads=leads,
        candidates=candidates,
        queued=list(queue.values()),
    )
    if dry_run:
        return [Outcome(job, "planned") for job in jobs]

    drafters: dict[str, ClaudeDrafter] = {}
    outcomes: list[Outcome] = []
    for job in jobs:
        if job.kind not in drafters:
            drafters[job.kind] = drafter_for(job.kind)
        drafter = drafters[job.kind]
        outcome = draft_job(conn, job, drafter, presentation_path)
        outcomes.append(outcome)
        for stem in [stem for stem, queued in queue.items() if queued == job]:
            del queue[stem]
        if outcome.status == "waiting" and outcome.stem:
            queue[outcome.stem] = job
    save_queue(path, queue)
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
            "Hand mode: give each waiting .prompt.md to Claude, save its JSON reply "
            "beside it with the same name ending .reply.json, then run this again."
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
