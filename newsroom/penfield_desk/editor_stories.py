"""[Add Story] and [Add Source]: the editor puts a story on the desk by hand.

The editor states the question, lists the sources and approves the story. Each
source is fetched and sealed (or sealed from a file the editor saved), and the
story becomes an ordinary triage lead that is drafted, checked and signed like
any other. Nothing here drafts, signs or publishes.

A story keeps the engine that found it. It can start from:

- a lead in the research queue ("needs primary source"): the editor supplies the
  source it lacked, and the lead moves to triage under its own ID;
- a spec-1 record, by record ID, read from SPEC1_STORE_PATH. It takes the ID the
  spec-1 importer would give it, so a later import doesn't add it twice;
- nothing: the editor found it, and adapter_name is 'editor'.

What the editor's approval decides is that the story is worth reporting. It does
not decide what counts as evidence: the sources face the same authority and
corroboration gates an engine's lead faces, so news coverage alone is refused.

The editor says what each source is. A government host may be called an original
record as it stands. Any other host called an original record, and any source
called an institution's, needs a note saying what it is, and the note is kept
with the lead. The receipt names what found the story and the editor who sourced
and approved it, so neither is mistaken for the other.
"""

from __future__ import annotations

import os
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx
import psycopg
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from starlette.datastructures import UploadFile

from newsroom.harlan_eternity.custody import (
    CustodyError,
    CustodyRecord,
    extract_domain,
    fetch_and_seal_source,
    seal_local_file,
)
from newsroom.harlan_eternity.signoff import canonical_editor, editor_issues
from newsroom.penfield_desk.claude_step_pages import lead_next_step
from newsroom.penfield_desk.cockpit import status_badge
from newsroom.penfield_desk.desk_mode import AUTOMATED, current_mode
from newsroom.penfield_desk.fleet import DOMAIN_FAMILIES
from newsroom.penfield_desk.lead_drafts import existing_report
from spec1_bridge.adapters.base_adapter import read_artifact_text, render_prompt
from spec1_bridge.contracts import SourceArtifact
from spec1_bridge.lead_hunter_importer import source_tier_for as host_tier
from spec1_bridge.moby_runner import INSERT_SOURCE, allocate_source_id
from spec1_bridge.mycroft_triage import (
    AUTHORITATIVE_TIERS,
    MIN_INDEPENDENT_SOURCES,
    independent_publishers,
)
from spec1_bridge.page_content import (
    hollow_page_reason,
    looks_like_html,
    read_main_content,
)
from spec1_bridge.spec1_importer import ADAPTER_NAME as SPEC1_ADAPTER
from spec1_bridge.spec1_importer import SUBJECT_DOMAIN as SPEC1_DOMAIN
from spec1_bridge.spec1_importer import (
    Spec1Record,
    Spec1RecordError,
    parse_record,
    public_interest_for,
    score_record,
)
from spec1_bridge.spec1_importer import classify_source_tier as record_host_tier
from spec1_bridge.spec1_importer import lead_id_for as spec1_lead_id

ADAPTER_NAME: Final = "editor"
ARTIFACT_KIND: Final = "editor_source"
#: Editor's picks sort first. The receipt says it is a pick, not a measurement.
EDITOR_SCORE: Final = 100.0
MAX_SOURCES: Final = 5
PRIMARY: Final = "tier_1_primary"
INSTITUTIONAL: Final = "tier_2_institutional"
SECONDARY: Final = "tier_3_secondary"
SOURCE_KINDS: Final = (
    (PRIMARY, "Original record (law, filing, court paper, dataset, official release)"),
    (INSTITUTIONAL, "Institution (university, research body, established agency)"),
    (SECONDARY, "News coverage"),
)
_TIERS: Final = frozenset(tier for tier, _ in SOURCE_KINDS)
_NAMESPACE: Final = uuid.UUID("6f0b0f0e-6a5b-5b61-9a55-2f1f1e7a4c11")


@dataclass(slots=True)
class SourceEntry:
    """One source as the editor listed it. file is a copy the editor saved."""

    url: str = ""
    tier: str = PRIMARY
    note: str = ""
    file_name: str = ""
    file_type: str = ""
    file_bytes: bytes | None = None


@dataclass(slots=True)
class StoryEntry:
    question: str = ""
    reason: str = ""
    subject_domain: str = "investigations"
    editor_name: str = ""
    approved: bool = False
    sources: list[SourceEntry] = field(default_factory=list)
    #: Where the story started, if an engine found it. At most one is set.
    research_id: str = ""
    spec1_id: str = ""


