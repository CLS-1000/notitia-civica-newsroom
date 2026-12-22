"""[Tangibles]: a document for each lane before the desk, and for each story after it.

[Lane Brief]   what one lane brought in over a number of days: what the desk took,
               and everything it didn't. Each lane has its own scope, grouping and
               limits; the layout is the same for all of them.
[Story File]   what left the desk: the signed text, both sign-offs, its claims and
               sources, the replies and any corrections.

The desk decides what goes to the public site. These keep the rest within reach.
Both are read from the ledger when opened, printed from the browser, and stay on
the desk: nothing here writes, signs or publishes. A source kept for Editor Eyes
Only is named without its address, so a printed copy can't give it away.

A lane brief starts at the newsroom's intake. What a sibling tool discarded before
handing its records over isn't in this ledger, and the brief says so.

GET /tangibles                 every lane, and every story that left the desk
GET /tangibles/lanes/{key}     one lane's brief (?days=, 1 to 365)
GET /tangibles/stories/{slug}  one story's file
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal

import psycopg
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from psycopg.rows import dict_row

from newsroom.dors_venabili.gatekeeper import split_paragraphs
from newsroom.harlan_eternity.signoff import load_reply_log
from newsroom.penfield_desk import desk_mode
from newsroom.penfield_desk.cockpit import status_badge
from newsroom.penfield_desk.fleet import ENGINES

DEFAULT_DAYS: Final = 7
#: Beyond this many entries in one list, the brief gives the number left out.
LIST_LIMIT: Final = 300
EDITOR_LANE: Final = "editor"


# --- What each lane covers ----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Scope:
    """What makes one lane's brief different from another's."""

    covers: str
    limits: str
    group: Literal["publisher", "subject"] = "publisher"


_DEFAULT_LIMITS: Final = (
    "A record says what its source says. That it is listed here does not make it "
    "true, important or unusual."
)
SCOPES: Final[dict[str, Scope]] = {
    "spec1_importer": Scope(
        "News and official feeds, scored on credibility, volume, velocity and novelty.",
        "News coverage shows that something was reported, not that it happened. "
        "Several outlets carrying one wire story count as one report.",
    ),
    "pdx1_importer": Scope(
        "Civic records from Oregon and Washington: campaign finance, legislation and "
        "public disclosures.",
        "A contribution, a vote and a date that sit close together show timing. They "
        "do not show motive or an agreement.",
        "subject",
    ),
    "proc_track_importer": Scope(
        "Oregon bill histories, replayed step by step against chamber procedure.",
        "A step the rules don't explain can be a clerical entry in the record. It is "
        "not evidence that anyone broke a rule.",
    ),
    "gatepost_importer": Scope(
        "Signed decision records and findings, with their chains checked.",
        "A good signature shows a record hasn't changed since it was sealed. It does "
        "not show the finding is right.",
    ),
    "threat_signal_importer": Scope(
        "Cyber threat reports sorted into escalated, watched or dropped.",
        "A listed weakness is not an attack, and being on a watch list does not mean "
        "anyone was harmed.",
    ),
    "lead_hunter_importer": Scope(
        "Leads collected on a topic the editor chose.",
        "The topic was chosen first, so what turned up says nothing about how common "
        "it is.",
    ),
    "ubik_oregon": Scope(
        "Oregon legislative records.",
        "A bill's status is where it stood when it was read. It may have moved since.",
        "subject",
    ),
    "seldon_civic": Scope(
        "Federal legislation and agency records.",
        "A bill that is introduced or a rule that is proposed is not in force.",
        "subject",
    ),
    "finance_markets": Scope(
        "Treasury, FDIC, CFTC and SEC filings.",
        "A filing or a position shows what was reported. It does not predict a market "
        "and is not investment advice.",
    ),
    "mazer_defense": Scope(
        "Federal defense contracts and oversight reports.",
        "An award is an obligation, not money spent, and a large award is not a "
        "finding of waste.",
    ),
    "klein_biomed": Scope(
        "Health and biomedical records.",
        "One study or recall does not settle a medical question, and nothing here is "
        "medical advice.",
    ),
    "valis_uap": Scope(
        "Witness reports checked against orbits and flight notices.",
        "A report without a match is unexplained by the data the desk had. It is not "
        "evidence of anything beyond that.",
    ),
    "ubik_spectral": Scope(
        "Stories people tell about places.",
        "This is a record of what people say. It is never proof that it happened.",
    ),
    "gnosis_mystic": Scope(
        "What esoteric movements publish about themselves.",
        "A movement's own words show what it says, not whether it is right.",
    ),
    "eschaton_prophecy": Scope(
        "Computed dates that prophecy communities watch.",
        "A date on this calendar was computed. It predicts nothing.",
    ),
    "trantor_antiquity": Scope(
        "Terrain features in survey areas the editor set.",
        "A shape in terrain data may be natural. Only fieldwork can say what it is.",
    ),
    EDITOR_LANE: Scope(
        "Stories the editor found, sourced and approved by hand.",
        "The editor's approval says a story is worth reporting. It does not say the "
        "story is true.",
    ),
}


def scope_of(key: str) -> Scope:
    return SCOPES.get(
        key, Scope("Public records from its own sources.", _DEFAULT_LIMITS)
    )


def lanes() -> dict[str, tuple[str, str]]:
    """Every lane: key -> (its name, the ledger it writes to)."""
    found = {engine.key: (engine.label, str(engine.ledger)) for engine in ENGINES}
    return found | {EDITOR_LANE: ("Editor", "triage")}


# --- The lane brief -------------------------------------------------------------------

#: Where a record is now -> the words the brief uses.
PLACES: Final = {
    "public": "Signed",
    "retracted": "Retracted",
    "desk": "On the desk",
    "waiting": "Waiting",
    "needs_primary_source": "Needs a primary source",
    "dismissed": "Set aside",
    "observed": "Observation",
}
TAKEN: Final = ("public", "retracted", "desk")


@dataclass(slots=True)
class Entry:
    label: str
    place: str
    when: datetime
    subject: str = ""
    why: str = ""
    slug: str | None = None
    source_ids: list[str] = field(default_factory=list)
    #: Addresses of sources that were never sealed (research leads).
    addresses: list[str] = field(default_factory=list)

    @property
    def place_label(self) -> str:
        return PLACES[self.place]


@dataclass(slots=True)
class LaneBrief:
    key: str
    name: str
    scope: Scope
    since: datetime
    until: datetime
    entries: list[Entry]
    sources: list[dict[str, Any]]

    def at(self, *places: str) -> list[Entry]:
        return [entry for entry in self.entries if entry.place in places]

    @property
    def taken(self) -> list[Entry]:
        return self.at(*TAKEN)

    @property
    def excess(self) -> list[tuple[str, list[Entry], int]]:
        """What the desk didn't take, by place: heading, entries shown, number left out."""
        groups = []
        for place in ("waiting", "observed", "needs_primary_source", "dismissed"):
            found = self.at(place)
            if found:
                shown = found[:LIST_LIMIT]
                groups.append((PLACES[place], shown, len(found) - len(shown)))
        return groups

    @property
    def groups(self) -> list[tuple[str, int]]:
        """The lane's records by subject, or by who published them."""
        if self.scope.group == "subject":
            counts = Counter(
                entry.subject.replace("_", " ").capitalize() for entry in self.entries
            )
        else:
            domains = {row["source_id"]: row["domain"] for row in self.sources}
            counts = Counter(
                domain
                for entry in self.entries
                for domain in {
                    *(domains[item] for item in entry.source_ids if item in domains),
                    *map(_host, entry.addresses),
                }
            )
        return counts.most_common(12)


