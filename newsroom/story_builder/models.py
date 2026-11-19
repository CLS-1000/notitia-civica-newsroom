"""What a story candidate is made of.

A candidate groups records into one proposed story. It is unverified input for
the desk: every number is recomputed from the records it lists, every record
names the sealed source it was read from, and nothing here decides whether the
story is true or publishable. The desk's drafter, gates and sign-off do that.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Final

from newsroom.penfield_desk.cockpit import SERIES_CODES, STAGE_CODES

TRIGGERS: Final = frozenset({"change", "pattern", "comparison"})
INPUT_STATUS: Final = "unverified_input"
INPUT_LABEL: Final = "Unverified input"


class CandidateError(ValueError):
    """A candidate breaks one of the rules a story candidate must keep."""


@dataclass(frozen=True, slots=True)
class RecordRef:
    """One record a candidate rests on, and where it was read from.

    excerpt is the record exactly as it appears in the sealed source, so an
    editor can find it in the blob byte for byte.
    """

    record_id: str
    source_id: str
    tier: str
    label: str
    excerpt: str
    provenance: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Number:
    """One figure the candidate proposes, with the records it was computed from."""

    key: str
    label: str
    value: float | int | str
    unit: str
    record_ids: tuple[str, ...]
    method: str = ""


@dataclass(slots=True)
class Candidate:
    key: str
    builder: str
    trigger_kind: str
    series: str
    stage: str
    title: str
    why_news: str
    numbers: list[Number]
    records: list[RecordRef]
    source_ids: list[str]
    jurisdiction: str | None = None
    topics: list[str] = field(default_factory=list)
    thread: str | None = None
    caveats: list[str] = field(default_factory=list)
    table: list[dict[str, Any]] = field(default_factory=list)
    question: str = ""

    @property
    def record_ids(self) -> list[str]:
        return [record.record_id for record in self.records]

    def validate(self) -> None:
        """Raise CandidateError unless every hard rule holds."""
        problems: list[str] = []
        if self.trigger_kind not in TRIGGERS:
            problems.append(f"unknown trigger {self.trigger_kind!r}")
        if self.series not in SERIES_CODES:
            problems.append(f"unknown series {self.series!r}")
        if self.stage not in STAGE_CODES:
            problems.append(f"unknown stage {self.stage!r}")
        if not self.why_news.strip() or not self.title.strip():
            problems.append("a candidate needs a title and a reason it is news")
        ids = self.record_ids
        if len(set(ids)) != len(ids):
            problems.append("a record is attached twice")
        if len(set(ids)) < 2:
            problems.append("a single record is not a story")
        if not self.numbers:
            problems.append("a candidate needs at least one number")
        known = set(ids)
        for number in self.numbers:
            if not number.record_ids:
                problems.append(f"number {number.key!r} cites no record")
            missing = set(number.record_ids) - known
            if missing:
                problems.append(
                    f"number {number.key!r} cites {len(missing)} record(s) "
                    "not attached to the candidate"
                )
        sources = set(self.source_ids)
        if not sources:
            problems.append("a candidate needs a sealed source")
        stray = {record.source_id for record in self.records} - sources
        if stray:
            problems.append(f"records cite sources not listed: {sorted(stray)}")
        if problems:
            raise CandidateError("; ".join(problems))

    def number_payload(self) -> list[dict[str, Any]]:
        return [
            {**asdict(number), "record_ids": list(number.record_ids)}
            for number in self.numbers
        ]

    def record_payload(self) -> list[dict[str, Any]]:
        return [asdict(record) for record in self.records]