@dataclass(frozen=True, slots=True)
class Origin:
    """What found the story, and the identity and score the lead takes from it."""

    record_id: uuid.UUID | None = None
    adapter_name: str = ADAPTER_NAME
    subject_domain: str = ""
    score: float = EDITOR_SCORE
    found_by: str = "the editor"
    research_id: uuid.UUID | None = None
    question: str = ""
    reason: str = ""
    urls: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


class StoryRefused(Exception):
    """The story was not added. issues lists every reason in plain words."""

    def __init__(self, issues: list[str]) -> None:
        super().__init__("; ".join(issues))
        self.issues = issues


def spec1_store() -> Path | None:
    raw = os.environ.get("SPEC1_STORE_PATH", "").strip()
    return Path(raw).expanduser() if raw else None


def find_spec1_record(store: Path, record_id: str) -> Spec1Record | None:
    """The latest line for record_id in spec-1's store."""
    found = None
    with store.open("r", encoding="utf-8") as lines:
        for line in lines:
            if record_id not in line:
                continue
            try:
                record = parse_record(line)
            except Spec1RecordError:
                continue
            if record.record_id == record_id:
                found = record
    return found


def _spec1_origin(record_id: str) -> Origin:
    store = spec1_store()
    if store is None:
        raise StoryRefused(
            ["Set SPEC1_STORE_PATH in .env to look up a SPEC-1 record by its ID."]
        )
    try:
        record = find_spec1_record(store, record_id)
    except (OSError, UnicodeDecodeError) as error:
        raise StoryRefused([f"The desk can't read SPEC-1's store: {error}"]) from error
    if record is None:
        raise StoryRefused([f"SPEC-1's store has no record {record_id}."])
    question, reason = public_interest_for(record)
    return Origin(
        record_id=uuid.UUID(spec1_lead_id(record)),
        adapter_name=SPEC1_ADAPTER,
        subject_domain=SPEC1_DOMAIN,
        score=score_record(record),
        found_by=f"SPEC-1 ({record.record_id})",
        question=question,
        reason=reason,
        urls=(record.signal_url,) if record.signal_url else (),
        details={
            "spec1_record_id": record.record_id,
            "spec1_run_id": record.run_id,
            "spec1_analysis_tier": record.analysis_tier,
            "signal_source": record.signal_source,
            "signal_url": record.signal_url,
        },
    )


def _research_origin(conn: psycopg.Connection[Any], lead_id: str) -> Origin:
    gone = StoryRefused(["That research lead is no longer waiting for a source."])
    try:
        key = uuid.UUID(lead_id)
    except ValueError as error:
        raise gone from error
    with conn.cursor(row_factory=dict_row) as cursor:
        row = cursor.execute(
            "SELECT * FROM research_leads WHERE lead_id = %s AND status <> 'dismissed'",
            (key,),
        ).fetchone()
    if row is None:
        raise gone
    artifacts = [
        item
        for item in (row["receipt"] or {}).get("artifacts") or []
        if isinstance(item, dict)
    ]
    engine = (
        "SPEC-1" if row["adapter_name"] == SPEC1_ADAPTER else str(row["adapter_name"])
    )
    return Origin(
        record_id=key,
        adapter_name=row["adapter_name"],
        subject_domain=row["subject_domain"],
        score=row["anomaly_score"],
        found_by=engine,
        research_id=key,
        question=row["public_question"],
        urls=tuple(
            str(item["origin_url"])
            for item in artifacts
            if str(item.get("origin_url") or "").startswith(("https://", "http://"))
        ),
        details={"research_reason": row["failed_reason"], "found_in": artifacts},
    )


def origin_of(conn: psycopg.Connection[Any], entry: StoryEntry) -> Origin:
    if entry.research_id:
        return _research_origin(conn, entry.research_id)
    if entry.spec1_id:
        return _spec1_origin(entry.spec1_id)
    return Origin()


def prefill(origin: Origin, entry: StoryEntry) -> None:
    """Fill what the engine already knows, leaving the editor's words alone."""
    entry.question = entry.question or origin.question
    entry.reason = entry.reason or origin.reason
    if not entry.sources:
        entry.sources = [
            SourceEntry(url=url, tier=PRIMARY if is_record_host(url) else SECONDARY)
            for url in origin.urls[: MAX_SOURCES - 1]
        ]