def _host(address: str) -> str:
    from newsroom.harlan_eternity.custody import extract_domain

    try:
        return extract_domain(address)
    except ValueError:
        return "unknown"


def _source_rows(
    conn: psycopg.Connection[Any], source_ids: Iterable[str]
) -> list[dict[str, Any]]:
    """Sealed sources, with the address left out of any kept for Editor Eyes Only."""
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT s.source_id, s.domain, s.tier::text AS tier, s.raw_sha256,
                   s.retrieved_at, r.source_id IS NOT NULL AS restricted,
                   CASE WHEN r.source_id IS NULL THEN s.url END AS url
            FROM source_registry s LEFT JOIN restricted_sources r USING (source_id)
            WHERE s.source_id = ANY(%s) ORDER BY s.source_id
            """,
            (sorted(set(source_ids)),),
        ).fetchall()


def _triage_entries(
    conn: psycopg.Connection[Any], key: str, since: datetime
) -> list[Entry]:
    signed_in = (
        "EXISTS (SELECT 1 FROM desk_admissions d "
        "WHERE d.origin = 'lead' AND d.target_id = t.record_id)"
        if desk_mode.tables_ready(conn)
        else "false"
    )
    with conn.cursor(row_factory=dict_row) as cursor:
        leads = cursor.execute(
            f"""
            SELECT t.public_question, t.public_interest_reason, t.subject_domain,
                   t.source_ids, t.created_at, a.slug, a.headline,
                   a.status::text AS status, {signed_in} AS signed_in
            FROM triage_records t
            LEFT JOIN articles a ON a.triage_record_id = t.record_id
            WHERE t.adapter_name = %s AND t.created_at >= %s
            ORDER BY t.created_at DESC
            """,
            (key, since),
        ).fetchall()
        research = cursor.execute(
            """
            SELECT public_question, subject_domain, failed_reason, status, receipt,
                   created_at
            FROM research_leads
            WHERE adapter_name = %s AND created_at >= %s AND status <> 'promoted'
            ORDER BY created_at DESC
            """,
            (key, since),
        ).fetchall()
    entries = []
    for row in leads:
        if row["status"] == "published":
            place = "public"
        elif row["status"] == "retracted":
            place = "retracted"
        elif row["slug"] or row["signed_in"]:
            place = "desk"
        else:
            place = "waiting"
        entries.append(
            Entry(
                row["headline"] or row["public_question"] or "Untitled record",
                place,
                row["created_at"],
                row["subject_domain"],
                row["public_interest_reason"] or "",
                row["slug"],
                list(row["source_ids"]),
            )
        )
    for row in research:
        artifacts = (row["receipt"] or {}).get("artifacts") or []
        entries.append(
            Entry(
                row["public_question"] or "Untitled record",
                row["status"],
                row["created_at"],
                row["subject_domain"],
                row["failed_reason"],
                addresses=[
                    str(item["origin_url"])
                    for item in artifacts
                    if isinstance(item, dict)
                    and str(item.get("origin_url") or "").startswith(
                        ("https://", "http://")
                    )
                ],
            )
        )
    return entries


def _observation_entries(
    conn: psycopg.Connection[Any], key: str, since: datetime
) -> list[Entry]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT narrative_label, observed_text, source_ids, observed_at
            FROM sociology_telemetry.narrative_observations
            WHERE metrics->'receipt'->>'detector' = %s AND observed_at >= %s
            ORDER BY observed_at DESC
            """,
            (key, since),
        ).fetchall()
    return [
        Entry(
            row["observed_text"][:240],
            "observed",
            row["observed_at"],
            row["narrative_label"],
            source_ids=list(row["source_ids"]),
        )
        for row in rows
    ]


