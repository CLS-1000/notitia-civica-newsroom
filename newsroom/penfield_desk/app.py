"""Penfield Desk: the local editorial workstation on 127.0.0.1:8000.

There is no login, because the desk is meant for one editor on one machine. Host
and Origin checks stop other websites reaching it through the editor's browser.
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Final

import psycopg
import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from newsroom.dors_venabili.gatekeeper import (
    REPLY_CONTACT_METHODS,
    REPLY_STATUSES,
    REPLY_SUBJECT_TYPES,
    STEELMAN_LEAD,
    GateResult,
    extract_citations,
    has_reply_record,
    is_steelman,
    normalize_text,
    run_all_gates,
    source_review_warnings,
    split_paragraphs,
    verify_grounding,
    verify_right_of_reply_log,
    verify_uncertainty_disclosures,
)
from newsroom.harlan_eternity.signoff import (
    CORRECTION_TYPES,
    DEFAULT_DSN,
    REQUIRED_CHECKS,
    CorrectionError,
    SignOffError,
    allowed_editors,
    load_reply_log,
    load_tier_review_flags,
    missing_checks,
    record_correction,
    sign_and_promote_article,
)
from newsroom.penfield_desk import candidates as candidates_tab
from newsroom.penfield_desk import (
    claude_step_pages,
    claude_steps,
    cockpit,
    desk_mode,
    dossier_desk,
    editor_stories,
    guide,
    lead_drafts,
    source_roles,
    tangibles,
)
from newsroom.penfield_desk.claude_drafter import ClaudeDrafter, DraftError
from newsroom.penfield_desk.claude_plan import automated_drafter, manual_button_drafter
from newsroom.penfield_desk.claude_steps import ClaudeStepPending
from newsroom.penfield_desk.cockpit import (
    SERIES_CODES,
    SERIES_OPTIONS,
    STAGE_CODES,
    STAGE_OPTIONS,
    load_presentation,
    save_presentation_entry,
)
from newsroom.penfield_desk.deploy import DeployConfig, Deployer
from newsroom.penfield_desk.draft_fixer import fix_draft, tidy_draft
from newsroom.penfield_desk.fleet import Fleet
from newsroom.penfield_desk.form_filler import SOURCE_ROLES
from newsroom.penfield_desk.reply_log import ReplyLogError, add_reply, update_reply
from newsroom.story_builder import drafting as candidate_drafting
from newsroom.story_builder import store as candidate_store

HOST: Final = "127.0.0.1"
PORT: Final = int(os.environ.get("PENFIELD_PORT", "8000"))
ALLOWED_HOSTS: Final = [HOST, "localhost"]
ALLOWED_ORIGINS: Final = frozenset(
    {
        f"http://{HOST}:8000",
        "http://localhost:8000",
        f"http://{HOST}:8001",
        "http://localhost:8001",
        f"http://{HOST}:{PORT}",
        f"http://localhost:{PORT}",
    }
)
BADGES: Final = (
    "ANALYSIS",
    "FACT BRIEF",
    "DEEP EXPLAINER",
    "INVESTIGATION",
    "EDITORIAL",
)
EDITABLE_STATUSES: Final = (
    "harvested",
    "triaged",
    "drafting",
    "compliance_hold",
    "approved",
)

_HERE: Final = Path(__file__).parent
REPO_ROOT: Final = _HERE.parents[1]
DEFAULT_RUN_LOG: Final = REPO_ROOT / "data" / "fleet_runs.jsonl"
_SENTENCE: Final = re.compile(r"\S.*?(?:[.!?](?=\s|$)|$)", re.DOTALL)
_TAG_SPLIT: Final = re.compile(r"(\[S-\d+\])")
_QUOTED: Final = re.compile(r'"([^"]+)"')
_WORD: Final = re.compile(r"[a-z0-9$][a-z0-9,.$]*")
# A sealed dataset (a session's full action history, a contributions query) can
# run to megabytes. Its text still backs the quote check, but the viewer and the
# sentence locator skip it; the records a story uses are shown with its candidate.
VIEWER_TEXT_LIMIT: Final = 200_000

#: The automatic drafter when a key is set; None sends the step to the editor.
DrafterFactory = Callable[[], ClaudeDrafter | None]


def connection(request: Request) -> Iterator[psycopg.Connection[Any]]:
    with psycopg.connect(request.app.state.dsn, autocommit=True) as conn:
        yield conn


DbConn = Annotated[psycopg.Connection[Any], Depends(connection)]


class OriginGuardMiddleware:
    """Refuse state-changing requests sent from any other website."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] not in {"GET", "HEAD"}:
            headers = {key: value for key, value in scope["headers"]}
            origin = headers.get(b"origin", b"").decode("latin-1")
            fetch_site = headers.get(b"sec-fetch-site", b"").decode("latin-1")
            if (origin and origin not in ALLOWED_ORIGINS) or fetch_site == "cross-site":
                await Response("cross-origin request refused", 403)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


