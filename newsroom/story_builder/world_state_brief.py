"""Weekly World State Brief candidate from spec-1 leads in the ledger.

Every triage record is rule_based in the ledger by design: that marks how it
came in, not whether it was checked. So this builder does not filter on it.
It picks spec-1 items by score, recency and topic, and each one is carried as
unverified input until the desk drafts, checks and signs the brief.

spec-1's own tier, schema version and any human verdict are read from the
provenance the bridge keeps in decomposition_receipt and shown per item.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg
from psycopg.rows import dict_row

from newsroom.story_builder.models import Candidate, Number, RecordRef
from newsroom.story_builder.triggers import pattern

BUILDER: Final = "world_state_brief"
ADAPTER: Final = "spec1_importer"
WINDOW_DAYS: Final = 7
MAX_ITEMS: Final = 8
MAX_PER_TOPIC: Final = 2
MIN_ITEMS: Final = 2


def _spec1_meta(receipt: dict[str, Any]) -> dict[str, Any]:
    for artifact in receipt.get("artifacts") or []:
        meta = artifact.get("metadata") or {}
        if meta.get("engine") == "spec-1":
            return meta
    return {}


def _topic(meta: dict[str, Any]) -> str:
    return str(
        meta.get("spec1_classification") or meta.get("signal_source") or "unclassified"
    )


def load_items(conn: psycopg.Connection[Any], since: datetime) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT t.record_id, t.anomaly_score, t.created_at, t.source_ids,
                   t.decomposition_receipt, t.public_question,
                   s.source_id, s.tier::text AS tier, s.url, s.raw_sha256
            FROM triage_records t
            JOIN source_registry s ON s.source_id = t.source_ids[1]
            WHERE t.adapter_name = %s AND t.created_at >= %s
            """,
            (ADAPTER, since),
        ).fetchall()
    return rows


def select(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Highest score first, newest first on ties, at most MAX_PER_TOPIC per topic."""
    ordered = sorted(
        items,
        key=lambda i: (
            -i["anomaly_score"],
            -i["created_at"].timestamp(),
            str(i["record_id"]),
        ),
    )
    per_topic: dict[str, int] = defaultdict(int)
    chosen: list[dict[str, Any]] = []
    for item in ordered:
        topic = _topic(_spec1_meta(item["decomposition_receipt"]))
        if per_topic[topic] >= MAX_PER_TOPIC:
            continue
        per_topic[topic] += 1
        chosen.append(item)
        if len(chosen) >= MAX_ITEMS:
            break
    return chosen


def build(
    conn: psycopg.Connection[Any], now: datetime, window_days: int = WINDOW_DAYS
) -> Candidate | None:
    """The week's brief candidate, or None if fewer than MIN_ITEMS items qualify."""
    since = now - timedelta(days=window_days)
    chosen = select(load_items(conn, since))
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for item in chosen:
        groups[_topic(_spec1_meta(item["decomposition_receipt"]))].append(item)
    if len(chosen) < MIN_ITEMS or not pattern({"week": chosen}, MIN_ITEMS):
        return None

    records: list[RecordRef] = []
    for item in chosen:
        meta = _spec1_meta(item["decomposition_receipt"])
        excerpts = item["decomposition_receipt"].get("verbatim_excerpts") or {}
        records.append(
            RecordRef(
                record_id=f"triage:{item['record_id']}",
                source_id=item["source_id"],
                tier=item["tier"],
                label=(
                    f"score {item['anomaly_score']:.1f} · {item['created_at']:%Y-%m-%d} · "
                    f"{_topic(meta)} · {item['public_question'] or meta.get('signal_source', '')}"
                ),
                excerpt=str(excerpts.get(item["source_id"], "")),
                provenance={
                    "row_key": f"triage_records.record_id={item['record_id']}",
                    "spec1_record_id": meta.get("spec1_record_id"),
                    "spec1_analysis_tier": meta.get("spec1_analysis_tier")
                    or "not carried",
                    "spec1_schema_version": meta.get("spec1_schema_version"),
                    "human_verdict": meta.get("human_verdict"),
                    "input": "unverified input",
                },
            )
        )
    all_ids = tuple(r.record_id for r in records)
    by_item = {str(i["record_id"]): f"triage:{i['record_id']}" for i in chosen}
    numbers = [
        Number(
            "items",
            f"spec-1 items selected from the last {window_days} days",
            len(chosen),
            "items",
            all_ids,
            f"top by score, newest on ties, at most {MAX_PER_TOPIC} per topic",
        ),
    ]
    for topic, items in sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        numbers.append(
            Number(
                f"topic:{topic}",
                f"Items on {topic}",
                len(items),
                "items",
                tuple(by_item[str(i["record_id"])] for i in items),
            )
        )
    return Candidate(
        key=f"{BUILDER}:{since:%Y-%m-%d}:{now:%Y-%m-%d}:" + ",".join(sorted(by_item)),
        builder=BUILDER,
        trigger_kind="pattern",
        series="wsb",
        stage="developing",
        title=f"World State Brief, week ending {now:%B %-d, %Y}",
        why_news=(
            f"{len(chosen)} spec-1 leads from the last {window_days} days across "
            f"{len(groups)} topic(s), picked by score, recency and topic for this week's brief."
        ),
        question="What changed in the world this week that the sealed sources can confirm?",
        numbers=numbers,
        records=records,
        source_ids=sorted({r.source_id for r in records}),
        jurisdiction="world",
        topics=["world-state-brief"],
        thread=f"wsb-{now:%Y}",
        caveats=[
            (
                "Every item is unverified input: spec-1 flagged it and the bridge sealed its "
                "source, but nothing in it is checked until the desk drafts and signs the brief."
            ),
            (
                "spec-1's own tier, schema version and any human verdict are shown per item. "
                "The ledger's rule_based tier marks intake, not verification."
            ),
        ],
    )
