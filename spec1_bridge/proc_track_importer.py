"""Importer for CLS-1000/proc_track: Oregon Legislature procedural outcomes.

proc_track replays each measure's official OLIS action history
(MeasureHistoryActions) through its rule table and state machine, and
scripts/export_chamber_flow.py writes the results as Ecosystem Exchange
envelopes (producer proc_track, record_type chamber_flow), one per measure, to
exports/<session>.chamber_flow.jsonl in the proc_track checkout. This importer
reads that file. It never imports or runs proc_track's code, and nothing is
fetched from the network.

Each record carries the replay's result (completed or the halt message, final
chamber states, history), the corrected rows in ActionDate order paired with
the rule_ids proc_track's parser emitted for each, and the rows exactly as
cached. It is stamped with the proc_track commit and the sha256 of
replay_harness.py and of the session cache.

A measure becomes a lead only when its replay completes and records a notable
procedural outcome: a veto override, a veto, a line-item veto, or a law that
took effect without the Governor's signature. A replay that halts is a rule gap
in proc_track, not news, so it is counted and logged but never emitted.

The evidence is the measure's own OLIS rows, exactly as proc_track cached them,
sealed as one JSON blob. The lead's excerpt is the verbatim ActionText of the
row that produced the outcome, so the corroboration gate can find it in the
sealed payload. Every packet is analysis_tier='rule_based'.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote
from zoneinfo import ZoneInfo

from newsroom.harlan_eternity.custody import (
    DEFAULT_ARCHIVE_DIR,
    validate_source_id,
)
from spec1_bridge.adapters.base_adapter import render_prompt
from spec1_bridge.contracts import SourceArtifact, Spec1LeadPacket, public_interest
from spec1_bridge.exchange_reader import EnvelopeStreamError, read_envelope_file

logger = logging.getLogger(__name__)

ADAPTER_NAME: Final = "proc_track_importer"
SUBJECT_DOMAIN: Final = "oregon_civic"
SOURCE_TIER: Final = "tier_1_primary"
ARTIFACT_KIND: Final = "olis_measure_history"
CONTENT_TYPE: Final = "application/json; charset=utf-8"
ODATA_HISTORY_URL: Final = (
    "https://api.oregonlegislature.gov/odata/ODataService.svc/MeasureHistoryActions"
)
# OLIS ActionDate values carry no offset; they are Salem local time.
OLIS_TIMEZONE: Final = ZoneInfo("America/Los_Angeles")

PRODUCER: Final = "proc_track"
RECORD_TYPE: Final = "chamber_flow"
EXPORT_SCRIPT: Final = "scripts/export_chamber_flow.py"

PROC_TRACK_NAMESPACE: Final = uuid.UUID("5d2c8e41-9b7a-5f3e-8c16-0a4b7e29d351")


@dataclass(frozen=True, slots=True)
class Outcome:
    kind: str
    label: str
    score: float


# Keyed by proc_track rule_id (replay_harness.RULES). When a measure has several,
# the highest score is the lead.
NOTABLE_RULES: Final[dict[str, Outcome]] = {
    "veto_overridden": Outcome(
        "veto_override", "Legislature overrode the Governor's veto", 85.0
    ),
    "repass_notwithstanding": Outcome(
        "veto_override",
        "Legislature repassed the measure over the Governor's veto",
        85.0,
    ),
    "governor_vetoed": Outcome("veto", "Vetoed by the Governor", 70.0),
    "line_item_veto": Outcome(
        "veto",
        "Governor purported to sign with line-item veto (recorded as a veto)",
        70.0,
    ),
    "governor_signed_line_item": Outcome(
        "line_item_veto",
        "Signed into law with part of it vetoed (line-item veto)",
        60.0,
    ),
    "filed_without_signature": Outcome(
        "enacted_without_signature", "Became law without the Governor's signature", 55.0
    ),
    "filed_sos_without_signature": Outcome(
        "enacted_without_signature",
        "Filed with the Secretary of State without the Governor's signature",
        55.0,
    ),
}


class ProcTrackError(RuntimeError):
    """The proc_track export for the session cannot be used."""


@dataclass(slots=True)
class ProcTrackImport:
    """Outcome of one import. halts are measures proc_track could not replay.

    refused counts export lines that were not valid chamber_flow records or
    belonged to another session; each one is also logged.
    """

    packets: list[Spec1LeadPacket] = field(default_factory=list)
    halts: dict[str, str] = field(default_factory=dict)
    skipped_known: int = 0
    measures_replayed: int = 0
    refused: int = 0


def export_path(proc_track_path: Path | str, session: str) -> Path:
    """Where proc_track's export script writes a session's chamber_flow records."""
    return Path(proc_track_path) / "exports" / f"{session}.chamber_flow.jsonl"


def load_chamber_flows(
    proc_track_path: Path | str, session: str, result: ProcTrackImport
) -> list[dict[str, Any]]:
    """Read and validate the session's export. Returns the payloads, by measure."""
    path = export_path(proc_track_path, session)
    if not path.is_file():
        raise ProcTrackError(
            f"no chamber_flow export {path}; run python {EXPORT_SCRIPT} {session} "
            "in the proc_track checkout"
        )
    try:
        read = read_envelope_file(path, producer=PRODUCER, record_types={RECORD_TYPE})
    except EnvelopeStreamError as error:
        raise ProcTrackError(str(error)) from error
    result.refused += len(read.refused)
    payloads: list[dict[str, Any]] = []
    for envelope in read.envelopes:
        payload = envelope.payload
        problem = _payload_problem(payload, session)
        if problem:
            result.refused += 1
            logger.warning(
                "proc_track record %s refused: %s", envelope.record_id, problem
            )
            continue
        payloads.append(payload)
    return sorted(payloads, key=lambda p: str(p["measure"]))