@dataclass(frozen=True, slots=True)
class Sentence:
    index: int
    text: str
    normalized: str


def split_sentences(text: str) -> list[Sentence]:
    if len(text) > VIEWER_TEXT_LIMIT:
        return []
    return [
        Sentence(index, match.group(), normalize_text(match.group()))
        for index, match in enumerate(_SENTENCE.finditer(text))
    ]


def locate_sentence(claim: str, sentences: list[Sentence]) -> int | None:
    """Return the sentence holding a quote from claim, else the closest in wording."""
    if not sentences:
        return None
    normalized = normalize_text(claim)
    for quote in _QUOTED.findall(normalized):
        for sentence in sentences:
            if quote in sentence.normalized:
                return sentence.index

    words = set(_WORD.findall(normalized.lower()))
    best = max(
        sentences,
        key=lambda item: len(words & set(_WORD.findall(item.normalized.lower()))),
    )
    overlap = words & set(_WORD.findall(best.normalized.lower()))
    return best.index if overlap else None


def _preview_paragraphs(
    body: str, texts: dict[str, str], sentences: dict[str, list[Sentence]]
) -> list[dict[str, Any]]:
    grounding = verify_grounding(body, texts)
    results: list[dict[str, Any]] = []
    for paragraph, status in zip(
        split_paragraphs(body), grounding["paragraphs"], strict=True
    ):
        segments: list[dict[str, Any]] = []
        claim = ""
        for piece in _TAG_SPLIT.split(paragraph):
            if not piece:
                continue
            source_id = piece[1:-1] if _TAG_SPLIT.fullmatch(piece) else None
            if source_id is None:
                claim = piece
                segments.append({"text": piece})
                continue
            known = source_id in texts
            segments.append(
                {
                    "text": piece,
                    "source_id": source_id,
                    "known": known,
                    "sentence": (
                        locate_sentence(claim, sentences.get(source_id, []))
                        if known
                        else None
                    ),
                }
            )
        results.append({"segments": segments, **status})
    return results


def steelman_paragraphs(body: str) -> list[str]:
    """Paragraphs the editor marked as the strongest opposing case."""
    return [
        STEELMAN_LEAD.sub("", paragraph, count=1).strip()
        for paragraph in split_paragraphs(body)
        if is_steelman(paragraph)
    ]


def verified_claims(article: dict[str, Any]) -> list[str]:
    claims = article.get("verified_claims") or []
    return [
        str(item.get("claim", "")) if isinstance(item, dict) else str(item)
        for item in claims
        if item
    ]


def roles_from_form(form: dict[str, Any]) -> dict[str, str]:
    prefix = "role__"
    return {
        key.removeprefix(prefix): str(value)
        for key, value in form.items()
        if key.startswith(prefix) and value in SOURCE_ROLES
    }


def badge_from_form(form: dict[str, Any], article: dict[str, Any]) -> str:
    badge = str(form.get("badge_type", ""))
    return badge if badge in BADGES else str(article["badge_type"])


def disclosures_from_form(form: dict[str, Any], article: dict[str, Any]) -> list[str]:
    """Return one disclosure per non-blank line, or the stored list if absent."""
    return _lines_from_form(form, article, "uncertainty_disclosures")


def subjects_from_form(form: dict[str, Any], article: dict[str, Any]) -> list[str]:
    """Return the named subjects of allegations, one per non-blank line."""
    return _lines_from_form(form, article, "allegation_subjects")


