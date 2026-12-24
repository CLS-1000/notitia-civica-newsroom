"""[Manual] and [Automated] desk modes.

Manual: the editor starts every step. This is how the desk has always worked and
it is where the desk starts.

Automated: the editor signs a story in ("this belongs on the desk"). The desk
then drafts it through the same Claude step as [Draft], fixes what the checks
catch (draft_fixer) and fills the blanks on its form (form_filler). The editor signs
it out on the Editorial Desk, through the same sign-off and the same gates as in
manual mode.

    first sign-off   desk_admissions: who let the story in, and when
    final sign-off   signoff.sign_and_promote_article, unchanged

Nothing here signs a story out, ticks a human check or publishes. The desk works
on one story at a time in the background. When it can't finish one, the story
waits as 'needs_you' with the reason, and every manual step still works on it.

GET  /desk-mode                       the panel, as a fragment
POST /desk-mode                       switch modes
POST /leads/{id}/sign-in              first sign-off on a lead
POST /candidates/{id}/sign-in         first sign-off on a candidate (promotes it)
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Final, Literal

import psycopg
from fastapi import FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

from newsroom.harlan_eternity.signoff import canonical_editor
from newsroom.penfield_desk import claude_steps, lead_drafts
from newsroom.penfield_desk.candidates import CandidateDraftRefused, sources_for
from newsroom.penfield_desk.claude_drafter import ClaudeDrafter, DraftError
from newsroom.penfield_desk.claude_steps import ClaudeStepPending, Origin
from newsroom.penfield_desk.draft_fixer import fix_draft, tidy_all, tidy_draft
from newsroom.penfield_desk.form_filler import fill_form
from newsroom.penfield_desk.guide import gates_pass
from newsroom.story_builder import store

logger = logging.getLogger(__name__)

Mode = Literal["manual", "automated"]
MANUAL: Final = "manual"
AUTOMATED: Final = "automated"
#: Runs a job later. The desk uses one background thread; tests run it at once.
Submit = Callable[[Callable[[], None]], Any]

NO_CLAUDE: Final = (
    "The desk can't reach Claude by itself: no key is set and Claude Code isn't "
    "installed. Do the Claude step by hand."
)
FORM_BY_HAND: Final = "The draft is ready, but the form is yours to fill in: "
FIXED: Final = "The desk reworded the draft to fix: "


# --- The ledger ---------------------------------------------------------------


def tables_ready(conn: psycopg.Connection[Any]) -> bool:
    """True once migration 015 is applied. Before that the desk is manual."""
    row = conn.execute("SELECT to_regclass('desk_admissions') IS NOT NULL").fetchone()
    return bool(row and row[0])


def current_mode(conn: psycopg.Connection[Any]) -> str:
    if not tables_ready(conn):
        return MANUAL
    row = conn.execute("SELECT mode FROM desk_settings").fetchone()
    return str(row[0]) if row else MANUAL


def set_mode(conn: psycopg.Connection[Any], mode: str) -> None:
    conn.execute(
        """
        INSERT INTO desk_settings (only_row, mode) VALUES (true, %s)
        ON CONFLICT (only_row) DO UPDATE SET mode = excluded.mode, changed_at = now()
        """,
        (mode,),
    )


def admission(
    conn: psycopg.Connection[Any], origin: Origin, target_id: uuid.UUID
) -> dict[str, Any] | None:
    if not tables_ready(conn):
        return None
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT * FROM desk_admissions WHERE origin = %s AND target_id = %s",
            (origin, target_id),
        ).fetchone()


def sign_in(
    conn: psycopg.Connection[Any], origin: Origin, target_id: uuid.UUID, editor: str
) -> bool:
    """Record the first sign-off. True when the desk should start working on it.

    A story is signed in once. Signing in one that 'needs_you' tries again and
    keeps the first signature; one being filled, or done, is left alone.
    """
    row = conn.execute(
        """
        INSERT INTO desk_admissions (origin, target_id, editor_name)
        VALUES (%s, %s, %s)
        ON CONFLICT (origin, target_id) DO UPDATE
            SET state = 'filling', detail = '', updated_at = now()
            WHERE desk_admissions.state = 'needs_you'
        RETURNING admission_id
        """,
        (origin, target_id, editor),
    ).fetchone()
    return row is not None


def _finish(
    conn: psycopg.Connection[Any],
    origin: Origin,
    target_id: uuid.UUID,
    state: str,
    detail: str = "",
    filled: list[str] | None = None,
) -> None:
    conn.execute(
        """
        UPDATE desk_admissions
        SET state = %s, detail = %s, updated_at = now(),
            filled_fields = ARRAY(
                SELECT DISTINCT unnest(filled_fields || %s::text[]) ORDER BY 1
            )
        WHERE origin = %s AND target_id = %s
        """,
        (state, detail, filled or [], origin, target_id),
    )


# --- The work -----------------------------------------------------------------


def fill_story(
    conn: psycopg.Connection[Any],
    origin: Origin,
    target_id: uuid.UUID,
    drafter: ClaudeDrafter | None,
    presentation_path: Path,
) -> None:
    """Draft a signed-in story and get it ready to sign. Records what happened."""
    try:
        if origin == "lead":
            slug = claude_steps.draft_lead(conn, target_id, automatic=drafter)
        else:
            slug = claude_steps.draft_candidate_step(
                conn, target_id, presentation_path, automatic=drafter
            )
    except ClaudeStepPending as pending:
        if drafter is None:
            detail = NO_CLAUDE
        elif pending.step.state == "automatic_failed":
            detail = f"The desk couldn't write the draft: {pending.step.state_detail}."
        else:
            detail = "Claude's draft didn't pass the desk's checks."
        _finish(conn, origin, target_id, "needs_you", detail)
        return
    except (DraftError, CandidateDraftRefused, LookupError) as error:
        _finish(
            conn,
            origin,
            target_id,
            "needs_you",
            f"The desk couldn't write the draft: {error}.",
        )
        return
    if drafter is None:
        _finish(conn, origin, target_id, "filled", FORM_BY_HAND + "no Claude here.")
        return
    # Fix first: the form is then filled in from the words the editor will sign.
    fixed = fix_draft(conn, slug, drafter)
    detail = f"{FIXED}{'; '.join(fixed)}." if fixed else ""
    try:
        filled = fill_form(conn, slug, drafter, presentation_path)
    except DraftError as error:
        tidy_draft(conn, slug)
        detail = f"{FORM_BY_HAND}{error}. {detail}".strip()
        _finish(conn, origin, target_id, "needs_you", detail)
        return
    # Again, now that every source has a role.
    filled += tidy_draft(conn, slug)
    _finish(conn, origin, target_id, "filled", detail, filled)


class AutoDesk:
    """Works through signed-in stories, one at a time, away from the page."""

    def __init__(
        self,
        dsn: str,
        drafter_factory: Callable[[], ClaudeDrafter | None],
        presentation_path: Path,
        submit: Submit | None = None,
    ) -> None:
        self.dsn = dsn
        self.drafter_factory = drafter_factory
        self.presentation_path = presentation_path
        self._submit = submit

    def _run(self, job: Callable[[], None]) -> None:
        if self._submit is None:
            self._submit = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="auto-desk"
            ).submit
        self._submit(job)

    def start(self, origin: Origin, target_id: uuid.UUID) -> None:
        self._run(lambda: self._work(origin, target_id))

    def _work(self, origin: Origin, target_id: uuid.UUID) -> None:
        try:
            with psycopg.connect(self.dsn, autocommit=True) as conn:
                try:
                    fill_story(
                        conn,
                        origin,
                        target_id,
                        self.drafter_factory(),
                        self.presentation_path,
                    )
                except Exception:
                    logger.exception("auto desk: %s %s failed", origin, target_id)
                    _finish(
                        conn,
                        origin,
                        target_id,
                        "needs_you",
                        "Something went wrong on the desk. The log has the details.",
                    )
        except psycopg.Error:
            logger.exception("auto desk: the ledger is unreachable")

    def resume(self) -> int:
        """Tidy the open drafts, and pick up stories left half done at the last close."""
        with psycopg.connect(self.dsn, autocommit=True) as conn:
            tidy_all(conn)
            if not tables_ready(conn):
                return 0
            rows = conn.execute(
                """
                SELECT origin, target_id FROM desk_admissions
                WHERE state = 'filling' ORDER BY signed_in_at
                """
            ).fetchall()
        for origin, target_id in rows:
            self.start(origin, target_id)
        return len(rows)


# --- What the pages show --------------------------------------------------------


_STORIES: Final = """
    SELECT d.origin, d.target_id, d.editor_name, d.signed_in_at, d.state, d.detail,
           coalesce(a.headline, t.public_question, c.title, 'Untitled story') AS label,
           a.slug, a.article_id, a.status::text AS status, a.headline, a.body_markdown,
           a.source_ids, a.source_roles, a.is_private_person, a.badge_type,
           a.uncertainty_disclosures, a.no_open_questions_confirmed,
           a.allegation_subjects
    FROM desk_admissions d
    LEFT JOIN triage_records t ON d.origin = 'lead' AND t.record_id = d.target_id
    LEFT JOIN story_candidates c
           ON d.origin = 'candidate' AND c.candidate_id = d.target_id
    LEFT JOIN articles a
           ON a.article_id = coalesce(
                  c.article_id,
                  (SELECT r.article_id FROM articles r
                   WHERE d.origin = 'lead' AND r.triage_record_id = d.target_id
                   ORDER BY r.slug LIMIT 1))
    WHERE a.status IS NULL OR a.status NOT IN ('published', 'retracted')
    ORDER BY d.signed_in_at DESC LIMIT 100