def lane_brief(
    conn: psycopg.Connection[Any], key: str, days: int, now: datetime | None = None
) -> LaneBrief:
    """Everything one lane brought in over the last `days` days."""
    known = lanes()
    if key not in known:
        raise LookupError("no such lane")
    name, ledger = known[key]
    until = now or datetime.now().astimezone()
    since = until - timedelta(days=days)
    read = _observation_entries if ledger == "telemetry" else _triage_entries
    entries = read(conn, key, since)
    ids = [item for entry in entries for item in entry.source_ids]
    return LaneBrief(
        key, name, scope_of(key), since, until, entries, _source_rows(conn, ids)
    )


def lane_totals(
    conn: psycopg.Connection[Any], days: int, now: datetime | None = None
) -> list[LaneBrief]:
    """Every lane that brought something in, busiest first."""
    briefs = [lane_brief(conn, key, days, now) for key in lanes()]
    return sorted(
        (brief for brief in briefs if brief.entries),
        key=lambda brief: len(brief.entries),
        reverse=True,
    )


# --- The story file -------------------------------------------------------------------


def story_file(conn: psycopg.Connection[Any], slug: str) -> dict[str, Any] | None:
    """What left the desk under this slug, or None if nothing signed has it."""
    with conn.cursor(row_factory=dict_row) as cursor:
        article = cursor.execute(
            """
            SELECT a.*, a.status::text AS status_text, t.adapter_name,
                   c.builder
            FROM articles a
            LEFT JOIN triage_records t ON t.record_id = a.triage_record_id
            LEFT JOIN story_candidates c ON c.article_id = a.article_id
            WHERE a.slug = %s AND a.status IN ('published', 'retracted')
            """,
            (slug,),
        ).fetchone()
        if article is None:
            return None
        corrections = cursor.execute(
            """
            SELECT correction_type, original_text, corrected_text, explanation,
                   editor_signature, corrected_at
            FROM article_corrections WHERE article_id = %s
            ORDER BY corrected_at, correction_id
            """,
            (article["article_id"],),
        ).fetchall()
    lane = lanes().get(article["adapter_name"] or "")
    article_id: uuid.UUID = article["article_id"]
    return {
        "article": article,
        "paragraphs": split_paragraphs(article["body_markdown"]),
        "found_by": lane[0]
        if lane
        else "Story builder"
        if article["builder"]
        else article["adapter_name"],
        "first": desk_mode.article_admission(conn, article_id),
        "corrections": corrections,
        "replies": load_reply_log(conn, article_id),
        "sources": _source_rows(conn, article["source_ids"]),
    }


