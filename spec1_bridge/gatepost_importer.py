"""Importer for CLS-1000/gatepost: gp-canon/1 signed decision records.

A gatepost pack is a directory holding chain/seg-*.jsonl (one record per line:
{"h": hash, "s": sealed fields} plus "sig" on seal records), chain/evidence/
(one canonical JSON file per finding, named by its sha256) and anchor.json (the
last sealed record, published separately so a cut-off tail is detectable).

This importer reads the pack as data. It never imports or runs gatepost's code:
it checks the format itself, in this order, and records every problem it finds.

- Each line is canonical gp-canon/1 JSON (sorted keys, no spaces, UTF-8, NFC,
  integers only) and its hash is sha256 of the canonical sealed fields.
- seq counts up from 0 with no gaps, each prev_hash is the hash before it, and
  every record has the chain's chain_id.
- A seal's signature verifies with Ed25519 over b"gatepost/seal/v1\\n" + the
  canonical sealed fields, against a key the caller pins. A key shipped inside
  the pack is never trusted.
- The anchor's seq and hash are in the chain.
- A finding's evidence file hashes to its evidence_digest.

As in gatepost's own verifier, a broken record or seal breaks the whole chain:
every finding is then unverified. A bad evidence file affects only its finding.

Every finding becomes an ExchangeEnvelope (producer gatepost, record_type
decision_record), whatever the checks found. Its payload carries the sealed
fields, the evidence, and verification: status 'verified' or 'unverified', and
the problems behind an 'unverified'. Nothing is dropped.

A finding is 'verified' only when the whole chain checks out, the anchor
matches, a pinned key verified a seal at or after it, and its evidence matches.

Leads: only verified per-measure findings that record a change
(finding_type '*.field_changed') become leads. '*.consistent' findings confirm
that the data agrees with itself, and summaries describe the pack as a whole;
both are kept as records only. The sealed evidence file is the lead's source
artifact, the excerpt is the OLIS action text it holds, and every packet is
analysis_tier='rule_based'.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import unicodedata
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from newsroom.harlan_eternity.custody import DEFAULT_ARCHIVE_DIR, validate_source_id
from spec1_bridge.adapters.base_adapter import render_prompt
from spec1_bridge.contracts import SourceArtifact, Spec1LeadPacket, public_interest
from spec1_bridge.exchange import ExchangeEnvelope

logger = logging.getLogger(__name__)

ADAPTER_NAME: Final = "gatepost_importer"
PRODUCER: Final = "gatepost"
RECORD_TYPE: Final = "decision_record"
SUBJECT_DOMAIN: Final = "oregon_civic"
CANON_VERSION: Final = "gp-canon/1"
GENESIS: Final = "0" * 64
SEAL_DOMAIN: Final = b"gatepost/seal/v1\n"
INT_MAX: Final = 2**53 - 1
SOURCE_TIER: Final = "tier_1_primary"
ARTIFACT_KIND: Final = "gatepost_evidence"
CONTENT_TYPE: Final = "application/json; charset=utf-8"
LEAD_FINDING_SUFFIX: Final = ".field_changed"
FIELD_CHANGED_SCORE: Final = 55.0
VERIFIED: Final = "verified"
UNVERIFIED: Final = "unverified"

GATEPOST_NAMESPACE: Final = uuid.UUID("8f2a6c1e-4b3d-5e7f-9a10-2c4d6e8f0b13")

_ESCAPES: Final = {
    '"': '\\"',
    "\\": "\\\\",
    "\b": "\\b",
    "\f": "\\f",
    "\n": "\\n",
    "\r": "\\r",
    "\t": "\\t",
}


class GatepostError(RuntimeError):
    """The gatepost pack cannot be read at all."""


class CanonError(ValueError):
    """A value has no gp-canon/1 form."""


# --- gp-canon/1 ---------------------------------------------------------------


def _canon_str(text: str) -> str:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise CanonError("lone surrogate") from error
    if not unicodedata.is_normalized("NFC", text):
        raise CanonError("string is not NFC")
    out = []
    for char in text:
        escaped = _ESCAPES.get(char)
        if escaped is not None:
            out.append(escaped)
        elif ord(char) < 0x20:
            out.append(f"\\u{ord(char):04x}")
        else:
            out.append(char)
    return '"' + "".join(out) + '"'


def _canon_into(value: Any, out: list[str]) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        if not -INT_MAX <= value <= INT_MAX:
            raise CanonError(f"integer {value} out of range")
        out.append(str(value))
    elif isinstance(value, float):
        raise CanonError("floats are not allowed")
    elif isinstance(value, str):
        out.append(_canon_str(value))
    elif isinstance(value, list):
        out.append("[")
        for index, item in enumerate(value):
            if index:
                out.append(",")
            _canon_into(item, out)
        out.append("]")
    elif isinstance(value, dict):
        out.append("{")
        for index, key in enumerate(sorted(value, key=lambda k: str(k).encode())):
            if not isinstance(key, str):
                raise CanonError("object keys must be strings")
            if index:
                out.append(",")
            out.append(_canon_str(key))
            out.append(":")
            _canon_into(value[key], out)
        out.append("}")
    else:
        raise CanonError(f"unsupported type {type(value).__name__}")


def canon(value: Any) -> bytes:
    """The gp-canon/1 bytes of a JSON value."""
    out: list[str] = []
    _canon_into(value, out)
    return "".join(out).encode("utf-8")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise CanonError(f"duplicate key {key!r}")
        result[key] = value
    return result


def _reject_float(text: str) -> Any:
    raise CanonError(f"float {text}")


def _reject_constant(text: str) -> Any:
    raise CanonError(f"constant {text}")


def parse_canonical(raw: bytes) -> Any:
    """Parse gp-canon/1 JSON strictly: no floats, NaN or duplicate keys."""
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_no_duplicate_keys,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CanonError(f"not JSON: {error}") from error


def key_id_for(public_key: bytes) -> str:
    """gatepost's key_id: the first 16 hex characters of sha256(public key)."""
    return hashlib.sha256(public_key).hexdigest()[:16]