def is_record_host(url: str) -> bool:
    """A host the newsroom's importers already treat as publishing records."""
    return PRIMARY in {host_tier(url), record_host_tier(url)}


def _needs_note(tier: str, url: str) -> bool:
    return tier == INSTITUTIONAL or (tier == PRIMARY and not is_record_host(url))


def entry_issues(entry: StoryEntry) -> list[str]:
    """Everything wrong with the form, before anything is fetched."""
    issues = []
    if not entry.question.strip():
        issues.append("Write the question this story answers.")
    if not entry.reason.strip():
        issues.append("Say why it matters to the public.")
    from_engine = bool(entry.research_id or entry.spec1_id)
    if not from_engine and entry.subject_domain not in DOMAIN_FAMILIES:
        issues.append("Pick a subject from the list.")
    issues.extend(editor_issues(entry.editor_name))
    if not entry.approved:
        issues.append("Tick the approval box to add the story.")
    if not entry.sources:
        issues.append("List at least one source.")
    urls: set[str] = set()
    publishers: set[str] = set()
    for number, source in enumerate(entry.sources, start=1):
        try:
            publishers.add(extract_domain(source.url))
            host = httpx.URL(source.url).host
        except (ValueError, httpx.InvalidURL):
            host = ""
        if not host:
            issues.append(f"Source {number}: give the full web address (https://...).")
            continue
        if source.url in urls:
            issues.append(f"Source {number} is listed twice.")
        urls.add(source.url)
        if source.tier not in _TIERS:
            issues.append(f"Source {number}: say what kind of source it is.")
        elif _needs_note(source.tier, source.url) and not source.note.strip():
            issues.append(
                f"Source {number}: {host} isn't a government records site, so say "
                "what this source is and why it counts."
            )
    if entry.sources and not issues:
        issues.extend(_bar_issues([s.tier for s in entry.sources], len(publishers)))
    return issues


def _bar_issues(tiers: Sequence[str], publishers: int) -> list[str]:
    """The triage authority and corroboration gates, in plain words."""
    if not AUTHORITATIVE_TIERS.intersection(tiers):
        problem = (
            "News coverage can point the way, but a story needs at least one "
            "original record or institution. Add one."
        )
        return [problem]
    if PRIMARY not in tiers and publishers < MIN_INDEPENDENT_SOURCES:
        wanted = MIN_INDEPENDENT_SOURCES
        return [f"Without an original record, list sources from {wanted} publishers."]
    return []


def lead_id_for(entry: StoryEntry) -> uuid.UUID:
    """The same question and sources are one story, however often they're sent."""
    question = " ".join(entry.question.split()).casefold()
    return uuid.uuid5(
        _NAMESPACE, "\n".join([question, *sorted(s.url for s in entry.sources)])
    )


def _seal(
    source: SourceEntry,
    source_id: str,
    archive_dir: Path,
    transport: httpx.BaseTransport | None,
) -> CustodyRecord:
    if source.file_bytes is None:
        return fetch_and_seal_source(
            source.url,
            source_id,
            source.tier,
            archive_dir=archive_dir,
            transport=transport,
        )
    with tempfile.TemporaryDirectory(prefix="notitia-story-") as folder:
        path = Path(folder) / "upload"
        path.write_bytes(source.file_bytes)
        return seal_local_file(
            path,
            source_id,
            source.tier,
            source.url,
            content_type=source.file_type or "application/octet-stream",
            archive_dir=archive_dir,
        )


def _sealed_text(record: CustodyRecord) -> tuple[str, str | None]:
    """The sealed text and, when it can't support a story, why not."""
    raw = Path(record["archive_path"]).read_bytes()
    text = read_artifact_text(raw, record["content_type"])
    if not text or not text.strip():
        return "", "has no text the desk can read, so nothing in it can be checked"
    text = text.replace("\x00", "")
    if looks_like_html(text, record["content_type"]):
        reason = hollow_page_reason(read_main_content(text))
        if reason is not None:
            return text, reason
    return text, None


