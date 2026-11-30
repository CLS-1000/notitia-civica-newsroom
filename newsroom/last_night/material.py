"""Last night's material: the triage leads a broadcast may riff on.

Selection is the World State Brief's (top item per desk family, then score and
recency, under the same caps), over a shorter window. Restricted sources are
left out entirely, and decomposition_receipt["editor_only"] is never read.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg

from newsroom.penfield_desk.fleet import family_of
from newsroom.story_builder.world_state_brief import load_items, select

WINDOW_HOURS: Final = 24
MAX_SEGMENTS: Final = 6
EXCERPT_CHARS: Final = 600


@dataclass(frozen=True, slots=True)
class Material:
    record_id: str
    family: str
    adapter: str
    question: str
    excerpt: str


def from_items(
    items: Iterable[Mapping[str, Any]], limit: int = MAX_SEGMENTS
) -> list[Material]:
    """The broadcast's material from triage rows, restricted sources removed."""
    open_items = [dict(item) for item in items if not item.get("is_restricted")]
    chosen: list[Material] = []
    for item in select(open_items)[:limit]:
        receipt = item.get("decomposition_receipt") or {}
        excerpts = receipt.get("verbatim_excerpts") or {}
        excerpt = " ".join(str(excerpts.get(item["source_id"], "")).split())
        chosen.append(
            Material(
                record_id=f"triage:{item['record_id']}",
                family=family_of(item["subject_domain"]),
                adapter=str(item["adapter_name"]),
                question=str(item.get("public_question") or ""),
                excerpt=excerpt[:EXCERPT_CHARS],
            )
        )
    return chosen


def load(
    conn: psycopg.Connection[Any],
    now: datetime,
    hours: int = WINDOW_HOURS,
    limit: int = MAX_SEGMENTS,
) -> list[Material]:
    """Last night's material from the ledger, read only."""
    return from_items(load_items(conn, now - timedelta(hours=hours)), limit)
