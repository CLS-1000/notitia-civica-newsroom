"""Turn a triage lead into a draft article.

This is the one drafting path the desk's Draft button and the drafting agent
share. A draft lands as an ordinary 'drafting' article at analysis_tier
'rule_based': nothing here signs, approves or publishes. The gates and the
editor's sign-off decide what happens next.

A lead has at most one report, linked through articles.triage_record_id, so the
desk's lead list and Draft button keep working as they always have. An editorial
on the same lead is a second article with no triage_record_id. It is found again
by its slug, which ends in a tag computed from the lead's ID.
"""

from __future__ import annotations

import hashlib
import re
import uuid
from typing import Any, Final

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from newsroom.dors_venabili.gatekeeper import (
    EDITORIAL_BADGE,
    EDITORIAL_LABEL,
    has_editorial_label,
)
from newsroom.penfield_desk import source_roles
from newsroom.penfield_desk.claude_drafter import DraftResult, DraftSource

REPORT_BADGE: Final = "ANALYSIS"


def _stem(headline: str) -> str:
    stem = re.sub(r"[^a-z0-9]+", "-", headline.lower()).strip("-")[:60].strip("-")
    return stem or "draft"


def report_slug(headline: str, record_id: str) -> str:
    digest = hashlib.sha256(record_id.encode()).hexdigest()[:8]
    return f"{_stem(headline)}-{digest}"


def editorial_tag(record_id: uuid.UUID | str) -> str:
    """The slug ending that ties an editorial to its lead."""
    return "ed" + hashlib.sha256(f"editorial:{record_id}".encode()).hexdigest()[:10]


def editorial_slug(headline: str, record_id: uuid.UUID | str) -> str:
    return f"{_stem(headline)}-{editorial_tag(record_id)}"


def labeled_headline(headline: str) -> str:
    """An editorial's headline always carries its label."""
    clean = headline.strip()
    return clean if has_editorial_label(clean) else f"{EDITORIAL_LABEL} {clean}"


def fetch_lead(
    conn: psycopg.Connection[Any], record_id: uuid.UUID
) -> dict[str, Any] | None:
    with conn.cursor(row_factory=dict_row) as cursor:
        return cursor.execute(
            "SELECT * FROM triage_records WHERE record_id = %s", (record_id,)
        ).fetchone()


def lead_sources(
    conn: psycopg.Connection[Any], source_ids: list[str]
) -> list[DraftSource]:
    """The lead's sealed sources, as the drafter receives them."""
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT source_id, url, tier::text AS tier,
                   COALESCE(verbatim_text, '') AS text
            FROM source_registry WHERE source_id = ANY(%s)
            ORDER BY source_id
            """,
            (source_ids,),
        ).fetchall()
    return [
        DraftSource(row["source_id"], row["tier"], row["url"], row["text"])
        for row in rows
    ]


def existing_report(conn: psycopg.Connection[Any], record_id: uuid.UUID) -> str | None:
    row = conn.execute(
        "SELECT slug FROM articles WHERE triage_record_id = %s ORDER BY slug LIMIT 1",
        (record_id,),
    ).fetchone()
    return None if row is None else str(row[0])


def existing_editorial(
    conn: psycopg.Connection[Any], record_id: uuid.UUID
) -> str | None:
    row = conn.execute(
        "SELECT slug FROM articles WHERE slug LIKE %s ORDER BY slug LIMIT 1",
        (f"%-{editorial_tag(record_id)}",),
    ).fetchone()
    return None if row is None else str(row[0])


def _insert(
    conn: psycopg.Connection[Any],
    *,
    slug: str,
    badge: str,
    headline: str,
    lead: dict[str, Any],
    triage_record_id: uuid.UUID | None,
    sources: list[DraftSource],
    draft: DraftResult,
) -> str:
    conn.execute(
        """
        INSERT INTO articles
            (slug, section, badge_type, headline, deck, body_markdown,
             triage_record_id, source_ids, verified_claims,
             uncertainty_disclosures, public_question, public_interest_reason,
             source_roles)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            slug,
            lead["subject_domain"],
            badge,
            headline,
            draft.deck,
            draft.body_markdown,
            triage_record_id,
            [source.source_id for source in sources],
            Jsonb([claim.model_dump() for claim in draft.verified_claims]),
            Jsonb(draft.uncertainty_disclosures),
            lead["public_question"],
            lead["public_interest_reason"],
            Jsonb(
                source_roles.with_defaults(
                    None, ((s.source_id, s.url or "") for s in sources)
                )
            ),
        ),
    )
    return slug


def insert_report(
    conn: psycopg.Connection[Any],
    lead: dict[str, Any],
    sources: list[DraftSource],
    draft: DraftResult,
) -> str:
    """Store a report draft for its lead and return its slug."""
    record_id = lead["record_id"]
    return _insert(
        conn,
        slug=report_slug(draft.headline, str(record_id)),
        badge=REPORT_BADGE,
        headline=draft.headline,
        lead=lead,
        triage_record_id=record_id,
        sources=sources,
        draft=draft,
    )


def insert_editorial(
    conn: psycopg.Connection[Any],
    lead: dict[str, Any],
    sources: list[DraftSource],
    draft: DraftResult,
) -> str:
    """Store an editorial draft for its lead and return its slug."""
    headline = labeled_headline(draft.headline)
    return _insert(
        conn,
        slug=editorial_slug(headline, lead["record_id"]),
        badge=EDITORIAL_BADGE,
        headline=headline,
        lead=lead,
        triage_record_id=None,
        sources=sources,
        draft=draft,
    )