def pinned_keys(hex_keys: str | None) -> dict[str, bytes]:
    """Parse comma-separated Ed25519 public keys (hex) into {key_id: key}."""
    keys: dict[str, bytes] = {}
    for part in (hex_keys or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            key = bytes.fromhex(part)
        except ValueError as error:
            raise GatepostError("a pinned gatepost key is not hex") from error
        if len(key) != 32:
            raise GatepostError("a pinned gatepost key is not 32 bytes")
        keys[key_id_for(key)] = key
    return keys


# --- reading and checking a pack ------------------------------------------------


@dataclass(slots=True)
class ChainRecord:
    line: int
    segment: str
    hash: str
    sealed: dict[str, Any]
    problems: list[str] = field(default_factory=list)
    evidence: dict[str, Any] | None = None
    evidence_bytes: bytes | None = None


@dataclass(slots=True)
class PackCheck:
    """What the checks found. chain_problems apply to every record."""

    chain_id: str | None = None
    records: list[ChainRecord] = field(default_factory=list)
    chain_problems: list[str] = field(default_factory=list)
    verified_seal_seqs: list[int] = field(default_factory=list)

    def status_of(self, record: ChainRecord) -> tuple[str, list[str]]:
        problems = [*self.chain_problems, *record.problems]
        seq = record.sealed.get("seq")
        covered = isinstance(seq, int) and any(
            seal >= seq for seal in self.verified_seal_seqs
        )
        if not covered and not problems:
            problems.append("no seal verified by a pinned key covers this record")
        return (VERIFIED if not problems else UNVERIFIED), problems


def _read_lines(chain_dir: Path, check: PackCheck) -> list[tuple[str, int, bytes]]:
    segments = sorted(chain_dir.glob("seg-*.jsonl"))
    if not segments:
        raise GatepostError(f"no chain segments (seg-*.jsonl) in {chain_dir}")
    lines: list[tuple[str, int, bytes]] = []
    for segment in segments:
        data = segment.read_bytes()
        parts = data.split(b"\n")
        if parts[-1] != b"":
            check.chain_problems.append(f"{segment.name}: last line has no newline")
        for number, raw in enumerate(parts[:-1], start=1):
            lines.append((segment.name, number, raw))
    return lines


def _check_seal(
    record: ChainRecord, signature: Any, keys: dict[str, bytes], check: PackCheck
) -> None:
    sealed = record.sealed
    if not (isinstance(signature, str) and len(signature) == 128):
        record.problems.append("seal signature is missing or not 128 hex characters")
        return
    key = keys.get(str(sealed.get("key_id")))
    if key is None:
        record.problems.append(
            f"seal signed by key {sealed.get('key_id')!r}, which is not pinned"
        )
        return
    try:
        Ed25519PublicKey.from_public_bytes(key).verify(
            bytes.fromhex(signature), SEAL_DOMAIN + canon(sealed)
        )
    except (InvalidSignature, ValueError):
        record.problems.append("seal signature does not verify")
        return
    check.verified_seal_seqs.append(int(sealed["seq"]))


def _attach_evidence(record: ChainRecord, chain_dir: Path) -> None:
    digest = record.sealed.get("evidence_digest")
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        record.problems.append("finding has no sha256 evidence_digest")
        return
    path = chain_dir / "evidence" / f"{digest.removeprefix('sha256:')}.json"
    try:
        data = path.read_bytes()
    except OSError:
        record.problems.append("evidence file is not in the pack")
        return
    if "sha256:" + hashlib.sha256(data).hexdigest() != digest:
        record.problems.append("evidence file does not match its digest")
        return
    try:
        evidence = parse_canonical(data)
        if canon(evidence) != data:
            record.problems.append("evidence file is not canonical")
            return
    except CanonError as error:
        record.problems.append(f"evidence file is not gp-canon/1 JSON: {error}")
        return
    if not isinstance(evidence, dict):
        record.problems.append("evidence file is not a JSON object")
        return
    record.evidence = evidence
    record.evidence_bytes = data


def check_pack(pack_dir: Path | str, keys: dict[str, bytes]) -> PackCheck:
    """Read a pack and check it. Raises GatepostError only if it cannot be read."""
    pack = Path(pack_dir)
    chain_dir = pack / "chain"
    if not chain_dir.is_dir():
        raise GatepostError(f"no chain/ directory in {pack}")
    check = PackCheck()
    if not keys:
        check.chain_problems.append("no gatepost key pinned; seals were not verified")

    expected_seq, previous = 0, GENESIS
    hashes: dict[int, str] = {}
    for segment, number, raw in _read_lines(chain_dir, check):
        try:
            line = parse_canonical(raw)
        except CanonError as error:
            check.chain_problems.append(f"{segment}:{number}: {error}")
            continue
        if (
            not isinstance(line, dict)
            or not {"h", "s"} <= set(line)
            or not set(line) <= {"h", "s", "n", "sig"}
            or not isinstance(line["s"], dict)
        ):
            check.chain_problems.append(f"{segment}:{number}: not a gp-canon/1 line")
            continue
        sealed: dict[str, Any] = line["s"]
        record = ChainRecord(number, segment, str(line["h"]), sealed)
        check.records.append(record)

        if sealed.get("canon_version") != CANON_VERSION:
            record.problems.append(f"canon_version {sealed.get('canon_version')!r}")
        try:
            if canon(line) != raw:
                record.problems.append("line is not canonical")
            if hashlib.sha256(canon(sealed)).hexdigest() != record.hash:
                record.problems.append("hash does not match: record altered")
        except CanonError as error:
            record.problems.append(f"not gp-canon/1: {error}")
        if "n" in line:
            record.problems.append("record has notes outside the hash")
        # As in gatepost's own verifier, a broken record breaks the chain.
        check.chain_problems.extend(
            f"seq {sealed.get('seq')!r}: {p}" for p in record.problems
        )

        seq = sealed.get("seq")
        if not isinstance(seq, int) or seq != expected_seq:
            check.chain_problems.append(
                f"seq {seq!r} where {expected_seq} was expected: record missing, "
                "added or reordered"
            )
        if sealed.get("prev_hash") != previous:
            check.chain_problems.append(
                f"seq {seq!r}: prev_hash does not match the record before it"
            )
        if check.chain_id is None:
            check.chain_id = str(sealed.get("chain_id"))
        elif sealed.get("chain_id") != check.chain_id:
            check.chain_problems.append(f"seq {seq!r}: chain_id differs")
        if isinstance(seq, int):
            hashes[seq] = record.hash
            expected_seq = seq + 1
        previous = record.hash

        kind = sealed.get("kind")
        if kind == "seal":
            if keys:
                _check_seal(record, line.get("sig"), keys, check)
            check.chain_problems.extend(
                f"seal seq {seq!r}: {problem}"
                for problem in record.problems
                if f"seq {seq!r}: {problem}" not in check.chain_problems
            )
        elif "sig" in line:
            record.problems.append("signature on a record that is not a seal")
        if kind == "finding":
            _attach_evidence(record, chain_dir)

    _check_anchor(pack / "anchor.json", check, hashes)
    return check


def _check_anchor(path: Path, check: PackCheck, hashes: dict[int, str]) -> None:
    try:
        anchor = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        check.chain_problems.append(
            "no readable anchor.json; a cut-off tail is undetectable"
        )
        return
    seq = anchor.get("seq") if isinstance(anchor, dict) else None
    if not isinstance(anchor, dict) or anchor.get("chain_id") != check.chain_id:
        check.chain_problems.append("anchor is for another chain")
    elif seq not in hashes:
        check.chain_problems.append(f"chain is cut off before the anchor (seq {seq})")
    elif hashes[seq] != anchor.get("h"):
        check.chain_problems.append("hash at the anchored seq differs from the anchor")


# --- envelopes and leads ----------------------------------------------------------


@dataclass(slots=True)
class GatepostImport:
    """Every finding as an envelope, the leads made from them, and counts."""

    records: list[ExchangeEnvelope] = field(default_factory=list)
    packets: list[Spec1LeadPacket] = field(default_factory=list)
    unverified: dict[str, list[str]] = field(default_factory=dict)
    skipped_known: int = 0


def record_id_for(chain_id: str, seq: Any) -> str:
    return f"{chain_id}/{seq}"


def lead_id_for(chain_id: str, record: ChainRecord) -> str:
    key = f"{chain_id}:{record.sealed.get('seq')}:{record.hash}"
    return str(uuid.uuid5(GATEPOST_NAMESPACE, key))


def _parse_time(value: Any) -> datetime:
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def to_envelope(
    check: PackCheck, record: ChainRecord, status: str, problems: list[str]
) -> ExchangeEnvelope:
    sealed = record.sealed
    return ExchangeEnvelope(
        producer=PRODUCER,
        record_type=RECORD_TYPE,
        record_id=record_id_for(str(check.chain_id), sealed.get("seq")),
        created_at=_parse_time(sealed.get("recorded_at") or sealed.get("occurred_at")),
        payload={
            "hash": record.hash,
            "sealed": sealed,
            "evidence": record.evidence,
            "verification": {"status": status, "problems": [str(p) for p in problems]},
        },
    )


def seal_evidence(
    data: bytes, source_id: str, *, archive_dir: Path, captured_at: datetime
) -> Path:
    """Write the evidence file's exact bytes as a read-only blob, like custody's."""
    validate_source_id(source_id)
    digest = hashlib.sha256(data).hexdigest()
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = captured_at.strftime("%Y%m%dT%H%M%S%fZ")
    final_path = archive_dir / f"{source_id}_{stamp}_{digest[:12]}.blob"
    descriptor, temp_name = tempfile.mkstemp(dir=archive_dir, suffix=".partial")
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.chmod(0o444)
        temp_path.replace(final_path)
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return final_path


def _lead_source(evidence: dict[str, Any]) -> tuple[str, str] | None:
    """(OLIS query URL, OLIS action text) from a per-measure finding's evidence."""
    after = evidence.get("after")
    if not isinstance(after, dict):
        return None
    url, action = after.get("measure_query"), after.get("history_action")
    if not (isinstance(url, str) and url.startswith("https://") and action):
        return None
    return url, str(action)


def import_gatepost(
    pack_dir: Path | str,
    keys: dict[str, bytes],
    allocate_source_id: Callable[[], str],
    *,
    is_known: Callable[[str], bool] = lambda _lead_id: False,
    archive_dir: Path = DEFAULT_ARCHIVE_DIR,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> GatepostImport:
    """Check a gatepost pack, wrap every finding, and emit leads. See the module."""
    check = check_pack(pack_dir, keys)
    chain_id = str(check.chain_id)
    result = GatepostImport()

    for record in check.records:
        if record.sealed.get("kind") != "finding":
            continue
        status, problems = check.status_of(record)
        result.records.append(to_envelope(check, record, status, problems))
        rid = record_id_for(chain_id, record.sealed.get("seq"))
        if status != VERIFIED:
            result.unverified[rid] = problems
            continue
        finding_type = str(record.sealed.get("finding_type") or "")
        if not finding_type.endswith(LEAD_FINDING_SUFFIX):
            continue
        assert record.evidence is not None and record.evidence_bytes is not None
        source = _lead_source(record.evidence)
        if source is None:
            logger.warning("gatepost %s: no OLIS URL or action text; not a lead", rid)
            continue
        lead_id = lead_id_for(chain_id, record)
        if is_known(lead_id):
            result.skipped_known += 1
            continue
        result.packets.append(
            _packet(
                chain_id,
                record,
                source,
                lead_id,
                allocate_source_id,
                archive_dir,
                clock,
            )
        )

    reasons = Counter(p for problems in result.unverified.values() for p in problems)
    for reason, count in reasons.most_common():
        logger.warning(
            "gatepost %s: %d findings unverified: %s", chain_id, count, reason
        )
    logger.info(
        "gatepost %s: %d findings, %d unverified, %d leads, %d already known",
        chain_id,
        len(result.records),
        len(result.unverified),
        len(result.packets),
        result.skipped_known,
    )
    return result


def _packet(
    chain_id: str,
    record: ChainRecord,
    source: tuple[str, str],
    lead_id: str,
    allocate_source_id: Callable[[], str],
    archive_dir: Path,
    clock: Callable[[], datetime],
) -> Spec1LeadPacket:
    sealed = record.sealed
    assert record.evidence_bytes is not None
    url, excerpt = source
    captured_at = clock()
    source_id = allocate_source_id()
    blob = seal_evidence(
        record.evidence_bytes,
        source_id,
        archive_dir=archive_dir,
        captured_at=captured_at,
    )
    artifact = SourceArtifact(
        source_id=source_id,
        tier=SOURCE_TIER,
        origin_url=url,
        sha256_hash=hashlib.sha256(record.evidence_bytes).hexdigest(),
        raw_payload_path=str(blob),
        captured_at=captured_at,
        metadata={
            "kind": ARTIFACT_KIND,
            "content_type": CONTENT_TYPE,
            "engine": "gatepost",
            "subject_domain": SUBJECT_DOMAIN,
            "chain_id": chain_id,
            "seq": sealed.get("seq"),
            "record_hash": record.hash,
            "finding_type": sealed.get("finding_type"),
            "subject": sealed.get("subject"),
            "claim": sealed.get("claim"),
            "verification": VERIFIED,
        },
    )
    claim = str(sealed.get("claim") or "")
    question, reason = public_interest(
        None,
        None,
        f"What changed in Oregon's public legislative record: {claim}",
        "When an official record changes, the public needs to know what it said "
        "before, what it says now, and when it changed.",
    )
    prompt = render_prompt(
        f"RECORD CHANGE: {sealed.get('subject')}",
        {
            "Finding (gatepost, signed)": claim,
            "Finding type": str(sealed.get("finding_type")),
            "Recorded": str(sealed.get("recorded_at")),
            "Chain record": f"{chain_id} seq {sealed.get('seq')}",
        },
        [artifact],
        (
            "Draft a nonpartisan, factual account of this change in the public "
            "record from the sealed evidence. Say what the record showed before, "
            "what it shows now, and when each was retrieved."
        ),
    )
    return Spec1LeadPacket(
        lead_id=lead_id,
        timestamp=_parse_time(sealed.get("occurred_at")),
        adapter_name=ADAPTER_NAME,
        anomaly_score=FIELD_CHANGED_SCORE,
        evidence_bar_passed=bool(excerpt),
        source_artifacts=[artifact],
        verbatim_excerpts={source_id: excerpt},
        paste_ready_prompt=prompt,
        analysis_tier="rule_based",
        public_question=question,
        public_interest_reason=reason,
    )