def add_story(
    conn: psycopg.Connection[Any],
    entry: StoryEntry,
    archive_root: Path,
    *,
    transport: httpx.BaseTransport | None = None,
) -> uuid.UUID:
    """Seal the sources, write the lead and return its record ID.

    Raises StoryRefused and writes nothing to the ledger unless every source
    seals and holds readable text.
    """
    issues = entry_issues(entry)
    if issues:
        raise StoryRefused(issues)
    origin = origin_of(conn, entry)
    record_id = origin.record_id or lead_id_for(entry)
    if conn.execute(
        "SELECT 1 FROM triage_records WHERE record_id = %s", (record_id,)
    ).fetchone():
        return record_id

    editor = canonical_editor(entry.editor_name)
    assert editor is not None  # entry_issues refused any other name
    root = archive_root.resolve()
    archive_dir = root / "archive" / "warc"
    artifacts: list[SourceArtifact] = []
    texts: dict[str, str] = {}
    for number, source in enumerate(entry.sources, start=1):
        try:
            record = _seal(source, allocate_source_id(conn), archive_dir, transport)
        except (httpx.HTTPError, CustodyError, ValueError, OSError) as error:
            issues.append(
                f"Source {number}: the desk couldn't save {source.url} ({error}). "
                "Save the page or PDF yourself and attach the file."
            )
            continue
        text, problem = _sealed_text(record)
        if problem is not None:
            issues.append(f"Source {number}: the saved copy {problem}.")
            continue
        served = record["final_url"]
        if _needs_note(source.tier, served) and not source.note.strip():
            issues.append(
                f"Source {number}: that address led to {served}, which isn't a "
                "government records site. Say what this source is."
            )
            continue
        texts[record["source_id"]] = text
        artifacts.append(
            SourceArtifact(
                source_id=record["source_id"],
                tier=source.tier,
                origin_url=source.url,
                sha256_hash=record["raw_sha256"],
                raw_payload_path=str(Path(record["archive_path"]).relative_to(root)),
                captured_at=datetime.fromisoformat(record["retrieved_at"]),
                metadata={
                    "kind": ARTIFACT_KIND,
                    "content_type": record["content_type"],
                    "listed_by": editor,
                    "editor_note": source.note.strip(),
                    "final_url": served,
                    "custody": "file supplied by the editor"
                    if source.file_bytes is not None
                    else "fetched by the desk",
                    "file_name": source.file_name,
                },
            )
        )
    if not issues:
        issues = _bar_issues(
            [item.tier for item in artifacts], len(independent_publishers(artifacts))
        )
    if issues:
        raise StoryRefused(issues)

    _write(conn, record_id, entry, origin, editor, artifacts, texts)
    return record_id


def _write(
    conn: psycopg.Connection[Any],
    record_id: uuid.UUID,
    entry: StoryEntry,
    origin: Origin,
    editor: str,
    artifacts: list[SourceArtifact],
    texts: Mapping[str, str],
) -> None:
    question = " ".join(entry.question.split())
    reason = " ".join(entry.reason.split())
    added_at = datetime.now(UTC).isoformat(timespec="seconds")
    receipt = {
        "gates": [
            {
                "gate": "editor_approval",
                "passed": True,
                "reason": f"sourced and approved by {editor}",
            },
            {"gate": "authority", "passed": True, "reason": ""},
            {"gate": "corroboration", "passed": True, "reason": ""},
        ],
        "found_by": origin.found_by,
        "added_by": editor,
        "added_at": added_at,
        "score_note": ""
        if origin.record_id
        else "An editor's pick. No engine scored this story.",
        "origin": dict(origin.details),
        "artifacts": [
            {
                "source_id": item.source_id,
                "kind": ARTIFACT_KIND,
                "tier": item.tier,
                "origin_url": item.origin_url,
                "sha256": item.sha256_hash,
                "captured_at": item.captured_at.isoformat(),
                "metadata": item.metadata,
            }
            for item in artifacts
        ],
    }
    prompt = render_prompt(
        "A story the editor sourced and approved by hand",
        {
            "Found by": origin.found_by,
            "Question": question,
            "Why it matters": reason,
            "Editor's notes on the sources": "; ".join(
                f"{item.source_id}: {item.metadata['editor_note']}"
                for item in artifacts
                if item.metadata["editor_note"]
            )
            or "none",
        },
        artifacts,
        question,
    )
    with conn.transaction():
        for item in artifacts:
            conn.execute(
                INSERT_SOURCE,
                (
                    item.source_id,
                    item.origin_url,
                    extract_domain(item.origin_url),
                    item.tier,
                    item.sha256_hash,
                    item.raw_payload_path,
                    texts[item.source_id],
                    item.captured_at,
                ),
            )
        conn.execute(
            """
            INSERT INTO triage_records
                (record_id, adapter_name, subject_domain, anomaly_score,
                 decomposition_receipt, paste_ready_prompt, source_ids,
                 analysis_tier, public_question, public_interest_reason)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'rule_based', %s, %s)
            ON CONFLICT (record_id) DO NOTHING
            """,
            (
                record_id,
                origin.adapter_name,
                origin.subject_domain or entry.subject_domain,
                origin.score,
                Jsonb(receipt),
                prompt,
                [item.source_id for item in artifacts],
                question,
                reason,
            ),
        )
        if origin.research_id is not None:
            conn.execute(
                """
                UPDATE research_leads SET status = 'promoted', decided_at = now()
                WHERE lead_id = %s AND status = 'needs_primary_source'
                """,
                (origin.research_id,),
            )