def _lines_from_form(
    form: dict[str, Any], article: dict[str, Any], key: str
) -> list[str]:
    if key not in form:
        return [str(item) for item in article[key]]
    lines = str(form[key]).splitlines()
    return [line.strip() for line in lines if line.strip()]


def confirmed_from_form(form: dict[str, Any]) -> bool:
    return form.get("no_open_questions_confirmed") == "on"


def no_allegations_from_form(form: dict[str, Any]) -> bool:
    return form.get("no_allegations_attested") == "on"


_THREAD_SLUG: Final = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def presentation_from_form(form: dict[str, Any]) -> dict[str, Any] | None:
    series = str(form.get("pres_series", "")).strip()
    stage = str(form.get("pres_stage", "")).strip()
    jurisdiction = str(form.get("pres_jurisdiction", "")).strip().lower()
    raw_topics = str(form.get("pres_topics", ""))
    topics = [
        re.sub(r"[^a-z0-9-]+", "-", item.strip().lower()).strip("-")
        for item in raw_topics.split(",")
        if item.strip()
    ]
    topics = [t for t in topics if t]
    raw_thread = str(form.get("pres_thread", "")).strip().lower()
    thread = raw_thread if raw_thread and _THREAD_SLUG.fullmatch(raw_thread) else None
    if not any(
        [series in SERIES_CODES, stage in STAGE_CODES, jurisdiction, topics, thread]
    ):
        return None
    return {
        "series": series if series in SERIES_CODES else None,
        "stage": stage if stage in STAGE_CODES else None,
        "thread": thread,
        "jurisdiction": jurisdiction or None,
        "topics": topics,
    }


def checks_from_form(form: dict[str, Any]) -> dict[str, bool]:
    return {name: form.get(f"check__{name}") == "on" for name in REQUIRED_CHECKS}


