"""Importer for CLS-1000/threat-signal-console: triaged cyber threat signals.

threat-signal-console (TSC) keeps its record of truth in data/audit_log.jsonl:
one JSON event per line, {seq, event_type, created_at, prev_hash, payload},
where prev_hash is the sha256 of the previous line's exact bytes (newline
included) and the first prev_hash is 64 zeros. This importer reads that file as
data and never runs TSC's code.

The chain is checked first: seq must count up from 1 and every prev_hash must
match. A break means a line was edited, removed or reordered, so every signal
from that log is unverified and none becomes a lead. TSC's chain shows
tampering inside the file; it is not a signature, and the payload says so.

Events are folded per signal: OBSERVATION by observation_id (latest wins),
the latest EVALUATION (state ESCALATED, WATCHED or DROPPED, its reason and
four gate scores) and the latest analyst VERDICT (THREAT, NOISE, WRONG_TIER).

Every evaluated signal becomes an ExchangeEnvelope (producer
threat-signal-console, record_type threat_signal) with its state, scores,
verdict, observations and chain status. A signal becomes a lead only when the
chain checks out, its state is ESCALATED or WATCHED, no analyst called it
NOISE, and one of its observations has an http(s) source that, fetched and
sealed into custody, states its CVE ID, title or description verbatim. TSC's
own tier and scores are kept in the metadata; the newsroom sets the source tier
from the host, as for lead_hunter. Every packet is analysis_tier='rule_based'.
"""

from __future__ import annotations

import hashlib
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
    excerpt_is_verbatim,
    read_artifact_text,
    render_prompt,
)
from spec1_bridge.contracts import SourceArtifact, Spec1LeadPacket, public_interest
from spec1_bridge.exchange import ExchangeEnvelope
from spec1_bridge.lead_hunter_importer import served_tier

logger = logging.getLogger(__name__)

ADAPTER_NAME: Final = "threat_signal_importer"
PRODUCER: Final = "threat-signal-console"
RECORD_TYPE: Final = "threat_signal"
SUBJECT_DOMAIN: Final = "cyber_threat"
ARTIFACT_KIND: Final = "threat_signal_source"
UNCHECKED_TIER: Final = "tier_4_unverified"
GENESIS_HASH: Final = "0" * 64
LEAD_STATES: Final = {"ESCALATED": 70.0, "WATCHED": 50.0}
NOISE_CALL: Final = "NOISE"
MIN_EXCERPT_CHARS: Final = 20
CVE_PATTERN: Final = re.compile(r"^CVE-\d{4}-\d{4,}$")
VERIFIED: Final = "verified"
UNVERIFIED: Final = "unverified"
CHAIN_NOTE: Final = (
    "TSC's hash chain shows edits inside the log; it is not a signature."
)

THREAT_SIGNAL_NAMESPACE: Final = uuid.UUID("c4d1a8e2-7f36-5b90-a2e5-6d38f1b04c79")


class ThreatSignalError(RuntimeError):
    """The threat-signal-console audit log cannot be read."""


@dataclass(slots=True)
class Signal:
    signal_id: str
    observations: dict[str, dict[str, Any]] = field(default_factory=dict)
    evaluation: dict[str, Any] | None = None
    evaluated_at: str | None = None
    verdict: dict[str, Any] | None = None


@dataclass(slots=True)
class ThreatSignalImport:
    records: list[ExchangeEnvelope] = field(default_factory=list)
    packets: list[Spec1LeadPacket] = field(default_factory=list)
    chain_problems: list[str] = field(default_factory=list)
    skipped: Counter[str] = field(default_factory=Counter)
    errors: list[str] = field(default_factory=list)


def audit_log_path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "audit_log.jsonl"


