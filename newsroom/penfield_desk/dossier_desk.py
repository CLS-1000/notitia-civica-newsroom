"""The Field Dossier side of the Editorial Desk: review, gates and sign-off.

Same three panes as the article desk:
- left: SHA-256 Source Inspector, every sealed payload re-hashed on load;
- centre: Broadsheet Preview and the Claim/Lead Verifier;
- right: dors_venabili dossier gates, the four-check human sign-off, and the
  way to Publish & Deploy (run_publish_sync.py).

Publishing goes only through harlan_eternity.signoff.sign_and_publish_dossier,
and the field_dossier_editions trigger is the final barrier. Nothing on this
page runs a collector or a model.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Final

import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from field_dossier.beats import BEAT_BY_SLUG, BEATS
from field_dossier.editions import broadsheet_path
from newsroom.harlan_eternity.signoff import (
    DOSSIER_REQUIRED_CHECKS,
    SignOffError,
    dossier_review,
    sign_and_publish_dossier,
)
from newsroom.penfield_desk.cockpit import status_badge
from newsroom.penfield_desk.fleet import ENGINE_BY_KEY
from spec1_bridge.adapters.base_adapter import read_artifact_text

PREVIEW_CHARS: Final = 1500
# The broadsheet is our own static HTML; the preview frame still allows no script.
BROADSHEET_CSP: Final = (
    "default-src 'none'; style-src 'unsafe-inline'; img-src data:; "
    "frame-ancestors 'self'; base-uri 'none'; form-action 'none'"
)


def _producer_families(beat_slug: str) -> list[str]:
    """Fleet families a beat draws on, for the edition switcher."""
    families = []
    for producer in BEAT_BY_SLUG[beat_slug].producers:
        engine = ENGINE_BY_KEY.get(producer.key)
        label = f"{engine.label} ({engine.family})" if engine else producer.label
        families.append(label)
    return families


def _source_preview(item: dict[str, Any]) -> str:
    path = Path(str(item.get("archive_path") or ""))
    try:
        raw = path.read_bytes()
    except OSError:
        return ""
    return (read_artifact_text(raw, None) or "")[:PREVIEW_CHARS]


def register(app: FastAPI, templates: Jinja2Templates, *, dossier_dir: Path) -> None:
    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(app.state.dsn)

    def page_context(request: Request, beat: str) -> dict[str, Any]:
        review = dossier_review(beat, dossier_dir)
        edition = review["edition"]
        sources = []
        if edition is not None:
            seen: set[str] = set()
            for record in edition.records:
                for item in record.get("evidence", []):
                    sid = str(item["source_id"])
                    if sid in seen:
                        continue
                    seen.add(sid)
                    sources.append(
                        {
                            **item,
                            "custody": edition.custody.get(sid, "missing"),
                            "record_title": record.get("title", ""),
                            "preview": _source_preview(item),
                        }
                    )
        return {
            "tab": "desk",
            "edition_view": "dossiers",
            "beats": [
                {
                    "slug": b.slug,
                    "title": b.title,
                    "families": _producer_families(b.slug),
                }
                for b in BEATS
            ],
            "beat": BEAT_BY_SLUG[beat],
            "review": review,
            "edition": edition,
            "sources": sources,
            "required_checks": DOSSIER_REQUIRED_CHECKS,
            "status": status_badge(request.app.state.dsn),
        }

    def known(beat: str) -> str:
        if beat not in BEAT_BY_SLUG:
            raise HTTPException(404, "unknown beat")
        return beat

    @app.get("/dossiers", response_class=HTMLResponse)
    def dossiers(request: Request, beat: str = BEATS[0].slug) -> HTMLResponse:
        return templates.TemplateResponse(
            request, "dossiers.html", page_context(request, known(beat))
        )

    @app.get("/dossiers/{beat}/broadsheet", response_class=HTMLResponse)
    def broadsheet(beat: str) -> Response:
        path = broadsheet_path(dossier_dir, known(beat))
        if not path.is_file():
            raise HTTPException(404, "no broadsheet rendered for this beat")
        return HTMLResponse(
            path.read_text(encoding="utf-8"),
            headers={
                "Content-Security-Policy": BROADSHEET_CSP,
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/dossiers/{beat}/sign", response_class=HTMLResponse)
    async def sign(request: Request, beat: str) -> HTMLResponse:
        form = dict(await request.form())
        checks = {
            name: form.get(f"check__{name}") == "on" for name in DOSSIER_REQUIRED_CHECKS
        }
        try:
            with connect() as conn:
                result = sign_and_publish_dossier(
                    known(beat),
                    str(form.get("editor_name", "")),
                    checks,
                    dossier_dir=dossier_dir,
                    conn=conn,
                )
        except SignOffError as refusal:
            return templates.TemplateResponse(
                request,
                "_dossier_signed.html",
                {"issues": refusal.issues, "result": None},
                status_code=422,
            )
        return templates.TemplateResponse(
            request, "_dossier_signed.html", {"issues": [], "result": result}
        )