def create_app(
    dsn: str | None = None,
    drafter_factory: DrafterFactory = manual_button_drafter,
    *,
    fleet: Fleet | None = None,
    deployer: Deployer | None = None,
    archive_root: Path | None = None,
    dossier_dir: Path | None = None,
    auto_drafter: DrafterFactory = automated_drafter,
    auto_submit: desk_mode.Submit | None = None,
) -> FastAPI:
    database = dsn or os.environ.get("DATABASE_URL", DEFAULT_DSN)
    app = FastAPI(
        title="Penfield Desk", docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.dsn = database
    app.add_middleware(OriginGuardMiddleware)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)
    app.mount("/static", StaticFiles(directory=_HERE / "static"), name="static")
    templates = Jinja2Templates(directory=_HERE / "templates")
    # Sign-off forms start with the desk's first listed editor filled in.
    templates.env.globals["default_editor"] = lambda: allowed_editors()[0]
    active_deployer = deployer or Deployer(DeployConfig(dsn=database))
    # One token set for the site and the desk: serve the public tokens.css and
    # the fonts it references (its url("../fonts/…") resolves to /fonts/…).
    shared_web = REPO_ROOT / "web_public" / "src"
    app.mount("/shared", StaticFiles(directory=shared_web / "styles"), name="shared")
    app.mount("/fonts", StaticFiles(directory=shared_web / "fonts"), name="fonts")
    presentation_path = (
        active_deployer.config.web_public / "src" / "data" / "presentation.json"
    )
    evidence_root = archive_root or Path(
        os.environ.get("NOTITIA_ARCHIVE_ROOT", REPO_ROOT)
    )
    cockpit.register(
        app,
        templates,
        fleet=fleet or Fleet(database, DEFAULT_RUN_LOG),
        deployer=active_deployer,
        archive_root=evidence_root,
    )
    desk_mode.register(
        app,
        templates,
        auto_desk=desk_mode.AutoDesk(
            database, auto_drafter, presentation_path, auto_submit
        ),
    )
    editor_stories.register(app, templates, archive_root=evidence_root)
    guide.register(app, templates)
    tangibles.register(app, templates)
    claude_step_pages.register(
        app,
        templates,
        automatic=lambda: drafter_factory() or auto_drafter(),
        presentation_path=presentation_path,
    )
    candidates_tab.register(
        app,
        templates,
        drafter_factory=drafter_factory,
        presentation_path=presentation_path,
    )
    dossier_desk.register(
        app,
        templates,
        dossier_dir=dossier_dir
        or Path(
            os.environ.get(
                "FIELD_DOSSIER_DIR", REPO_ROOT / "generated" / "field_dossiers"
            )
        ),
    )

    def fetch_article(conn: psycopg.Connection[Any], slug: str) -> dict[str, Any]:
        with conn.cursor(row_factory=dict_row) as cursor:
            article = cursor.execute(
                "SELECT * FROM articles WHERE slug = %s", (slug,)
            ).fetchone()
        if article is None:
            raise HTTPException(404, "no such article")
        return article

    def fetch_sources(
        conn: psycopg.Connection[Any], source_ids: list[str]
    ) -> list[dict[str, Any]]:
        with conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                """
                SELECT source_id, url, domain, tier, raw_sha256,
                       COALESCE(verbatim_text, '') AS text
                FROM source_registry WHERE source_id = ANY(%s)
                ORDER BY source_id
                """,
                (source_ids,),
            ).fetchall()

    def evaluate(
        conn: psycopg.Connection[Any],
        article: dict[str, Any],
        form: dict[str, Any],
    ) -> dict[str, Any]:
        """Run the gates on the form as it stands, for display only."""
        body = str(form.get("body_markdown", ""))
        sources = fetch_sources(conn, article["source_ids"])
        texts = {item["source_id"]: item["text"] for item in sources}
        tiers = {item["source_id"]: item["tier"] for item in sources}
        replies = load_reply_log(conn, article["article_id"])
        gates: list[GateResult] = run_all_gates(
            headline=str(form.get("headline", "")),
            body=body,
            source_texts=texts,
            roles=roles_from_form(form),
            is_private_person=form.get("is_private_person") == "on",
            right_of_reply_logged=has_reply_record(replies),
            badge_type=badge_from_form(form, article),
            source_tiers=tiers,
        )
        cited = extract_citations(body)
        gates.append(
            GateResult(
                "source_review",
                "Source reliability review",
                warnings=source_review_warnings(
                    cited, load_tier_review_flags(conn, sorted(set(cited)))
                ),
            )
        )
        gates.append(
            GateResult(
                "uncertainty",
                "Uncertainty disclosures",
                verify_uncertainty_disclosures(
                    disclosures_from_form(form, article), confirmed_from_form(form)
                ),
            )
        )
        gates.append(
            GateResult(
                "right_of_reply",
                "Right of reply",
                verify_right_of_reply_log(
                    replies,
                    subjects_from_form(form, article),
                    no_allegations_attested=no_allegations_from_form(form),
                    body=body,
                    badge_type=badge_from_form(form, article),
                ),
            )
        )
        checks = checks_from_form(form)
        unticked = missing_checks(checks)
        # Red means the draft needs work. When only the editor's own tick is missing,
        # the reply gate still blocks signing but is shown as waiting on the editor.
        needs_tick = not gates[-1].passed and not verify_right_of_reply_log(
            replies,
            subjects_from_form(form, article),
            no_allegations_attested=True,
            body=body,
            badge_type=badge_from_form(form, article),
        )
        draft_passes = all(gate.passed for gate in gates[:-1])
        sentences = {key: split_sentences(value) for key, value in texts.items()}
        editable = article["status"] in EDITABLE_STATUSES
        return {
            "article": article,
            "verified": verified_claims(article),
            "uncertain": disclosures_from_form(form, article),
            "steelman": steelman_paragraphs(body),
            "gates": gates,
            "gates_passed": all(gate.passed for gate in gates),
            "needs_tick": needs_tick,
            "only_ticks_left": (
                editable
                and draft_passes
                and (needs_tick or gates[-1].passed)
                and bool(unticked or needs_tick)
            ),
            "can_fix": article["status"] == "drafting" and not draft_passes,
            "unticked": len(unticked) + needs_tick,
            "paragraphs": _preview_paragraphs(body, texts, sentences),
            "can_sign": (
                editable and not unticked and all(gate.passed for gate in gates)
            ),
        }

    def save_form(
        conn: psycopg.Connection[Any], article: dict[str, Any], form: dict[str, Any]
    ) -> None:
        conn.execute(
            """
            UPDATE articles
            SET headline = %s, deck = %s, body_markdown = %s, source_roles = %s,
                badge_type = %s, is_private_person = %s,
                uncertainty_disclosures = %s, no_open_questions_confirmed = %s,
                allegation_subjects = %s, no_allegations_attested = %s
            WHERE article_id = %s AND status = ANY(%s::pub_status_enum[])
            """,
            (
                form.get("headline", ""),
                form.get("deck", ""),
                form.get("body_markdown", ""),
                Jsonb(roles_from_form(form)),
                badge_from_form(form, article),
                form.get("is_private_person") == "on",
                Jsonb(disclosures_from_form(form, article)),
                confirmed_from_form(form),
                Jsonb(subjects_from_form(form, article)),
                no_allegations_from_form(form),
                article["article_id"],
                list(EDITABLE_STATUSES),
            ),
        )
        entry = presentation_from_form(form)
        if entry is not None:
            save_presentation_entry(presentation_path, article["slug"], entry)

    def fetch_corrections(
        conn: psycopg.Connection[Any], article_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        with conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                """
                SELECT correction_type, original_text, corrected_text, explanation,
                       editor_signature, corrected_at
                FROM article_corrections WHERE article_id = %s
                ORDER BY corrected_at, correction_id
                """,
                (article_id,),
            ).fetchall()

    def reply_context(
        conn: psycopg.Connection[Any],
        article: dict[str, Any],
        issues: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        return {
            "article": article,
            "replies": load_reply_log(conn, article["article_id"]),
            "reply_subject_types": REPLY_SUBJECT_TYPES,
            "reply_contact_methods": REPLY_CONTACT_METHODS,
            "reply_statuses": REPLY_STATUSES,
            "reply_issues": list(issues),
            "reply_log_open": article["status"] in EDITABLE_STATUSES,
        }

    @app.get("/", response_class=HTMLResponse)
    def desk(
        request: Request,
        conn: DbConn,
        article: str | None = None,
    ) -> HTMLResponse:
        with conn.cursor(row_factory=dict_row) as cursor:
            leads = cursor.execute(
                """
                SELECT t.record_id, t.adapter_name, t.subject_domain, t.anomaly_score,
                       t.decomposition_receipt, t.source_ids, t.created_at,
                       t.public_question, t.public_interest_reason, a.slug
                FROM triage_records t
                LEFT JOIN articles a ON a.triage_record_id = t.record_id
                ORDER BY t.created_at DESC
                LIMIT 100
                """
            ).fetchall()

        context: dict[str, Any] = {
            "leads": leads,
            "required_checks": REQUIRED_CHECKS,
            "source_roles": SOURCE_ROLES,
            "badges": BADGES,
            "series_options": SERIES_OPTIONS,
            "stage_options": STAGE_OPTIONS,
            "presentation": {},
            "correction_types": CORRECTION_TYPES,
            "article": None,
            "sources": [],
            "tab": "desk",
            "status": cockpit.status_badge(request.app.state.dsn),
        }
        if article is not None:
            row = fetch_article(conn, article)
            sources = fetch_sources(conn, row["source_ids"])
            for source in sources:
                source["sentences"] = split_sentences(source["text"])
                source["large"] = len(source["text"]) > VIEWER_TEXT_LIMIT
                source["length"] = len(source["text"])
            row["source_roles"] = source_roles.with_defaults(
                row["source_roles"], ((s["source_id"], s["url"]) for s in sources)
            )
            form = {
                "headline": row["headline"],
                "body_markdown": row["body_markdown"],
                "badge_type": row["badge_type"],
                "is_private_person": "on" if row["is_private_person"] else "",
                "no_open_questions_confirmed": (
                    "on" if row["no_open_questions_confirmed"] else ""
                ),
                "no_allegations_attested": (
                    "on" if row["no_allegations_attested"] else ""
                ),
                **{f"role__{key}": value for key, value in row["source_roles"].items()},
            }
            context.update(evaluate(conn, row, form))
            context["sources"] = sources
            context["presentation"] = load_presentation(presentation_path).get(
                article, {}
            )
            context["first_signoff"] = desk_mode.article_admission(
                conn, row["article_id"]
            )
            context["corrections"] = fetch_corrections(conn, row["article_id"])
            deploy_config = request.app.state.deployer.config
            context["next"] = guide.story_next_step(
                conn,
                article,
                web_public=deploy_config.web_public,
                target=deploy_config.target,
            )
            context.update(reply_context(conn, row))
            context["lead"] = next(
                (item for item in leads if item["slug"] == article), None
            )
            candidate = candidate_store.candidate_for_article(conn, row["article_id"])
            if candidate is not None:
                context["candidate"] = candidate
                context["candidate_groups"] = candidates_tab.records_by_number(
                    candidate
                )
                context["candidate_notes"] = candidate_drafting.caveat_notes(candidate)
        return templates.TemplateResponse(request, "desk.html", context)

    @app.post("/leads/{record_id}/draft")
    def draft_lead(
        record_id: uuid.UUID,
        conn: DbConn,
    ) -> Response:
        lead = lead_drafts.fetch_lead(conn, record_id)
        if lead is None:
            raise HTTPException(404, "no such lead")
        existing = lead_drafts.existing_report(conn, record_id)
        if existing is not None:
            return _go_to(existing)

        automatic = drafter_factory()
        if not claude_steps.tables_ready(conn):
            # Before migration 014 there is nowhere to keep a by-hand step.
            if automatic is None:
                raise HTTPException(
                    503, "The by-hand step isn't set up in this ledger yet."
                )
            sources = lead_drafts.lead_sources(conn, lead["source_ids"])
            try:
                draft = automatic.draft(lead["paste_ready_prompt"], sources)
            except DraftError as error:
                raise HTTPException(502, str(error)) from error
            return _go_to(lead_drafts.insert_report(conn, lead, sources, draft))
        try:
            slug = claude_steps.draft_lead(conn, record_id, automatic=automatic)
        except ClaudeStepPending as pending:
            return claude_step_pages.go_to_step(pending.step)
        except DraftError as error:
            raise HTTPException(422, str(error)) from error
        return _go_to(slug)

    def _go_to(slug: str) -> Response:
        return RedirectResponse(
            f"/?article={slug}",
            status_code=303,
            headers={"HX-Redirect": f"/?article={slug}"},
        )

    @app.post("/articles/{slug}/preview", response_class=HTMLResponse)
    async def preview(
        request: Request,
        slug: str,
        conn: DbConn,
    ) -> HTMLResponse:
        form = dict(await request.form())
        context = evaluate(conn, fetch_article(conn, slug), form)
        return templates.TemplateResponse(request, "_preview.html", context)

    @app.post("/articles/{slug}/validate", response_class=HTMLResponse)
    async def validate(
        request: Request,
        slug: str,
        conn: DbConn,
    ) -> HTMLResponse:
        form = dict(await request.form())
        context = evaluate(conn, fetch_article(conn, slug), form)
        context["live_update"] = True
        return templates.TemplateResponse(request, "_live.html", context)

    @app.post("/articles/{slug}/save", status_code=204)
    async def save(
        request: Request,
        slug: str,
        conn: DbConn,
    ) -> Response:
        article = fetch_article(conn, slug)
        if article["status"] not in EDITABLE_STATUSES:
            raise HTTPException(409, f"article is {article['status']}")
        save_form(conn, article, dict(await request.form()))
        return Response(status_code=204)

    @app.post("/articles/{slug}/fix")
    async def fix(request: Request, slug: str, conn: DbConn) -> Response:
        """Have the desk fix what it can in a draft. It never ticks or signs."""
        article = fetch_article(conn, slug)
        if article["status"] != "drafting":
            raise HTTPException(409, f"article is {article['status']}")
        save_form(conn, article, dict(await request.form()))

        def work() -> list[str]:
            changed = tidy_draft(conn, slug)
            drafter = auto_drafter()
            if drafter is not None:
                changed += fix_draft(conn, slug, drafter) + tidy_draft(conn, slug)
            return changed

        if not await run_in_threadpool(work):
            raise HTTPException(
                409,
                "The desk couldn't fix this one. Your edits are saved. "
                "The failing checks say what to change.",
            )
        return _go_to(slug)

    @app.post("/articles/{slug}/sign", response_class=HTMLResponse)
    async def sign(
        request: Request,
        slug: str,
        conn: DbConn,
    ) -> HTMLResponse:
        form = dict(await request.form())
        article = fetch_article(conn, slug)
        if article["status"] not in EDITABLE_STATUSES:
            raise HTTPException(409, f"article is {article['status']}")

        state = evaluate(conn, article, form)
        if article["status"] == "compliance_hold":
            context = {
                **state,
                "refused": True,
                "sign_issues": [
                    "This article is on compliance hold. Release it first."
                ],
            }
            return templates.TemplateResponse(
                request, "_live.html", context, status_code=422
            )
        if not state["can_sign"]:
            context = {**state, "refused": True}
            return templates.TemplateResponse(
                request, "_live.html", context, status_code=422
            )

        save_form(conn, article, form)
        body = str(form.get("body_markdown", ""))
        try:
            result = sign_and_promote_article(
                slug,
                body,
                sorted(set(extract_citations(body))),
                str(form.get("editor_name", "")),
                checks_from_form(form),
                conn=conn,
                uncertainty_disclosures=disclosures_from_form(form, article),
                no_open_questions_confirmed=confirmed_from_form(form),
                allegation_subjects=subjects_from_form(form, article),
                no_allegations_attested=no_allegations_from_form(form),
            )
        except SignOffError as error:
            context = {**state, "refused": True, "sign_issues": error.issues}
            return templates.TemplateResponse(
                request, "_live.html", context, status_code=422
            )
        return templates.TemplateResponse(request, "_signed.html", {"result": result})

    @app.post("/articles/{slug}/corrections", response_class=HTMLResponse)
    async def correct(
        request: Request,
        slug: str,
        conn: DbConn,
    ) -> HTMLResponse:
        form = dict(await request.form())
        article = fetch_article(conn, slug)
        issues: list[str] = []
        try:
            record_correction(
                slug,
                str(form.get("correction_type", "")),
                str(form.get("explanation", "")),
                str(form.get("editor_signature", "")),
                original_text=str(form.get("original_text", "")),
                corrected_text=str(form.get("corrected_text", "")),
                conn=conn,
            )
        except CorrectionError as error:
            issues = error.issues
        context = {
            "article": article,
            "correction_types": CORRECTION_TYPES,
            "corrections": fetch_corrections(conn, article["article_id"]),
            "correction_issues": issues,
        }
        return templates.TemplateResponse(
            request, "_corrections.html", context, status_code=422 if issues else 200
        )

    def _reply_response(
        request: Request,
        conn: psycopg.Connection[Any],
        slug: str,
        change: Callable[[dict[str, Any]], None],
    ) -> HTMLResponse:
        article = fetch_article(conn, slug)
        issues: list[str] = []
        try:
            change(article)
        except ReplyLogError as error:
            issues = error.issues
        return templates.TemplateResponse(
            request,
            "_replies.html",
            reply_context(conn, article, tuple(issues)),
            status_code=422 if issues else 200,
        )

    @app.post("/articles/{slug}/replies", response_class=HTMLResponse)
    async def log_reply(request: Request, slug: str, conn: DbConn) -> HTMLResponse:
        form = dict(await request.form())
        return _reply_response(
            request, conn, slug, lambda article: add_reply(conn, article, form)
        )

    @app.post("/articles/{slug}/replies/{reply_id}", response_class=HTMLResponse)
    async def update_reply_status(
        request: Request, slug: str, reply_id: uuid.UUID, conn: DbConn
    ) -> HTMLResponse:
        form = dict(await request.form())
        return _reply_response(
            request,
            conn,
            slug,
            lambda article: update_reply(conn, article, reply_id, form),
        )

    return app


def main() -> None:
    app = create_app()
    try:
        app.state.auto_desk.resume()
    except psycopg.Error as error:
        # A ledger that is down is shown on the page, so the desk still opens.
        print(f"The desk could not read the ledger yet: {error}")
    uvicorn.run(app, host=HOST, port=PORT)


if __name__ == "__main__":
    main()