def _payload_problem(payload: dict[str, Any], session: str) -> str | None:
    if payload.get("session") != session:
        return f"session {payload.get('session')!r}, expected {session!r}"
    for key, kind in (
        ("measure", str),
        ("completed", bool),
        ("history", list),
        ("rows", list),
        ("row_rule_ids", list),
        ("cached_rows", list),
    ):
        if not isinstance(payload.get(key), kind):
            return f"{key} missing or not a {kind.__name__}"
    if len(payload["rows"]) != len(payload["row_rule_ids"]):
        return "rows and row_rule_ids differ in length"
    if not payload["cached_rows"]:
        return "no cached rows"
    return None


def history_url(session: str, prefix: str, number: Any) -> str:
    """The OLIS OData query that returns exactly this measure's history rows."""
    query = (
        f"SessionKey eq '{session}' and MeasurePrefix eq '{prefix}' "
        f"and MeasureNumber eq {number}"
    )
    return f"{ODATA_HISTORY_URL}?$filter={quote(query, safe='')}"


def parse_action_date(value: str) -> datetime:
    """OLIS ActionDate (Salem local, no offset) as an aware UTC datetime."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=OLIS_TIMEZONE)
    return moment.astimezone(UTC)


def find_outcome(payload: dict[str, Any]) -> tuple[Outcome, dict[str, Any]] | None:
    """Return the most notable outcome the replay recorded and the row behind it.

    A rule counts only if the completed replay applied it on that row's date, so
    a row the state machine treated as a no-op cannot become a lead.
    """
    applied = {
        (entry.get("occurred_at"), entry.get("rule_id"))
        for entry in payload["history"]
        if isinstance(entry, dict)
    }
    best: tuple[Outcome, dict[str, Any]] | None = None
    for row, rule_ids in zip(payload["rows"], payload["row_rule_ids"], strict=True):
        for rule_id in rule_ids:
            outcome = NOTABLE_RULES.get(rule_id)
            if outcome is None or (row.get("ActionDate"), rule_id) not in applied:
                continue
            if best is None or outcome.score > best[0].score:
                best = (outcome, row)
    return best


def seal_rows(
    rows: list[dict[str, Any]],
    source_id: str,
    *,
    archive_dir: Path,
    captured_at: datetime,
) -> tuple[Path, str]:
    """Write the rows as one read-only JSON blob, named like custody's blobs.

    The bytes are deterministic for the same rows, so the hash is reproducible.
    """
    validate_source_id(source_id)
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = captured_at.strftime("%Y%m%dT%H%M%S%fZ")
    final_path = archive_dir / f"{source_id}_{stamp}_{digest[:12]}.blob"
    descriptor, temp_name = tempfile.mkstemp(dir=archive_dir, suffix=".partial")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.chmod(0o444)
        temp_path.replace(final_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return final_path, digest


def lead_id_for(session: str, measure: str, kind: str, row: dict[str, Any]) -> str:
    """Stable per outcome row: re-importing the same cache yields the same lead."""
    key = f"{session}:{measure}:{kind}:{row.get('MeasureHistoryId')}:{row.get('ActionDate')}"
    return str(uuid.uuid5(PROC_TRACK_NAMESPACE, key))


def public_interest_for(
    session: str, measure: str, outcome: Outcome, payload: dict[str, Any]
) -> tuple[str, str]:
    """Return the replay's own question and reason, else neutral defaults."""
    return public_interest(
        payload.get("public_question"),
        payload.get("public_interest_reason"),
        f"How did Oregon {measure} reach this outcome in {session}: "
        f"{outcome.label[0].lower()}{outcome.label[1:]}?",
        "How a measure passes, fails, or is vetoed shows how the Legislature and "
        "the Governor are using their power over Oregon law.",
    )