def signed_stories(conn: psycopg.Connection[Any]) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            """
            SELECT slug, headline, status::text AS status, published_at
            FROM articles WHERE status IN ('published', 'retracted')
            ORDER BY published_at DESC NULLS LAST LIMIT 200
            """
        ).fetchall()


# --- Routes -------------------------------------------------------------------------


def register(app: FastAPI, templates: Jinja2Templates) -> None:
    def connect() -> psycopg.Connection[Any]:
        conn = psycopg.connect(app.state.dsn)
        conn.read_only = True
        return conn

    days_param = Query(DEFAULT_DAYS, ge=1, le=365)

    @app.get("/tangibles", response_class=HTMLResponse)
    def index(request: Request, days: int = days_param) -> HTMLResponse:
        with connect() as conn:
            context = {
                "tab": "vault",
                "status": status_badge(app.state.dsn),
                "days": days,
                "briefs": lane_totals(conn, days),
                "stories": signed_stories(conn),
            }
        return templates.TemplateResponse(request, "tangibles.html", context)

    @app.get("/tangibles/lanes/{key}", response_class=HTMLResponse)
    def lane_page(request: Request, key: str, days: int = days_param) -> HTMLResponse:
        with connect() as conn:
            try:
                brief = lane_brief(conn, key, days)
            except LookupError as error:
                raise HTTPException(404, str(error)) from error
        return templates.TemplateResponse(
            request, "tangible_lane.html", {"brief": brief, "days": days}
        )

    @app.get("/tangibles/stories/{slug}", response_class=HTMLResponse)
    def story_page(request: Request, slug: str) -> HTMLResponse:
        with connect() as conn:
            found = story_file(conn, slug)
        if found is None:
            raise HTTPException(404, "no signed story by that name")
        return templates.TemplateResponse(request, "tangible_story.html", found)
