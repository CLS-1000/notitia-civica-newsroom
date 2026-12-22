"""Desk pages for the Claude step: the waiting list, one step, copy and paste.

GET  /claude-steps                 every step waiting on the editor, newest first
GET  /claude-steps/{id}            [Claude Step — By Hand]: [Next Step], [Copy Packet],
                                   the paste-back box and the replies so far
GET  /claude-steps/{id}/packet     the exact request, as plain text
POST /claude-steps/{id}/reply      a pasted reply: a good one drafts at once and
                                   opens the draft; a bad one shows what's missing
POST /claude-steps/{id}/run        run the step again by itself, with the key or with
                                   the editor's Claude membership

The pages never sign or publish. A draft made here is an ordinary 'drafting'
article that faces the gates and the editor's sign-off.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import psycopg
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.templating import Jinja2Templates

from newsroom.penfield_desk import claude_steps, lead_drafts, next_step
from newsroom.penfield_desk.claude_drafter import ClaudeDrafter
from newsroom.penfield_desk.claude_plan import ClaudePlanDrafter
from newsroom.penfield_desk.claude_steps import ClaudeStepPending, Step
from newsroom.penfield_desk.cockpit import status_badge
from newsroom.penfield_desk.manual_drafter import SYSTEM_PROMPTS

AutomaticFactory = Callable[[], ClaudeDrafter | None]


def go_to_article(slug: str) -> Response:
    return RedirectResponse(
        f"/?article={slug}",
        status_code=303,
        headers={"HX-Redirect": f"/?article={slug}"},
    )


def go_to_step(step: Step) -> Response:
    href = f"/claude-steps/{step.step_id}"
    return RedirectResponse(href, status_code=303, headers={"HX-Redirect": href})


def record_label(conn: psycopg.Connection[Any], step: Step) -> str:
    if step.origin == "lead":
        row = conn.execute(
            "SELECT public_question FROM triage_records WHERE record_id = %s",
            (uuid.UUID(step.target_id),),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT title FROM story_candidates WHERE candidate_id = %s",
            (uuid.UUID(step.target_id),),
        ).fetchone()
    return str(row[0]) if row and row[0] else ""


def record_href(step: Step) -> str:
    if step.origin == "lead":
        return "/triage"
    return f"/candidates/{step.target_id}"


def lead_next_step(
    conn: psycopg.Connection[Any], lead: dict[str, Any]
) -> next_step.NextStep | None:
    """The box for a lead with no draft yet; None once it has one."""
    if lead.get("slug"):
        return None
    if claude_steps.tables_ready(conn):
        step = claude_steps.latest_step(conn, "lead", str(lead["record_id"]))
        if step is not None and step.waiting:
            return next_step.for_step(step, claude_steps.last_problems(conn, step))
    sources = lead_drafts.lead_sources(conn, list(lead["source_ids"]))
    if len(sources) != len(set(lead["source_ids"])):
        return next_step.NextStep("source_missing")
    return next_step.NextStep("ready_to_draft")


def candidate_next_step(
    conn: psycopg.Connection[Any], candidate: dict[str, Any], sealed: int
) -> next_step.NextStep | None:
    """The box for a candidate with no draft yet; None once it has one."""
    if candidate.get("article_slug"):
        return None
    if candidate["decision"] != "promoted":
        return next_step.NextStep("not_promoted")
    if claude_steps.tables_ready(conn):
        step = claude_steps.latest_step(
            conn, "candidate", str(candidate["candidate_id"])
        )
        if step is not None and step.waiting:
            return next_step.for_step(step, claude_steps.last_problems(conn, step))
    if sealed != len(set(candidate["source_ids"])):
        return next_step.NextStep("source_missing")
    return next_step.NextStep("candidate_ready")


def register(
    app: FastAPI,
    templates: Jinja2Templates,
    *,
    automatic: AutomaticFactory,
    presentation_path: Path,
) -> None:
    templates.env.globals["next_step_box"] = lambda state: next_step.NEXT_STEPS[state]

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(app.state.dsn, autocommit=True)

    def load(conn: psycopg.Connection[Any], step_id: uuid.UUID) -> Step:
        if not claude_steps.tables_ready(conn):
            raise HTTPException(
                503, "The by-hand step isn't set up in this ledger yet."
            )
        step = claude_steps.get_step(conn, step_id)
        if step is None:
            raise HTTPException(404, "no such step")
        return step

    def step_context(
        conn: psycopg.Connection[Any], step: Step, **extra: Any
    ) -> dict[str, Any]:
        problems = claude_steps.last_problems(conn, step)
        newer = None
        if step.state == "out_of_date":
            newer = claude_steps.latest_step(
                conn, step.origin, step.target_id, step.kind
            )
        article_slug = None
        if step.article_id is not None:
            row = conn.execute(
                "SELECT slug FROM articles WHERE article_id = %s",
                (uuid.UUID(step.article_id),),
            ).fetchone()
            article_slug = row[0] if row else None
        return {
            "tab": "desk",
            "status": status_badge(app.state.dsn),
            "step": step,
            "next": next_step.for_step(step, problems),
            "label": record_label(conn, step),
            "record_href": record_href(step),
            "replies": claude_steps.replies(conn, step),
            "newer": newer,
            "article_slug": article_slug,
            "can_run": (drafter := automatic()) is not None,
            "on_plan": isinstance(drafter, ClaudePlanDrafter),
        } | extra

    @app.get("/claude-steps", response_class=HTMLResponse)
    def step_list(request: Request) -> HTMLResponse:
        with connect() as conn:
            ready = claude_steps.tables_ready(conn)
            rows = claude_steps.waiting_steps(conn) if ready else []
            items = []
            for row in rows:
                step = claude_steps._step(row)
                items.append(
                    {
                        "step": step,
                        "label": row["label"],
                        "since": row["updated_at"],
                        "next": next_step.for_step(
                            step, claude_steps.last_problems(conn, step)
                        ),
                    }
                )
        return templates.TemplateResponse(
            request,
            "claude_steps.html",
            {
                "tab": "desk",
                "status": status_badge(app.state.dsn),
                "items": items,
                "ready": ready,
            },
        )

    @app.get("/claude-steps/{step_id}", response_class=HTMLResponse)
    def step_page(request: Request, step_id: uuid.UUID) -> HTMLResponse:
        with connect() as conn:
            step = load(conn, step_id)
            context = step_context(conn, step)
        return templates.TemplateResponse(request, "claude_step.html", context)

    @app.get("/claude-steps/{step_id}/packet", response_class=PlainTextResponse)
    def packet(step_id: uuid.UUID) -> PlainTextResponse:
        with connect() as conn:
            step = load(conn, step_id)
        return PlainTextResponse(step.request_text)

    @app.post("/claude-steps/{step_id}/reply")
    def paste(
        request: Request,
        step_id: uuid.UUID,
        reply: str = Form(""),
        editor_name: str = Form(""),
    ) -> Response:
        with connect() as conn:
            step = load(conn, step_id)
            if step.state == "drafted":
                context = step_context(conn, step)
                if context["article_slug"]:
                    return go_to_article(context["article_slug"])
            if step.state == "out_of_date":
                context = step_context(conn, step, error="out_of_date")
                return templates.TemplateResponse(
                    request, "claude_step.html", context, status_code=409
                )
            if not reply.strip():
                context = step_context(conn, step, error="empty")
                return templates.TemplateResponse(
                    request, "claude_step.html", context, status_code=422
                )
            try:
                step, _checked, slug = claude_steps.paste_reply(
                    conn, step, reply, editor_name, presentation_path
                )
            except ValueError:
                context = step_context(conn, step, error="editor")
                return templates.TemplateResponse(
                    request, "claude_step.html", context, status_code=422
                )
            if slug is not None:
                return go_to_article(slug)
            context = step_context(conn, step)
        return templates.TemplateResponse(
            request, "claude_step.html", context, status_code=422
        )

    @app.post("/claude-steps/{step_id}/run")
    def run_again(step_id: uuid.UUID) -> Response:
        drafter = automatic()
        if drafter is None:
            raise HTTPException(
                409,
                "No key is set and Claude Code isn't installed, so this step is "
                "done by hand.",
            )
        with connect() as conn:
            step = load(conn, step_id)
            drafter.system_prompt = SYSTEM_PROMPTS[step.kind]
            try:
                if step.origin == "lead":
                    slug = claude_steps.draft_lead(
                        conn,
                        uuid.UUID(step.target_id),
                        kind=step.kind,
                        automatic=drafter,
                    )
                else:
                    slug = claude_steps.draft_candidate_step(
                        conn,
                        uuid.UUID(step.target_id),
                        presentation_path,
                        automatic=drafter,
                    )
            except ClaudeStepPending as pending:
                return go_to_step(pending.step)
        return go_to_article(slug)
