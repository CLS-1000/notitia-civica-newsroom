"""Weekly World State Brief candidate across every triage engine in the ledger.

Every triage record is rule_based in the ledger by design: that marks how it
came in, not whether it was checked. So this builder does not filter on it.
It reads across all engines in triage_records (excluding research_leads, which
live in their own table), takes the top-scoring item per desk family first, and
fills remaining slots by score and recency up to the family, adapter, and
spec-1 topic caps.

Telemetry engines (sociology_telemetry.narrative_observations) are summarized
as count-only Number rows with no RecordRefs. Restricted sources have their URL
and excerpt blanked, and decomposition_receipt["editor_only"] is never read.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any, Final

import psycopg
from psycopg.rows import dict_row

from newsroom.penfield_desk.fleet import family_of
from newsroom.story_builder.models import Candidate, Number, RecordRef
from newsroom.story_builder.triggers import pattern

BUILDER: Final = "world_state_brief"
SPEC1_ADAPTER: Final = "spec1_importer"
WINDOW_DAYS: Final = 7
MAX_ITEMS: Final = 20
MAX_PER_FAMILY: Final = 3
MAX_PER_ADAPTER: Final = 3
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
            SELECT t.record_id, t.adapter_name, t.subject_domain, t.anomaly_score,
                   t.created_at, t.source_ids, t.decomposition_receipt,
                   t.public_question, s.source_id, s.tier::text AS tier,
                   s.url, s.raw_sha256, (r.source_id IS NOT NULL) AS is_restricted
            FROM triage_records t
            JOIN source_registry s ON s.source_id = t.source_ids[1]
            LEFT JOIN restricted_sources r ON r.source_id = s.source_id
            WHERE t.created_at >= %s
            """,
            (since,),
        ).fetchall()
    return rows


def load_telemetry_counts(
    conn: psycopg.Connection[Any], since: datetime
) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """
            SELECT metrics->'receipt'->>'detector' AS detector,
                   count(*) AS observations
            FROM sociology_telemetry.narrative_observations
            WHERE observed_at >= %s
              AND metrics->'receipt'->>'detector' IS NOT NULL
            GROUP BY 1
            ORDER BY count(*) DESC, 1 ASC
            """,
            (since,),
        ).fetchall()
    return rows