def build_prompt(
    session: str,
    measure: str,
    outcome: Outcome,
    row: dict[str, Any],
    states: dict[str, Any],
    artifact: SourceArtifact,
) -> str:
    facts = {
        "Session": session,
        "Measure": measure,
        "Outcome": outcome.label,
        "Decisive OLIS action": f"{row.get('ActionDate')} ({row.get('Chamber')}): "
        f"{row.get('ActionText')}",
        "Final chamber states (proc_track replay)": json.dumps(states, sort_keys=True),
    }
    return render_prompt(
        f"PROCEDURAL OUTCOME: {measure} ({session})",
        facts,
        [artifact],
        (
            "Draft a nonpartisan, factual account of this measure's procedural outcome "
            "from the sealed OLIS history. State the date and chamber of each step you "
            "rely on."
        ),
    )


def import_proc_track(
    proc_track_path: Path | str,
    session: str,
    allocate_source_id: Callable[[], str],
    *,
    is_known: Callable[[str], bool] = lambda _lead_id: False,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    measures: set[str] | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ProcTrackImport:
    """Read a session's chamber_flow export and emit leads for notable outcomes.

    allocate_source_id is called only for leads that are new, so re-running over
    an unchanged export allocates no IDs and seals nothing.
    """
    result = ProcTrackImport()
    payloads = load_chamber_flows(proc_track_path, session, result)

    for payload in payloads:
        measure = str(payload["measure"])
        if measures is not None and measure not in measures:
            continue
        result.measures_replayed += 1
        if not payload["completed"]:
            halt = str(payload.get("halt") or "halted")
            result.halts[measure] = halt
            logger.info("proc_track halted on %s %s: %s", session, measure, halt)
            continue

        found = find_outcome(payload)
        if found is None:
            continue
        outcome, row = found
        lead_id = lead_id_for(session, measure, outcome.kind, row)
        if is_known(lead_id):
            result.skipped_known += 1
            continue

        cached = payload["cached_rows"]
        excerpt = row.get("ActionText") or ""
        captured_at = clock()
        source_id = allocate_source_id()
        evidence_rows = sorted(
            cached,
            key=lambda r: (r.get("ActionDate") or "", r.get("MeasureHistoryId") or 0),
        )
        blob_path, digest = seal_rows(
            evidence_rows, source_id, archive_dir=archive_dir, captured_at=captured_at
        )
        states = dict(payload.get("final_states") or {})
        replay_payload = payload.get("replay_payload") or {}
        artifact = SourceArtifact(
            source_id=source_id,
            tier=SOURCE_TIER,
            origin_url=history_url(
                session,
                str(cached[0].get("MeasurePrefix", "")),
                cached[0].get("MeasureNumber"),
            ),
            sha256_hash=digest,
            raw_payload_path=str(blob_path),
            captured_at=captured_at,
            metadata={
                "kind": ARTIFACT_KIND,
                "content_type": CONTENT_TYPE,
                "engine": "proc_track",
                "session": session,
                "measure": measure,
                "outcome": outcome.kind,
                "final_states": states,
                "proc_track_commit": payload.get("proc_track_commit"),
                "harness_sha256": payload.get("harness_sha256"),
                "cache_sha256": payload.get("cache_sha256"),
                "data_corrections": replay_payload.get("data_corrections", []),
            },
        )
        question, reason = public_interest_for(
            session, measure, outcome, replay_payload
        )
        result.packets.append(
            Spec1LeadPacket(
                lead_id=lead_id,
                timestamp=parse_action_date(row["ActionDate"]),
                adapter_name=ADAPTER_NAME,
                anomaly_score=outcome.score,
                evidence_bar_passed=bool(excerpt),
                source_artifacts=[artifact],
                verbatim_excerpts={source_id: excerpt} if excerpt else {},
                paste_ready_prompt=build_prompt(
                    session, measure, outcome, row, states, artifact
                ),
                analysis_tier="rule_based",
                public_question=question,
                public_interest_reason=reason,
            )
        )

    logger.info(
        "proc_track %s: %d replayed, %d halted, %d leads, %d already known, "
        "%d records refused",
        session,
        result.measures_replayed,
        len(result.halts),
        len(result.packets),
        result.skipped_known,
        result.refused,
    )
    return result
