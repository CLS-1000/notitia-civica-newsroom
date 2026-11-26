"""Importer for CLS-1000/lead_hunter: topic-driven investigative leads.

lead_hunter writes an append-only event ledger, data/ledger.jsonl, one JSON
event per line: {event_id, event_type, run_id, ts, payload}. This importer
reads that file as data and never runs lead_hunter's code. It folds two event
types, per lead_id:

- lead_observed: payload.lead is the lead (lead_id, normalized_url, domain,
  title, snippet, published_at, fetched_at, topic_id, source_meta, ...). The
  latest observation wins, as in lead_hunter's own index.
- lead_scored: lead_hunter's rule-based score (0-100), tier and reasons. The
  latest score wins.

Every scored lead becomes an ExchangeEnvelope (producer lead_hunter, record_type
lead). Leads are skipped, counted and logged, never dropped silently, when:

- lead_hunter's tier is tier_3_discarded (a mirror, off target or low score);
- it came from threat-signal-console (source_meta.origin 'threat_signal'):
  the newsroom imports those signals from threat-signal-console directly;
- it was never scored, or has no http(s) URL.

The rest are fetched and sealed into custody. A lead needs a verbatim excerpt
from its sealed source: the search snippet (or the longest piece of it between
ellipses), else the title. A source that states neither is skipped. The
artifact's tier is decided here, from the host the source was served from:
government hosts (.gov, .mil, and the civic hosts pdx-1i trusts) are
tier_1_primary, everything else tier_3_secondary. lead_hunter's own tier is kept
in the metadata but never decides the newsroom's.

Every packet is analysis_tier='rule_based'. A lead whose only sources are
secondary goes to the research queue ("needs primary source") at triage.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx

from newsroom.harlan_eternity.custody import (
    DEFAULT_ARCHIVE_DIR,
    CustodyError,
    fetch_and_seal_source,
)
from spec1_bridge.adapters.base_adapter import (
    clamp_score,
    excerpt_is_verbatim,
    read_artifact_text,
    render_prompt,
)
from spec1_bridge.contracts import SourceArtifact, Spec1LeadPacket, public_interest
from spec1_bridge.exchange import ExchangeEnvelope
from spec1_bridge.pdx1_importer import PRIMARY_HOSTS

logger = logging.getLogger(__name__)

ADAPTER_NAME: Final = "lead_hunter_importer"
PRODUCER: Final = "lead_hunter"
RECORD_TYPE: Final = "lead"
SUBJECT_DOMAIN: Final = "investigations"
ARTIFACT_KIND: Final = "lead_hunter_source"
UNCHECKED_TIER: Final = "tier_4_unverified"
PRIMARY_TIER: Final = "tier_1_primary"
SECONDARY_TIER: Final = "tier_3_secondary"
DISCARDED_TIER: Final = "tier_3_discarded"
THREAT_SIGNAL_ORIGIN: Final = "threat_signal"
MIN_EXCERPT_CHARS: Final = 20
GOVERNMENT_SUFFIXES: Final = (".gov", ".mil")

LEAD_HUNTER_NAMESPACE: Final = uuid.UUID("3b9e2f47-6a1c-5d08-b7e4-91c0d2a6f835")


class LeadHunterError(RuntimeError):
    """The lead_hunter ledger cannot be read."""


@dataclass(slots=True)
class LedgerLead:
    lead: dict[str, Any]
    score: dict[str, Any] | None = None


@dataclass(slots=True)
class LeadHunterImport:
    records: list[ExchangeEnvelope] = field(default_factory=list)
    packets: list[Spec1LeadPacket] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)


def read_ledger(path: Path | str, result: LeadHunterImport) -> dict[str, LedgerLead]:
    """Fold the ledger's lead events by lead_id. Bad lines are counted and logged."""
    ledger = Path(path)
    try:
        text = ledger.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise LeadHunterError(f"cannot read {ledger}: {error}") from error
    leads: dict[str, LedgerLead] = {}
    scores: dict[str, dict[str, Any]] = {}
    for number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        try:
            event = json.loads(line)
            kind, payload = event["event_type"], event["payload"]
        except (ValueError, KeyError, TypeError):
            result.skipped["bad_ledger_line"] += 1
            result.errors.append(f"{ledger.name} line {number}: not a ledger event")
            continue
        if kind == "lead_observed":
            lead = payload.get("lead") if isinstance(payload, dict) else None
            if not isinstance(lead, dict) or not lead.get("lead_id"):
                result.skipped["bad_ledger_line"] += 1
                result.errors.append(f"{ledger.name} line {number}: lead has no id")
                continue
            lead_id = str(lead["lead_id"])
            leads[lead_id] = LedgerLead(lead, leads.get(lead_id, LedgerLead({})).score)
        elif kind == "lead_scored" and isinstance(payload, dict):
            scores[str(payload.get("lead_id"))] = payload
    for lead_id, score in scores.items():
        if lead_id in leads:
            leads[lead_id].score = score
    return leads