def select(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Top item per desk family first, then fill by (-score, -created_at, id)."""
    ordered = sorted(
        items,
        key=lambda i: (
            -i["anomaly_score"],
            -i["created_at"].timestamp(),
            str(i["record_id"]),
        ),
    )
    per_family: dict[str, int] = defaultdict(int)
    per_adapter: dict[str, int] = defaultdict(int)
    per_topic: dict[str, int] = defaultdict(int)
    chosen: list[dict[str, Any]] = []
    chosen_ids: set[str] = set()

    def _can_take(item: dict[str, Any]) -> bool:
        family = family_of(item["subject_domain"])
        adapter = item["adapter_name"]
        if per_family[family] >= MAX_PER_FAMILY:
            return False
        if per_adapter[adapter] >= MAX_PER_ADAPTER:
            return False
        if adapter == SPEC1_ADAPTER:
            topic = _topic(_spec1_meta(item["decomposition_receipt"]))
            if per_topic[topic] >= MAX_PER_TOPIC:
                return False
        return True

    def _take(item: dict[str, Any]) -> None:
        family = family_of(item["subject_domain"])
        adapter = item["adapter_name"]
        per_family[family] += 1
        per_adapter[adapter] += 1
        if adapter == SPEC1_ADAPTER:
            topic = _topic(_spec1_meta(item["decomposition_receipt"]))
            per_topic[topic] += 1
        chosen.append(item)
        chosen_ids.add(str(item["record_id"]))

    # Pass 1: top-scoring item from every desk family that has one.
    for item in ordered:
        family = family_of(item["subject_domain"])
        if per_family[family] == 0 and _can_take(item):
            _take(item)
            if len(chosen) >= MAX_ITEMS:
                return chosen

    # Pass 2: fill remaining slots by score and recency, respecting all caps.
    for item in ordered:
        if str(item["record_id"]) in chosen_ids:
            continue
        if _can_take(item):
            _take(item)
            if len(chosen) >= MAX_ITEMS:
                break
    return chosen


def build(
    conn: psycopg.Connection[Any], now: datetime, window_days: int = WINDOW_DAYS
) -> Candidate | None:
    """The week's brief candidate, or None if fewer than MIN_ITEMS items qualify."""
    since = now - timedelta(days=window_days)
    chosen = select(load_items(conn, since))
    by_family: dict[str, list[dict[str, Any]]] = defaultdict(list)
    adapters: set[str] = set()
    for item in chosen:
        by_family[family_of(item["subject_domain"])].append(item)
        adapters.add(item["adapter_name"])
    if len(chosen) < MIN_ITEMS or not pattern({"week": chosen}, MIN_ITEMS):
        return None

    records: list[RecordRef] = []
    for item in chosen:
        receipt = item["decomposition_receipt"]
        family = family_of(item["subject_domain"])
        restricted = bool(item.get("is_restricted"))
        meta = _spec1_meta(receipt) if item["adapter_name"] == SPEC1_ADAPTER else {}
        excerpts = receipt.get("verbatim_excerpts") or {}
        excerpt = "" if restricted else str(excerpts.get(item["source_id"], ""))
        detail = _topic(meta) if meta else family
        provenance: dict[str, Any] = {
            "row_key": f"triage_records.record_id={item['record_id']}",
            "adapter_name": item["adapter_name"],
            "subject_domain": item["subject_domain"],
            "family": family,
            "input": "unverified input",
        }
        if restricted:
            provenance["restricted"] = True
        else:
            provenance["url"] = item["url"]
        if meta:
            provenance.update(
                {
                    "spec1_record_id": meta.get("spec1_record_id"),
                    "spec1_analysis_tier": meta.get("spec1_analysis_tier")
                    or "not carried",
                    "spec1_schema_version": meta.get("spec1_schema_version"),
                    "human_verdict": meta.get("human_verdict"),
                }
            )
        records.append(
            RecordRef(
                record_id=f"triage:{item['record_id']}",
                source_id=item["source_id"],
                tier=item["tier"],
                label=(
                    f"score {item['anomaly_score']:.1f} · {item['created_at']:%Y-%m-%d} · "
                    f"{detail} · {item['public_question'] or item['adapter_name']}"
                ),
                excerpt=excerpt,
                provenance=provenance,
            )
        )

    all_ids = tuple(r.record_id for r in records)
    by_item = {str(i["record_id"]): f"triage:{i['record_id']}" for i in chosen}
    numbers = [
        Number(
            "items",
            f"triage leads selected from the last {window_days} days",
            len(chosen),
            "items",
            all_ids,
            f"top per desk family first, then by score and recency "
            f"(max {MAX_PER_FAMILY}/family, {MAX_PER_ADAPTER}/adapter)",
        ),
    ]
    for family, items in sorted(by_family.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        slug = family.lower().replace(" ", "_")
        numbers.append(
            Number(
                f"family:{slug}",
                f"Items in {family}",
                len(items),
                "items",
                tuple(by_item[str(i["record_id"])] for i in items),
            )
        )

    for row in load_telemetry_counts(conn, since):
        detector = str(row["detector"])
        numbers.append(
            Number(
                f"telemetry:{detector}",
                f"Telemetry observations from {detector} "
                f"(sociology_telemetry.narrative_observations)",
                int(row["observations"]),
                "observations",
                (),
                "count-only telemetry summary; no triage RecordRefs",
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
            f"{len(chosen)} leads from the last {window_days} days across "
            f"{len(by_family)} desk family/families and {len(adapters)} engine(s), "
            "picked top-per-family then by score and recency."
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
                "Every item is unverified input: an engine or importer flagged it and sealed "
                "its source, but nothing is checked until the desk drafts and signs the brief."
            ),
            (
                "The ledger's rule_based tier marks intake, not verification. "
                "research_leads (needs_primary_source) are excluded, restricted_sources have "
                "URLs and excerpts blanked, and editor_only fields are never read."
            ),
            (
                "Telemetry engines (sociology_telemetry.narrative_observations) appear as "
                "count-only Number rows without triage RecordRefs."
            ),
        ],
    )