def read_audit_log(
    data_dir: Path | str, result: ThreatSignalImport
) -> dict[str, Signal]:
    """Check the hash chain and fold events by signal."""
    path = audit_log_path(data_dir)
    try:
        data = path.read_bytes()
    except OSError as error:
        raise ThreatSignalError(f"cannot read {path}: {error}") from error
    parts = data.split(b"\n")
    if parts[-1] != b"":
        result.chain_problems.append("last line has no newline (torn write)")
    signals: dict[str, Signal] = {}
    expected_seq, previous = 1, GENESIS_HASH
    for number, raw in enumerate(parts[:-1], start=1):
        line = raw + b"\n"
        try:
            event = json.loads(raw)
            seq, kind, payload = event["seq"], event["event_type"], event["payload"]
        except (ValueError, KeyError, TypeError):
            result.chain_problems.append(f"line {number}: not a TSC event")
            previous = hashlib.sha256(line).hexdigest()
            continue
        if seq != expected_seq:
            result.chain_problems.append(
                f"line {number}: seq {seq!r} where {expected_seq} was expected"
            )
        if event.get("prev_hash") != previous:
            result.chain_problems.append(
                f"seq {seq!r}: prev_hash does not match the line before it"
            )
        previous = hashlib.sha256(line).hexdigest()
        expected_seq = (seq if isinstance(seq, int) else expected_seq) + 1
        if not isinstance(payload, dict) or "signal_id" not in payload:
            continue
        signal = signals.setdefault(
            str(payload["signal_id"]), Signal(str(payload["signal_id"]))
        )
        if kind == "OBSERVATION" and payload.get("observation_id"):
            signal.observations[str(payload["observation_id"])] = payload
        elif kind == "EVALUATION":
            signal.evaluation = payload
            signal.evaluated_at = str(event.get("created_at") or "")
        elif kind == "VERDICT":
            signal.verdict = payload
    return signals


def lead_id_for(signal_id: str) -> str:
    return str(uuid.uuid5(THREAT_SIGNAL_NAMESPACE, signal_id))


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


def _ordered_observations(signal: Signal) -> list[dict[str, Any]]:
    """Best TSC tier first (1 is most authoritative), then most recent."""
    return sorted(
        signal.observations.values(),
        key=lambda o: (int(o.get("source_tier") or 9), str(o.get("observed_at") or "")),
        reverse=False,
    )


def to_envelope(signal: Signal, status: str, problems: list[str]) -> ExchangeEnvelope:
    evaluation = signal.evaluation or {}
    created = (
        _parse_time(signal.evaluated_at)
        or _parse_time(evaluation.get("as_of"))
        or datetime.now(UTC)
    )
    payload = {
        "signal_id": signal.signal_id,
        "subject_key": evaluation.get("subject_key"),
        "state": evaluation.get("state"),
        "reason": evaluation.get("reason"),
        "summary": evaluation.get("summary"),
        "scores": evaluation.get("scores"),
        "verdict": signal.verdict,
        "observations": [
            {k: v for k, v in obs.items() if k != "raw"}
            for obs in _ordered_observations(signal)
        ],
        "verification": {"status": status, "problems": problems, "note": CHAIN_NOTE},
    }
    return ExchangeEnvelope(
        producer=PRODUCER,
        record_type=RECORD_TYPE,
        record_id=signal.signal_id,
        created_at=created,
        payload=json.loads(json.dumps(payload)),
    )


def pick_excerpt(observation: dict[str, Any], text: str) -> str | None:
    """A CVE ID, the title or the description, whichever the source states."""
    candidates = [
        str(observation.get("description") or "").strip(),
        str(observation.get("title") or "").strip(),
        *(str(cve) for cve in observation.get("cve_ids") or []),
    ]
    for candidate in candidates:
        long_enough = len(candidate) >= MIN_EXCERPT_CHARS or CVE_PATTERN.match(
            candidate
        )
        if long_enough and excerpt_is_verbatim(candidate, text):
            return candidate
    return None


def _skip_reason(signal: Signal) -> str | None:
    evaluation = signal.evaluation
    if evaluation is None:
        return "not_evaluated"
    if evaluation.get("state") not in LEAD_STATES:
        return "dropped_by_tsc"
    if (signal.verdict or {}).get("call") == NOISE_CALL:
        return "analyst_called_noise"
    return None


def import_threat_signals(
    data_dir: Path | str,
    allocate_source_id: Callable[[], str],
    *,
    is_known: Callable[[str], bool] = lambda _lead_id: False,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    transport: httpx.BaseTransport | None = None,
) -> ThreatSignalImport:
    """Read TSC's audit log, wrap every evaluated signal, seal and emit leads."""
    result = ThreatSignalImport()
    signals = read_audit_log(data_dir, result)
    status = VERIFIED if not result.chain_problems else UNVERIFIED

    for signal_id in sorted(signals):
        signal = signals[signal_id]
        if signal.evaluation is None:
            result.skipped["not_evaluated"] += 1
            continue
        result.records.append(to_envelope(signal, status, list(result.chain_problems)))
        if status != VERIFIED:
            result.skipped["chain_unverified"] += 1
            continue
        reason = _skip_reason(signal)
        if reason is not None:
            result.skipped[reason] += 1
            continue
        lead_id = lead_id_for(signal_id)
        if is_known(lead_id):
            result.skipped["known"] += 1
            continue
        packet = _seal_and_build(
            signal, lead_id, allocate_source_id, archive_dir, transport, result
        )
        if packet is not None:
            result.packets.append(packet)

    for problem in result.chain_problems:
        logger.warning("threat-signal-console audit log: %s", problem)
    for message in result.errors:
        logger.warning("threat-signal-console: %s", message)
    logger.info(
        "threat-signal-console: %d records (%s), %d leads, skipped %s",
        len(result.records),
        status,
        len(result.packets),
        dict(result.skipped),
    )
    return result


