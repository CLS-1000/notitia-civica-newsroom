"""The Capture -> Lock -> Score contract: EvidencePackage, TangibleRecord, FieldDossier."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from typing import Any, Final, Literal

RULE_BASED: Final = "rule_based"
LLM_VERIFIED: Final = "llm_verified"
LLM_REJECTED: Final = "llm_rejected"
# The whole claim was checked exactly in code against the seal, and the model did
# not confirm it. Not llm_verified, so never promoted or publishable as one.
CODE_VERIFIED: Final = "code_verified"

AnalysisTier = Literal["rule_based", "llm_verified", "llm_rejected", "code_verified"]


def canonical_json(value: Any) -> str:
    """Stable JSON: sorted keys, no whitespace, so equal content hashes equal."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class EvidencePackage:
    """Capture: one sealed payload and the SHA-256 of its raw bytes."""

    source_id: str
    source_name: str
    origin_url: str
    sha256: str
    captured_at: str
    archive_path: str
    tier: str
    kind: str
    fixture: bool = False


@dataclass(frozen=True, slots=True)
class TangibleRecord:
    """Lock: one lead, frozen with a content hash over everything it claims."""

    record_id: str
    beat: str
    producer: str
    title: str
    central_finding: str
    reference: str
    record_date: str
    score: float
    signal: str
    open_question: str
    records_to_pull: tuple[str, ...]
    evidence: tuple[EvidencePackage, ...]
    excerpt: str
    location: str
    quarantine: str = ""
    analysis_tier: AnalysisTier = "rule_based"
    verifier_model: str = ""
    verifier_note: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def locked_fields(self) -> dict[str, Any]:
        """What the content hash covers. Verification state is not part of it."""
        data = asdict(self)
        for key in ("analysis_tier", "verifier_model", "verifier_note"):
            data.pop(key)
        return data

    @property
    def content_hash(self) -> str:
        return sha256_text(canonical_json(self.locked_fields()))

    @property
    def is_fixture(self) -> bool:
        return any(item.fixture for item in self.evidence)

    def with_verdict(self, tier: AnalysisTier, model: str, note: str) -> TangibleRecord:
        return replace(
            self, analysis_tier=tier, verifier_model=model, verifier_note=note
        )

    def as_ledger_row(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "content_hash": self.content_hash,
            "is_fixture": self.is_fixture,
        }


def record_id_for(beat: str, producer: str, key: str) -> str:
    """A stable id, so the same lead in a later edition is recognised."""
    return sha256_text(f"{beat}:{producer}:{key}")[:24]


@dataclass(frozen=True, slots=True)
class SourceStatus:
    """How one producer fared in this run, for the masthead and the ledger."""

    producer: str
    label: str
    state: str  # 'live', 'fixture', 'not_configured', 'failed', 'empty', 'offline'
    records: int = 0
    note: str = ""


@dataclass(frozen=True, slots=True)
class FieldDossier:
    """Score: one beat's edition, its ranked records, and how it was produced."""

    beat: str
    edition_date: str
    as_of: str
    records: tuple[TangibleRecord, ...]
    sources: tuple[SourceStatus, ...]
    errors: tuple[str, ...] = ()

    @property
    def verified(self) -> tuple[TangibleRecord, ...]:
        return tuple(
            item for item in self.records if item.analysis_tier == LLM_VERIFIED
        )

    @property
    def code_verified(self) -> tuple[TangibleRecord, ...]:
        """Leads whose whole claim passed the exact code check; still leads."""
        return tuple(
            item for item in self.records if item.analysis_tier == CODE_VERIFIED
        )

    @property
    def leads(self) -> tuple[TangibleRecord, ...]:
        return tuple(
            item for item in self.records if item.analysis_tier != LLM_VERIFIED
        )

    @property
    def run_id(self) -> str:
        hashes = sorted(item.content_hash for item in self.records)
        return sha256_text(canonical_json([self.beat, self.edition_date, hashes]))[:12]

    @property
    def dossier_id(self) -> str:
        return f"DOSSIER-{self.edition_date}-{self.beat.upper()}"
