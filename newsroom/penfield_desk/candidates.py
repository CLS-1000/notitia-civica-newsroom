"""Candidates tab: story candidates the story builder proposed, for the editor.

The editor promotes, holds or kills each one. Only a promoted candidate can be
drafted, and drafting reuses the desk's drafter and lands in the Editorial Desk
as an ordinary 'drafting' article, with the candidate's records attached. From
there the gates and the sign-off decide, exactly as for any other draft.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from newsroom.dors_venabili.gatekeeper import PRIMARY_TIER
from newsroom.penfield_desk import claude_step_pages, claude_steps, source_roles
from newsroom.penfield_desk.claude_drafter import ClaudeDrafter, Drafter, DraftError
from newsroom.penfield_desk.claude_steps import ClaudeStepPending
from newsroom.penfield_desk.cockpit import (
    SERIES_OPTIONS,
    STAGE_OPTIONS,
    save_presentation_entry,
    status_badge,
)
from newsroom.story_builder import drafting, store
from newsroom.story_builder.models import INPUT_LABEL

RECORDS_SHOWN_PER_NUMBER: Final = 40
DECISION_LABELS: Final = {
    "new": "New",
    "promoted": "Promoted",
    "held": "Held",
    "killed": "Killed",
}


def _slug_for(headline: str, candidate_id: uuid.UUID) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", headline.lower()).strip("-")[:60].strip("-")
    digest = hashlib.sha256(f"candidate:{candidate_id}".encode()).hexdigest()[:8]
    return f"{stem or 'draft'}-{digest}"


def records_by_number(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Each number with the records it cites, for display."""
    by_id = {record["record_id"]: record for record in candidate.get("records") or []}
    groups = []
    for number in candidate["numbers"]:
        ids = number["record_ids"]
        groups.append(
            {
                "number": number,
                "records": [
                    by_id[rid] for rid in ids[:RECORDS_SHOWN_PER_NUMBER] if rid in by_id
                ],
                "hidden": max(0, len(ids) - RECORDS_SHOWN_PER_NUMBER),
            }
        )
    return groups


def sources_for(conn: psycopg.Connection[Any], ids: list[str]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT source_id, url, domain, tier::text AS tier, raw_sha256,
                   archive_path, retrieved_at
            FROM source_registry WHERE source_id = ANY(%s) ORDER BY source_id
            """,
            (ids,),
        ).fetchall()


def drafting_sources(
    conn: psycopg.Connection[Any], candidate: dict[str, Any]
) -> list[dict[str, Any]]:
    """The candidate's sources as the drafter needs them.

    For builders in RECORD_TEXT_BUILDERS each source also has its sealed text as
    record_text. A restricted source's text is never read.
    """
    sources = sources_for(conn, list(candidate["source_ids"]))
    if candidate["builder"] not in drafting.RECORD_TEXT_BUILDERS:
        return sources
    texts = dict(
        conn.execute(
            """
            SELECT s.source_id, COALESCE(s.verbatim_text, '')
            FROM source_registry s
            LEFT JOIN restricted_sources r USING (source_id)
            WHERE s.source_id = ANY(%s) AND r.source_id IS NULL
            """,
            (list(candidate["source_ids"]),),
        ).fetchall()
    )
    return [{**s, "record_text": texts.get(s["source_id"], "")} for s in sources]


def badge_for(candidate: dict[str, Any], sources: list[dict[str, Any]]) -> str:
    """FACT BRIEF for one source, or a World State Brief built on primary records."""
    records_only = candidate["builder"] == "world_state_brief" and all(
        source["tier"] == PRIMARY_TIER for source in sources
    )
    return "FACT BRIEF" if len(sources) == 1 or records_only else "ANALYSIS"


class CandidateDraftRefused(Exception):
    """The candidate cannot be drafted as it stands."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def draft_candidate(
    conn: psycopg.Connection[Any],
    candidate: dict[str, Any],
    drafter: Drafter,
    presentation_path: Path,
) -> str:
    """Draft a promoted candidate onto the desk and return the article's slug.

    The desk's Draft button and the drafting agent both come through here. A
    candidate that already has a draft returns that draft. A drafter failure
    raises DraftError and writes nothing.
    """
    if candidate["article_slug"]:
        return str(candidate["article_slug"])
    if candidate["decision"] != "promoted":
        raise CandidateDraftRefused(409, "promote the candidate before drafting it")
    candidate_id = candidate["candidate_id"]
    sources = drafting_sources(conn, candidate)
    if {s["source_id"] for s in sources} != set(candidate["source_ids"]):
        raise CandidateDraftRefused(
            409, "a source of this candidate is not in the ledger"
        )
    draft_sources = drafting.draft_sources(candidate, sources)
    result = drafter.draft(drafting.lead_prompt(candidate), draft_sources)

    slug = _slug_for(result.headline, candidate_id)
    badge = badge_for(candidate, sources)
    with conn.transaction():
        row = conn.execute(
            """
            INSERT INTO articles
                (slug, section, badge_type, headline, deck, body_markdown,
                 source_ids, verified_claims, uncertainty_disclosures,
                 public_question, public_interest_reason, source_roles)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING article_id
            """,
            (
                slug,
                drafting.BUILDER_SECTIONS.get(
                    candidate["builder"], candidate["builder"]
                ),
                badge,
                result.headline,
                result.deck,
                result.body_markdown,
                [s.source_id for s in draft_sources],
                Jsonb([claim.model_dump() for claim in result.verified_claims]),
                Jsonb(
                    drafting.merged_disclosures(
                        candidate, result.uncertainty_disclosures
                    )
                ),
                drafting.public_question(candidate),
                candidate["why_news"],
                Jsonb(
                    source_roles.with_defaults(
                        None, ((s["source_id"], s["url"]) for s in sources)
                    )
                ),
            ),
        ).fetchone()
        assert row is not None
        store.link_article(conn, candidate_id, row[0])
    save_presentation_entry(
        presentation_path, slug, drafting.presentation_entry(candidate)
    )
    return slug