def _seal_and_build(
    signal: Signal,
    lead_id: str,
    allocate_source_id: Callable[[], str],
    archive_dir: Path,
    transport: httpx.BaseTransport | None,
    result: ThreatSignalImport,
) -> Spec1LeadPacket | None:
    candidates = [
        (obs, url)
        for obs in _ordered_observations(signal)
        for url in (obs.get("source_uri"), obs.get("reference_url"))
        if isinstance(url, str) and url.startswith(("https://", "http://"))
    ]
    if not candidates:
        result.skipped["no_http_source"] += 1
        return None
    for observation, url in candidates:
        try:
            receipt = fetch_and_seal_source(
                url,
                allocate_source_id(),
                UNCHECKED_TIER,
                archive_dir=archive_dir,
                transport=transport,
            )
        except (httpx.HTTPError, CustodyError, ValueError, OSError) as error:
            result.errors.append(f"{signal.signal_id}: could not seal {url}: {error}")
            continue
        archive_path = Path(receipt["archive_path"])
        text = read_artifact_text(archive_path.read_bytes(), receipt["content_type"])
        excerpt = pick_excerpt(observation, text or "")
        if excerpt is None:
            result.errors.append(
                f"{signal.signal_id}: {receipt['final_url']} does not state the "
                "signal's CVE, title or description"
            )
            continue
        return _packet(signal, observation, url, receipt, excerpt, lead_id)
    result.skipped["no_verbatim_source"] += 1
    return None


def _packet(
    signal: Signal,
    observation: dict[str, Any],
    url: str,
    receipt: Any,
    excerpt: str,
    lead_id: str,
) -> Spec1LeadPacket:
    evaluation = signal.evaluation or {}
    state = str(evaluation.get("state"))
    artifact = SourceArtifact(
        source_id=receipt["source_id"],
        tier=served_tier(url, receipt["final_url"]),
        origin_url=url,
        sha256_hash=receipt["raw_sha256"],
        raw_payload_path=str(receipt["archive_path"]),
        captured_at=_parse_time(receipt["retrieved_at"]) or datetime.now(UTC),
        metadata={
            "kind": ARTIFACT_KIND,
            "content_type": receipt["content_type"],
            "engine": "threat-signal-console",
            "subject_domain": SUBJECT_DOMAIN,
            "tsc_signal_id": signal.signal_id,
            "tsc_observation_id": observation.get("observation_id"),
            "tsc_content_hash": observation.get("content_hash"),
            "tsc_source_name": observation.get("source_name"),
            "tsc_source_tier": observation.get("source_tier"),
            "tsc_state": state,
            "tsc_reason": evaluation.get("reason"),
            "tsc_scores": evaluation.get("scores"),
            "tsc_verdict": (signal.verdict or {}).get("call"),
            "final_url": receipt["final_url"],
        },
    )
    title = str(observation.get("title") or signal.signal_id)
    question, reason = public_interest(
        None,
        None,
        f"Is {title} being exploited, and who is exposed to it?",
        "An actively exploited flaw puts the people and agencies who run the "
        "affected systems at risk until it is patched.",
    )
    prompt = render_prompt(
        f"THREAT SIGNAL: {title}",
        {
            "TSC state": f"{state} ({evaluation.get('reason')})",
            "TSC summary": str(evaluation.get("summary") or ""),
            "TSC scores": json.dumps(evaluation.get("scores"), sort_keys=True),
            "Analyst verdict": str((signal.verdict or {}).get("call") or "none yet"),
            "Observations": str(len(signal.observations)),
        },
        [artifact],
        (
            "State what the sealed source establishes about this vulnerability or "
            "threat, and what still needs a primary record. Do not speculate about "
            "who is behind it."
        ),
    )
    return Spec1LeadPacket(
        lead_id=lead_id,
        timestamp=_parse_time(observation.get("observed_at"))
        or _parse_time(evaluation.get("as_of"))
        or datetime.now(UTC),
        adapter_name=ADAPTER_NAME,
        anomaly_score=LEAD_STATES[state],
        evidence_bar_passed=True,
        source_artifacts=[artifact],
        verbatim_excerpts={artifact.source_id: excerpt},
        paste_ready_prompt=prompt,
        analysis_tier="rule_based",
        public_question=question,
        public_interest_reason=reason,
    )