"""


def desk_view(conn: psycopg.Connection[Any]) -> dict[str, Any]:
    """The mode, and the signed-in stories that are not signed out yet."""
    ready = tables_ready(conn)
    view: dict[str, Any] = {
        "ready": ready,
        "mode": current_mode(conn),
        "filling": [],
        "needs_you": [],
        "waiting": [],
    }
    if not ready:
        return view
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(_STORIES).fetchall()
    for row in rows:
        row["href"] = (
            f"/?article={row['slug']}"
            if row["slug"]
            else f"/stories/{row['target_id']}"
            if row["origin"] == "lead"
            else f"/candidates/{row['target_id']}"
        )
        if row["state"] == "filling":
            view["filling"].append(row)
        elif row["state"] == "needs_you" and not row["slug"]:
            view["needs_you"].append(row)
        else:
            row["passes"] = row["status"] != "compliance_hold" and gates_pass(conn, row)
            view["waiting"].append(row)
    return view


def article_admission(
    conn: psycopg.Connection[Any], article_id: uuid.UUID
) -> dict[str, Any] | None:
    """The first sign-off behind a draft, for the Editorial Desk."""
    if not tables_ready(conn):
        return None
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT d.* FROM desk_admissions d
            WHERE (d.origin = 'lead' AND d.target_id =
                      (SELECT triage_record_id FROM articles WHERE article_id = %(id)s))
               OR (d.origin = 'candidate' AND d.target_id =
                      (SELECT candidate_id FROM story_candidates
                       WHERE article_id = %(id)s))
            """,
            {"id": article_id},
        ).fetchone()


