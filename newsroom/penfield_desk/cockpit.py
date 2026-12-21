"""Master Control Cockpit: the tabs around the 3-pane Editorial Desk.

Fleet Control, Triage Queue, Evidence Vault, and Publish & Deploy, plus the
status badge in the top bar. Everything here reads the ledger except two
actions: starting a harvest and starting a deploy, both of which run on
background threads and report through HTMX polling.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any, Final

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

from newsroom.penfield_desk.deploy import Deployer
from newsroom.penfield_desk.fleet import (
    ENGINE_BY_KEY,
    ENGINES,
    FAMILIES,
    Fleet,
    card,
    domains_in,
    family_of,
    ledger_counts,
)

PAGE_SIZE: Final = 50
RAW_PREVIEW_BYTES: Final = 512 * 1024
HEX_PREVIEW_BYTES: Final = 4096
TIERS: Final = {
    "tier_1_primary": "Tier 1 · Primary",
    "tier_2_secondary": "Tier 2 · Secondary",
    "tier_3_tertiary": "Tier 3 · Tertiary",
    "tier_4_unverified": "Tier 4 · Unverified",
}


SERIES_OPTIONS: Final[tuple[tuple[str, str], ...]] = (
    ("wsb", "World State Brief"),
    ("narr-ops", "Narrative Operations"),
    ("cib", "Civic Intelligence"),
    ("cong-int", "Congressional Intelligence"),
    ("fin", "Financial"),
    ("int", "INT"),
)
# Statuses an editor may put on hold. Published and retracted articles cannot be.
HOLDABLE_STATUSES: Final = ("harvested", "triaged", "drafting", "approved")
SERIES_CODES: Final[frozenset[str]] = frozenset(code for code, _ in SERIES_OPTIONS)

STAGE_OPTIONS: Final[tuple[tuple[str, str], ...]] = (
    ("breaking", "Breaking Signal"),
    ("developing", "Developing Context"),
    ("synthesis", "Verified Synthesis"),
    ("reference", "Living Reference"),
)
STAGE_CODES: Final[frozenset[str]] = frozenset(code for code, _ in STAGE_OPTIONS)


def load_presentation(path: Path) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return raw if isinstance(raw, dict) else {}


def save_presentation_entry(path: Path, slug: str, entry: dict[str, Any]) -> None:
    data = load_presentation(path)
    data[slug] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as tmp:
        tmp.write(payload)
        tmp_path = Path(tmp.name)
    tmp_path.replace(path)


def presentation_warnings(
    articles: list[dict[str, Any]], presentation: dict[str, dict[str, Any]]
) -> list[str]:
    warnings: list[str] = []
    known_threads = {
        str(meta.get("thread")).strip()
        for meta in presentation.values()
        if isinstance(meta, dict) and str(meta.get("thread") or "").strip()
    }
    for article in articles:
        slug = str(article["slug"])
        meta = presentation.get(slug)
        if not isinstance(meta, dict):
            warnings.append(
                f"{slug}: missing entry in presentation.json (will render unlabelled in stream)"
            )
            continue
        series = str(meta.get("series") or "").strip()
        stage = str(meta.get("stage") or "").strip()
        if series not in SERIES_CODES or stage not in STAGE_CODES:
            warnings.append(f"{slug}: incomplete series or stage in presentation.json")
        thread = str(meta.get("thread") or "").strip()
        if thread and thread not in known_threads:
            warnings.append(f"{slug}: unknown thread {thread!r}")
    return warnings


def status_badge(dsn: str) -> dict[str, Any]:
    """The top-bar badge. A down database is shown, never raised."""
    try:
        with (
            psycopg.connect(dsn, autocommit=True, connect_timeout=3) as conn,
            conn.cursor(row_factory=dict_row) as cursor,
        ):
            row = cursor.execute(
                """
                SELECT (SELECT count(*) FROM articles) AS articles,
                       (SELECT count(*) FROM articles
                        WHERE status = 'published') AS published,
                       (SELECT max(created_at) FROM triage_records) AS last_harvest
                """
            ).fetchone()
    except psycopg.Error as error:
        return {"db_ok": False, "db_error": str(error).splitlines()[0][:160]}
    assert row is not None
    last = row["last_harvest"]
    return {
        "db_ok": True,
        "articles": row["articles"],
        "published": row["published"],
        "last_harvest": last.isoformat(timespec="minutes") if last else None,
    }


def _like(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def resolve_blob(archive_root: Path, archive_path: str) -> Path:
    """Locate a sealed blob, refusing any path that leaves the archive root."""
    root = archive_root.resolve()
    blob = (root / archive_path).resolve()
    if not blob.is_relative_to(root):
        raise HTTPException(403, "archive_path escapes the archive root")
    return blob


def raw_view(blob: Path, expected_sha256: str) -> dict[str, Any]:
    """Read a blob from disk and re-check its seal."""
    if not blob.is_file():
        return {"found": False, "path": str(blob)}
    digest = hashlib.sha256()
    size = 0
    head = b""
    with blob.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            if len(head) < RAW_PREVIEW_BYTES:
                head += chunk[: RAW_PREVIEW_BYTES - len(head)]
            digest.update(chunk)
            size += len(chunk)
    actual = digest.hexdigest()
    try:
        text: str | None = head.decode("utf-8")
    except UnicodeDecodeError as error:
        # A multibyte character cut at the preview edge is still text.
        text = (
            head[: error.start].decode("utf-8")
            if size > RAW_PREVIEW_BYTES and error.start > len(head) - 4
            else None
        )
    hex_lines = []
    if text is None:
        sample = head[:HEX_PREVIEW_BYTES]
        for offset in range(0, len(sample), 16):
            row = sample[offset : offset + 16]
            printable = "".join(chr(b) if 32 <= b < 127 else "." for b in row)
            hex_lines.append(f"{offset:08x}  {row.hex(' '):<47}  {printable}")
    return {
        "found": True,
        "path": str(blob),
        "size": size,
        "sha256": actual,
        "seal_ok": actual == expected_sha256,
        "text": text,
        "hex_lines": hex_lines,
        "truncated": size
        > (RAW_PREVIEW_BYTES if text is not None else HEX_PREVIEW_BYTES),
    }


def register(
    app: FastAPI,
    templates: Jinja2Templates,
    *,
    fleet: Fleet,
    deployer: Deployer,
    archive_root: Path,
) -> None:
    app.state.fleet = fleet
    app.state.deployer = deployer
    templates.env.globals["tier_label"] = lambda tier: TIERS.get(tier, tier)
    templates.env.globals["family_of"] = family_of

    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(app.state.dsn, autocommit=True)

    def page(request: Request, name: str, tab: str, **context: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            name,
            {"tab": tab, "status": status_badge(app.state.dsn), **context},
        )

    @app.get("/status", response_class=HTMLResponse)
    def status(request: Request) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "_status.html", {"status": status_badge(app.state.dsn)}
        )

    # --- Fleet ----------------------------------------------------------------

    def cards() -> list[dict[str, Any]]:
        with connect() as conn:
            counts = ledger_counts(conn)
        return [card(engine, fleet, counts) for engine in ENGINES]

    @app.get("/fleet", response_class=HTMLResponse)
    def fleet_page(request: Request) -> HTMLResponse:
        return page(request, "fleet.html", "fleet", cards=cards())

    @app.get("/fleet/{key}", response_class=HTMLResponse)
    def engine_card(request: Request, key: str) -> HTMLResponse:
        engine = ENGINE_BY_KEY.get(key)
        if engine is None:
            raise HTTPException(404, "no such engine")
        with connect() as conn:
            item = card(engine, fleet, ledger_counts(conn))
        return templates.TemplateResponse(request, "_engine_card.html", {"c": item})

    @app.post("/fleet/{key}/run", response_class=HTMLResponse)
    def run_engine(request: Request, key: str) -> HTMLResponse:
        engine = ENGINE_BY_KEY.get(key)
        if engine is None:
            raise HTTPException(404, "no such engine")
        blocker = fleet.blocker(engine)
        if blocker is not None:
            raise HTTPException(409, blocker)
        started = fleet.start(engine)
        with connect() as conn:
            item = card(engine, fleet, ledger_counts(conn))
        item["notice"] = None if started else "A run is already in progress."
        return templates.TemplateResponse(request, "_engine_card.html", {"c": item})

    # --- Triage ---------------------------------------------------------------

    def triage_rows(family: str, min_score: float) -> list[dict[str, Any]]:
        clauses = ["t.anomaly_score >= %s"]
        params: list[Any] = [min_score]
        if family:
            clauses.append("t.subject_domain = ANY(%s)")
            params.append(domains_in(family) or [family.lower()])
        with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                f"""
                SELECT t.record_id, t.adapter_name, t.subject_domain,
                       t.anomaly_score, t.created_at, t.source_ids,
                       t.public_question, a.slug, a.status AS article_status
                FROM triage_records t
                LEFT JOIN articles a ON a.triage_record_id = t.record_id
                WHERE {" AND ".join(clauses)}
                ORDER BY t.anomaly_score DESC, t.created_at DESC
                LIMIT 500
                """,  # clauses are fixed strings; values are bound
                params,
            ).fetchall()

    def triage_filters(request: Request) -> tuple[str, float]:
        family = request.query_params.get("family", "")
        if family and family not in FAMILIES:
            family = ""
        default_min = os.environ.get("PENFIELD_DEFAULT_MIN_SCORE", "0")
        try:
            score = float(request.query_params.get("min_score", default_min))
        except ValueError:
            score = 0.0
        if not math.isfinite(score):
            score = 0.0
        return family, max(0.0, min(100.0, score))

    @app.get("/triage", response_class=HTMLResponse)
    def triage_page(request: Request) -> HTMLResponse:
        family, score = triage_filters(request)
        rows = triage_rows(family, score)
        context = {
            "rows": rows,
            "family": family,
            "min_score": score,
            "families": FAMILIES,
            "research_count": research_count(),
        }
        if (
            request.headers.get("HX-Request")
            and request.headers.get("HX-Target") == "triage-rows"
        ):
            return templates.TemplateResponse(request, "_triage_rows.html", context)
        return page(request, "triage.html", "triage", **context)

    # --- Research queue: leads that still need a primary source ---------------
    # Read-only for publishing: these rows live in research_leads, which nothing
    # on the publish path reads. The only actions here are research and dismiss.

    def research_count() -> int:
        with connect() as conn:
            row = conn.execute(
                "SELECT count(*) FROM research_leads WHERE status = 'needs_primary_source'"
            ).fetchone()
        return int(row[0]) if row else 0

    def research_rows() -> list[dict[str, Any]]:
        with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(
                """
                SELECT lead_id, adapter_name, subject_domain, anomaly_score,
                       failed_gate, failed_reason, public_question, receipt,
                       created_at
                FROM research_leads
                WHERE status = 'needs_primary_source'
                ORDER BY anomaly_score DESC, created_at DESC
                LIMIT 500
                """
            ).fetchall()
        for row in rows:
            artifacts = (row["receipt"] or {}).get("artifacts") or []
            row["sources"] = [
                item["origin_url"]
                for item in artifacts
                if isinstance(item, dict)
                and str(item.get("origin_url") or "").startswith(
                    ("https://", "http://")
                )
            ]
        return rows

    def research_response(request: Request, notice: str = "") -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "_research_rows.html",
            {"rows": research_rows(), "notice": notice},
        )

    @app.get("/triage/research", response_class=HTMLResponse)
    def research_page(request: Request) -> HTMLResponse:
        return page(request, "research.html", "triage", rows=research_rows(), notice="")

    @app.post("/research/{lead_id}/dismiss", response_class=HTMLResponse)
    def dismiss_research_lead(request: Request, lead_id: uuid.UUID) -> HTMLResponse:
        with connect() as conn:
            dismissed = conn.execute(
                """
                UPDATE research_leads SET status = 'dismissed', decided_at = now()
                WHERE lead_id = %s AND status = 'needs_primary_source'
                RETURNING lead_id
                """,
                (lead_id,),
            ).fetchone()
        notice = "Dismissed." if dismissed else "That lead is no longer open."
        return research_response(request, notice)

    @app.get("/triage/{record_id}", response_class=HTMLResponse)
    def triage_detail(request: Request, record_id: uuid.UUID) -> HTMLResponse:
        with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            lead = cursor.execute(
                """
                SELECT t.*, a.slug FROM triage_records t
                LEFT JOIN articles a ON a.triage_record_id = t.record_id
                WHERE t.record_id = %s
                """,
                (record_id,),
            ).fetchone()
            if lead is None:
                raise HTTPException(404, "no such lead")
            from newsroom.penfield_desk.claude_step_pages import lead_next_step

            next_box = lead_next_step(conn, lead)
        return templates.TemplateResponse(
            request, "_lead_detail.html", {"lead": lead, "next": next_box}
        )

    # --- Evidence Vault -------------------------------------------------------

    @app.get("/vault", response_class=HTMLResponse)
    def vault_page(request: Request) -> HTMLResponse:
        query = request.query_params.get("q", "").strip()
        flagged_only = request.query_params.get("flagged") == "on"
        try:
            page_no = max(1, int(request.query_params.get("page", "1")))
        except ValueError:
            page_no = 1
        clauses = ["TRUE"]
        params: list[Any] = []
        if query:
            like = _like(query)
            clauses.append(
                "(s.source_id ILIKE %s OR s.domain ILIKE %s OR s.url ILIKE %s "
                "OR s.raw_sha256 ILIKE %s)"
            )
            params += [like, like, like, like]
        if flagged_only:
            clauses.append("s.tier_review_flagged")
        where = " AND ".join(clauses)
        with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            total_row = cursor.execute(
                f"SELECT count(*) AS n FROM source_registry s WHERE {where}",
                params,
            ).fetchone()
            rows = cursor.execute(
                f"""
                SELECT s.source_id, s.url, s.domain, s.tier, s.raw_sha256,
                       s.retrieved_at, s.tier_review_flagged, s.tier_review_reason,
                       r.reason AS restricted_reason
                FROM source_registry s
                LEFT JOIN restricted_sources r USING (source_id)
                WHERE {where}
                ORDER BY s.tier_review_flagged DESC, s.retrieved_at DESC,
                         s.source_id
                LIMIT %s OFFSET %s
                """,  # clauses are fixed strings; values are bound
                [*params, PAGE_SIZE, (page_no - 1) * PAGE_SIZE],
            ).fetchall()
        total = total_row["n"] if total_row else 0
        context = {
            "rows": rows,
            "q": query,
            "flagged": flagged_only,
            "page": page_no,
            "pages": max(1, math.ceil(total / PAGE_SIZE)),
            "total": total,
        }
        if request.headers.get("HX-Target") == "vault-results":
            return templates.TemplateResponse(request, "_vault_rows.html", context)
        return page(request, "vault.html", "vault", **context)

    @app.get("/vault/{source_id}/raw", response_class=HTMLResponse)
    def vault_raw(request: Request, source_id: str) -> HTMLResponse:
        with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            source = cursor.execute(
                """
                SELECT s.*, r.reason AS restricted_reason
                FROM source_registry s
                LEFT JOIN restricted_sources r USING (source_id)
                WHERE s.source_id = %s
                """,
                (source_id,),
            ).fetchone()
        if source is None:
            raise HTTPException(404, "no such source")
        blob = resolve_blob(archive_root, source["archive_path"])
        return templates.TemplateResponse(
            request,
            "_source_raw.html",
            {"source": source, "raw": raw_view(blob, source["raw_sha256"])},
        )

    # --- Desk items: series, stage, tier, signature, hold ---------------------

    def desk_items() -> list[dict[str, Any]]:
        pres_path = deployer.config.web_public / "src" / "data" / "presentation.json"
        presentation = load_presentation(pres_path)
        series_labels = dict(SERIES_OPTIONS)
        stage_labels = dict(STAGE_OPTIONS)
        with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            rows = cursor.execute(
                """
                SELECT slug, headline, status::text AS status,
                       analysis_tier::text AS analysis_tier, human_approved,
                       editor_name, editorial_proof_hash, signed_at
                FROM articles
                ORDER BY signed_at DESC NULLS FIRST, slug
                """
            ).fetchall()
        for row in rows:
            meta = presentation.get(row["slug"], {})
            row["series"] = series_labels.get(meta.get("series", ""), "")
            row["stage"] = stage_labels.get(meta.get("stage", ""), "")
            row["held"] = row["status"] == "compliance_hold"
            row["live"] = row["status"] == "published"
            row["signed"] = bool(row["editorial_proof_hash"])
            row["can_hold"] = row["status"] in HOLDABLE_STATUSES
            # The hard stop: nothing rule_based is published. Sign-off is the only
            # route that promotes an article to llm_verified, and the ledger
            # trigger refuses 'published' for any other tier.
            row["hard_stop"] = (
                not row["live"] and row["analysis_tier"] != "llm_verified"
            )
        return rows

    def items_response(request: Request, notice: str = "") -> HTMLResponse:
        return templates.TemplateResponse(
            request, "_desk_items.html", {"items": desk_items(), "notice": notice}
        )

    @app.post("/articles/{slug}/hold", response_class=HTMLResponse)
    def hold_article(request: Request, slug: str) -> HTMLResponse:
        with connect() as conn:
            held = conn.execute(
                """
                UPDATE articles SET status = 'compliance_hold'
                WHERE slug = %s AND status::text = ANY(%s)
                RETURNING slug
                """,
                (slug, list(HOLDABLE_STATUSES)),
            ).fetchone()
        notice = f"Held {slug}." if held else f"{slug} cannot be held in its status."
        return items_response(request, notice)

    @app.post("/articles/{slug}/release", response_class=HTMLResponse)
    def release_article(request: Request, slug: str) -> HTMLResponse:
        with connect() as conn:
            released = conn.execute(
                """
                UPDATE articles SET status = 'drafting'
                WHERE slug = %s AND status = 'compliance_hold'
                RETURNING slug
                """,
                (slug,),
            ).fetchone()
        notice = (
            f"Released {slug} to drafting." if released else f"{slug} is not on hold."
        )
        return items_response(request, notice)

    # --- Publish & Deploy -----------------------------------------------------

    def signed_articles() -> list[dict[str, Any]]:
        with connect() as conn, conn.cursor(row_factory=dict_row) as cursor:
            return cursor.execute(
                """
                SELECT slug, headline, section, badge_type, editor_name,
                       editorial_proof_hash, published_at
                FROM articles
                WHERE status = 'published' AND analysis_tier = 'llm_verified'
                ORDER BY published_at DESC NULLS LAST
                """
            ).fetchall()

    def deploy_context() -> dict[str, Any]:
        return {"run": deployer.current, "config": deployer.config}

    @app.get("/publish", response_class=HTMLResponse)
    def publish_page(request: Request) -> HTMLResponse:
        rows = signed_articles()
        pres_path = deployer.config.web_public / "src" / "data" / "presentation.json"
        presentation = load_presentation(pres_path)
        return page(
            request,
            "publish.html",
            "publish",
            articles=rows,
            items=desk_items(),
            presentation=presentation,
            preflight_warnings=presentation_warnings(rows, presentation),
            **deploy_context(),
        )

    @app.post("/publish/deploy", response_class=HTMLResponse)
    def start_deploy(request: Request) -> HTMLResponse:
        started = deployer.start()
        context = {**deploy_context(), "busy": not started}
        return templates.TemplateResponse(request, "_deploy_log.html", context)

    @app.get("/publish/deploy/log", response_class=HTMLResponse)
    def deploy_log(request: Request) -> Response:
        return templates.TemplateResponse(request, "_deploy_log.html", deploy_context())