def register(
    app: FastAPI,
    templates: Jinja2Templates,
    *,
    drafter_factory: Callable[[], ClaudeDrafter | None],
    presentation_path: Path,
) -> None:
    series_labels = dict(SERIES_OPTIONS)
    stage_labels = dict(STAGE_OPTIONS)
    templates.env.globals["series_label"] = lambda code: series_labels.get(code, code)
    templates.env.globals["stage_label"] = lambda code: stage_labels.get(code, code)
    templates.env.globals["decision_label"] = lambda code: DECISION_LABELS.get(
        code, code
    )
    templates.env.globals["input_label"] = INPUT_LABEL

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(app.state.dsn, autocommit=True)

    def rows_context(show_killed: bool, notice: str = "") -> dict[str, Any]:
        with connect() as conn:
            rows = store.list_candidates(conn, include_killed=show_killed)
        return {"candidates": rows, "show_killed": show_killed, "notice": notice}

    @app.get("/candidates", response_class=HTMLResponse)
    def candidates_page(request: Request) -> HTMLResponse:
        show_killed = request.query_params.get("killed") == "on"
        context = rows_context(show_killed)
        if request.headers.get("HX-Target") == "candidate-rows":
            return templates.TemplateResponse(request, "_candidate_rows.html", context)
        return templates.TemplateResponse(
            request,
            "candidates.html",
            {"tab": "candidates", "status": status_badge(app.state.dsn), **context},
        )

    @app.get("/candidates/{candidate_id}", response_class=HTMLResponse)
    def candidate_page(request: Request, candidate_id: uuid.UUID) -> HTMLResponse:
        with connect() as conn:
            candidate = store.get_candidate(conn, candidate_id)
            if candidate is None:
                raise HTTPException(404, "no such candidate")
            sources = sources_for(conn, list(candidate["source_ids"]))
            next_box = claude_step_pages.candidate_next_step(
                conn, candidate, len({s["source_id"] for s in sources})
            )
        return templates.TemplateResponse(
            request,
            "candidate.html",
            {
                "next": next_box,
                "tab": "candidates",
                "status": status_badge(app.state.dsn),
                "candidate": candidate,
                "sources": sources,
                "groups": records_by_number(candidate),
                "notes": drafting.caveat_notes(candidate),
            },
        )

    @app.post("/candidates/{candidate_id}/decision", response_class=HTMLResponse)
    async def decide(request: Request, candidate_id: uuid.UUID) -> HTMLResponse:
        form = dict(await request.form())
        decision = str(form.get("decision", ""))
        if decision not in store.DECISIONS:
            raise HTTPException(422, "decision must be promoted, held or killed")
        with connect() as conn:
            if store.get_candidate(conn, candidate_id) is None:
                raise HTTPException(404, "no such candidate")
            changed = store.decide(conn, candidate_id, decision)
        notice = (
            f"Candidate {DECISION_LABELS[decision].lower()}."
            if changed
            else "This candidate already has a draft; it stays promoted."
        )
        show_killed = form.get("killed") == "on"
        return templates.TemplateResponse(
            request, "_candidate_rows.html", rows_context(show_killed, notice)
        )

    @app.post("/candidates/{candidate_id}/draft")
    def draft(candidate_id: uuid.UUID) -> Response:
        with connect() as conn:
            candidate = store.get_candidate(conn, candidate_id)
            if candidate is None:
                raise HTTPException(404, "no such candidate")
            automatic = drafter_factory()
            try:
                if claude_steps.tables_ready(conn):
                    slug = claude_steps.draft_candidate_step(
                        conn, candidate_id, presentation_path, automatic=automatic
                    )
                elif automatic is not None:
                    slug = draft_candidate(
                        conn, candidate, automatic, presentation_path
                    )
                else:
                    raise HTTPException(
                        503, "The by-hand step isn't set up in this ledger yet."
                    )
            except CandidateDraftRefused as refusal:
                raise HTTPException(refusal.status, str(refusal)) from refusal
            except ClaudeStepPending as pending:
                return claude_step_pages.go_to_step(pending.step)
            except DraftError as error:
                raise HTTPException(502, str(error)) from error
        return _go_to(slug)

    def _go_to(slug: str) -> Response:
        return RedirectResponse(
            f"/?article={slug}",
            status_code=303,
            headers={"HX-Redirect": f"/?article={slug}"},
        )