def lead_id_for(lead_hunter_id: str) -> str:
    return str(uuid.uuid5(LEAD_HUNTER_NAMESPACE, lead_hunter_id))


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def source_tier_for(url: str) -> str:
    """tier_1_primary for government hosts, else tier_3_secondary."""
    host = (httpx.URL(url).host or "").lower()
    if host.endswith(GOVERNMENT_SUFFIXES):
        return PRIMARY_TIER
    for primary in PRIMARY_HOSTS:
        if host == primary or host.endswith("." + primary):
            return PRIMARY_TIER
    return SECONDARY_TIER


def served_tier(asked_url: str, final_url: str) -> str:
    """A fetch that ended on another kind of host takes the lower tier."""
    asked, served = source_tier_for(asked_url), source_tier_for(final_url)
    return asked if asked == served else SECONDARY_TIER


def pick_excerpt(lead: dict[str, Any], text: str) -> str | None:
    """The snippet, its longest piece between ellipses, or the title, if verbatim."""
    snippet = str(lead.get("snippet") or "").strip()
    pieces = [
        piece.strip(" .,;:-")
        for piece in re.split(r"\.\.\.|…", snippet)
        if len(piece.strip()) >= MIN_EXCERPT_CHARS
    ]
    candidates = [snippet, *sorted(pieces, key=len, reverse=True)]
    candidates.append(str(lead.get("title") or "").strip())
    for candidate in candidates:
        if len(candidate) >= MIN_EXCERPT_CHARS and excerpt_is_verbatim(candidate, text):
            return candidate
    return None


def to_envelope(entry: LedgerLead) -> ExchangeEnvelope:
    lead = entry.lead
    created = (
        _parse_time(lead.get("fetched_at"))
        or _parse_time((entry.score or {}).get("scored_at"))
        or datetime.now(UTC)
    )
    return ExchangeEnvelope(
        producer=PRODUCER,
        record_type=RECORD_TYPE,
        record_id=str(lead["lead_id"]),
        created_at=created,
        payload=json.loads(json.dumps({"lead": lead, "score": entry.score})),
    )


def _skip_reason(entry: LedgerLead) -> str | None:
    lead, score = entry.lead, entry.score
    meta = lead.get("source_meta") or {}
    if isinstance(meta, dict) and meta.get("origin") == THREAT_SIGNAL_ORIGIN:
        return "from_threat_signal_console"
    if score is None:
        return "not_scored"
    if score.get("tier") == DISCARDED_TIER:
        return "discarded_by_lead_hunter"
    url = str(lead.get("normalized_url") or "")
    if not url.startswith(("https://", "http://")):
        return "no_http_url"
    return None


def import_lead_hunter(
    ledger_path: Path | str,
    allocate_source_id: Callable[[], str],
    *,
    is_known: Callable[[str], bool] = lambda _lead_id: False,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    transport: httpx.BaseTransport | None = None,
) -> LeadHunterImport:
    """Read lead_hunter's ledger, wrap each scored lead, seal and emit leads."""
    result = LeadHunterImport()
    entries = read_ledger(ledger_path, result)

    for lh_id in sorted(entries):
        entry = entries[lh_id]
        reason = _skip_reason(entry)
        if reason == "from_threat_signal_console":
            result.skipped[reason] += 1
            continue
        if entry.score is not None:
            result.records.append(to_envelope(entry))
        if reason is not None:
            result.skipped[reason] += 1
            continue
        lead_id = lead_id_for(lh_id)
        if is_known(lead_id):
            result.skipped["known"] += 1
            continue
        packet = _seal_and_build(
            entry, lead_id, allocate_source_id, archive_dir, transport, result
        )
        if packet is not None:
            result.packets.append(packet)

    for message in result.errors:
        logger.warning("lead_hunter: %s", message)
    logger.info(
        "lead_hunter: %d records, %d leads, skipped %s",
        len(result.records),
        len(result.packets),
        dict(result.skipped),
    )
    return result