async def read_form(request: Request) -> StoryEntry:
    form = await request.form()

    def text(name: str) -> str:
        value = form.get(name, "")
        return value.strip() if isinstance(value, str) else ""

    entry = StoryEntry(
        question=text("question"),
        reason=text("reason"),
        subject_domain=text("subject_domain"),
        editor_name=text("editor_name"),
        approved=text("approved") == "on",
        research_id=text("research_id"),
        spec1_id=text("spec1_id"),
    )
    for number in range(1, MAX_SOURCES + 1):
        upload = form.get(f"file_{number}")
        has_file = isinstance(upload, UploadFile) and bool(upload.filename)
        source = SourceEntry(
            url=text(f"url_{number}"),
            tier=text(f"tier_{number}"),
            note=text(f"note_{number}"),
        )
        if isinstance(upload, UploadFile) and has_file:
            source.file_name = upload.filename or ""
            source.file_type = upload.content_type or ""
            source.file_bytes = await upload.read()
        if source.url or source.note or has_file:
            entry.sources.append(source)
    return entry


def register(
    app: FastAPI,
    templates: Jinja2Templates,
    *,
    archive_root: Path,
    transport: httpx.BaseTransport | None = None,
) -> None:
    def connect() -> psycopg.Connection[Any]:
        return psycopg.connect(app.state.dsn, autocommit=True)

    def form_page(
        request: Request, entry: StoryEntry, issues: list[str], code: int = 200
    ) -> HTMLResponse:
        rows = [*entry.sources]
        rows += [SourceEntry() for _ in range(MAX_SOURCES - len(rows))]
        return templates.TemplateResponse(
            request,
            "add_story.html",
            {
                "tab": "triage",
                "status": status_badge(app.state.dsn),
                "entry": entry,
                "rows": rows,
                "listed": len(entry.sources),
                "kinds": SOURCE_KINDS,
                "domains": sorted(DOMAIN_FAMILIES),
                "issues": issues,
            },
            status_code=code,
        )

    def sign_in_if_automated(record_id: uuid.UUID, editor_name: str) -> None:
        with connect() as conn:
            if current_mode(conn) != AUTOMATED:
                return
            drafted = existing_report(conn, record_id) is not None
        if not drafted:
            app.state.sign_in_story("lead", record_id, editor_name)

    @app.get("/stories/new", response_class=HTMLResponse)
    def new_story(
        request: Request, research: str = "", spec1: str = ""
    ) -> HTMLResponse:
        entry = StoryEntry(research_id=research.strip(), spec1_id=spec1.strip())
        try:
            with connect() as conn:
                origin = origin_of(conn, entry)
        except StoryRefused as refused:
            return form_page(request, StoryEntry(), refused.issues, 422)
        prefill(origin, entry)
        return form_page(request, entry, [])

    @app.post("/stories")
    async def create_story(request: Request) -> Response:
        entry = await read_form(request)

        def save() -> uuid.UUID:
            with connect() as conn:
                return add_story(conn, entry, archive_root, transport=transport)

        try:
            record_id = await run_in_threadpool(save)
        except StoryRefused as refused:
            return form_page(request, entry, refused.issues, 422)
        # In automated mode the approval on this form is the first sign-off.
        await run_in_threadpool(sign_in_if_automated, record_id, entry.editor_name)
        return RedirectResponse(f"/stories/{record_id}", status_code=303)

    @app.get("/stories/{record_id}", response_class=HTMLResponse)
    def story_page(request: Request, record_id: uuid.UUID) -> HTMLResponse:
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
                raise HTTPException(404, "no such story")
            next_box = lead_next_step(conn, lead)
        return templates.TemplateResponse(
            request,
            "story.html",
            {
                "tab": "triage",
                "status": status_badge(app.state.dsn),
                "lead": lead,
                "next": next_box,
            },
        )