# --- Routes -------------------------------------------------------------------


def register(app: FastAPI, templates: Jinja2Templates, *, auto_desk: AutoDesk) -> None:
    app.state.auto_desk = auto_desk

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(app.state.dsn, autocommit=True)

    def view() -> dict[str, Any]:
        try:
            with connect() as conn:
                return desk_view(conn)
        except psycopg.Error:
            return {"ready": False, "mode": MANUAL}

    def sign_in_view(origin: Origin, target_id: uuid.UUID) -> dict[str, Any]:
        with connect() as conn:
            return {
                "automated": current_mode(conn) == AUTOMATED,
                "admission": admission(conn, origin, target_id),
                "post": f"/{origin}s/{target_id}/sign-in",
            }

    templates.env.globals["desk_view"] = view
    templates.env.globals["sign_in_view"] = sign_in_view

    def is_automated() -> bool:
        with connect() as conn:
            return current_mode(conn) == AUTOMATED

    templates.env.globals["automated"] = is_automated

    @app.get("/desk-mode", response_class=HTMLResponse)
    def panel(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(request, "_desk_mode.html", {})

    @app.post("/desk-mode")
    def switch(request: Request, mode: str = Form("")) -> Response:
        if mode not in (MANUAL, AUTOMATED):
            raise HTTPException(422, "the mode is manual or automated")
        with connect() as conn:
            if not tables_ready(conn):
                raise HTTPException(
                    503, "Automated mode isn't set up in this ledger yet."
                )
            set_mode(conn, mode)
        # The whole page changes with the mode, so load it again.
        return Response(status_code=204, headers={"HX-Refresh": "true"})

    def admit(origin: Origin, target_id: uuid.UUID, editor_name: str) -> None:
        editor = canonical_editor(editor_name)
        if editor is None:
            raise HTTPException(409, "Use the editor name the desk signs with.")
        with connect() as conn:
            if current_mode(conn) != AUTOMATED:
                raise HTTPException(409, "The desk is in manual mode.")
            if not claude_steps.tables_ready(conn):
                raise HTTPException(
                    503, "The Claude step isn't set up in this ledger yet."
                )
            _check(conn, origin, target_id)
            if origin == "candidate":
                store.decide(conn, target_id, "promoted")
            started = sign_in(conn, origin, target_id, editor)
        if started:
            auto_desk.start(origin, target_id)

    def _check(
        conn: psycopg.Connection[Any], origin: Origin, target_id: uuid.UUID
    ) -> None:
        """Refuse a story that doesn't exist, is drafted, or lacks a sealed source."""
        if origin == "lead":
            lead = lead_drafts.fetch_lead(conn, target_id)
            if lead is None:
                raise HTTPException(404, "no such lead")
            wanted = set(lead["source_ids"])
            sealed = {s.source_id for s in lead_drafts.lead_sources(conn, list(wanted))}
            drafted = lead_drafts.existing_report(conn, target_id) is not None
        else:
            candidate = store.get_candidate(conn, target_id)
            if candidate is None:
                raise HTTPException(404, "no such candidate")
            wanted = set(candidate["source_ids"])
            sealed = {s["source_id"] for s in sources_for(conn, list(wanted))}
            drafted = bool(candidate["article_slug"])
        if drafted and admission(conn, origin, target_id) is None:
            raise HTTPException(409, "This story already has a draft on the desk.")
        if not wanted or sealed != wanted:
            raise HTTPException(
                409, "One of this story's sources isn't in the evidence vault."
            )

    app.state.sign_in_story = admit

    @app.post("/leads/{target_id}/sign-in")
    def sign_in_lead(target_id: uuid.UUID, editor_name: str = Form("")) -> Response:
        admit("lead", target_id, editor_name)
        return _back("/triage")

    @app.post("/candidates/{target_id}/sign-in")
    def sign_in_candidate(
        target_id: uuid.UUID, editor_name: str = Form("")
    ) -> Response:
        admit("candidate", target_id, editor_name)
        return _back("/candidates")

    def _back(href: str) -> Response:
        return RedirectResponse(href, status_code=303, headers={"HX-Redirect": href})