def _seal_and_build(
    entry: LedgerLead,
    lead_id: str,
    allocate_source_id: Callable[[], str],
    archive_dir: Path,
    transport: httpx.BaseTransport | None,
    result: LeadHunterImport,
) -> Spec1LeadPacket | None:
    lead, score = entry.lead, entry.score or {}
    url = str(lead["normalized_url"])
    try:
        receipt = fetch_and_seal_source(
            url,
            allocate_source_id(),
            UNCHECKED_TIER,
            archive_dir=archive_dir,
            transport=transport,
        )
    except (httpx.HTTPError, CustodyError, ValueError, OSError) as error:
        result.skipped["seal_failed"] += 1
        result.errors.append(f"{lead['lead_id']}: could not seal {url}: {error}")
        return None
    archive_path = Path(receipt["archive_path"])
    text = read_artifact_text(archive_path.read_bytes(), receipt["content_type"])
    if not text or not text.strip():
        result.skipped["no_source_text"] += 1
        return None
    excerpt = pick_excerpt(lead, text)
    if excerpt is None:
        result.skipped["no_verbatim_excerpt"] += 1
        result.errors.append(
            f"{lead['lead_id']}: {receipt['final_url']} states neither the "
            "snippet nor the title"
        )
        return None

    artifact = SourceArtifact(
        source_id=receipt["source_id"],
        tier=served_tier(url, receipt["final_url"]),
        origin_url=url,
        sha256_hash=receipt["raw_sha256"],
        raw_payload_path=str(archive_path),
        captured_at=_parse_time(receipt["retrieved_at"]) or datetime.now(UTC),
        metadata={
            "kind": ARTIFACT_KIND,
            "content_type": receipt["content_type"],
            "engine": "lead_hunter",
            "subject_domain": SUBJECT_DOMAIN,
            "lead_hunter_lead_id": lead["lead_id"],
            "lead_hunter_topic_id": lead.get("topic_id"),
            "lead_hunter_tier": score.get("tier"),
            "lead_hunter_verified_by": score.get("verified_by"),
            "lead_hunter_reasons": score.get("reasons", []),
            "final_url": receipt["final_url"],
        },
    )
    title = str(lead.get("title") or url)
    question, reason = public_interest(
        None,
        None,
        f"What does this source establish about {lead.get('topic_id') or 'the topic'}: "
        f"{title}?",
        "A lead is worth a story only once a primary record confirms what the "
        "source says.",
    )
    prompt = render_prompt(
        f"LEAD: {title}",
        {
            "Topic": str(lead.get("topic_id")),
            "lead_hunter score": f"{score.get('score')} ({score.get('tier')})",
            "lead_hunter reasons": "; ".join(map(str, score.get("reasons", []))),
            "Found": str(lead.get("fetched_at")),
        },
        [artifact],
        (
            "Check what the sealed source actually states. Name the primary record "
            "that would confirm it, and say plainly what is not yet confirmed."
        ),
    )
    return Spec1LeadPacket(
        lead_id=lead_id,
        timestamp=_parse_time(lead.get("published_at"))
        or _parse_time(lead.get("fetched_at"))
        or datetime.now(UTC),
        adapter_name=ADAPTER_NAME,
        anomaly_score=clamp_score(float(score.get("score") or 0.0)),
        evidence_bar_passed=True,
        source_artifacts=[artifact],
        verbatim_excerpts={artifact.source_id: excerpt},
        paste_ready_prompt=prompt,
        analysis_tier="rule_based",
        public_question=question,
        public_interest_reason=reason,
    )
