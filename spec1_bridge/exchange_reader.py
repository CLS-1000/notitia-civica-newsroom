"""Read a JSON Lines stream of ExchangeEnvelopes the way docs/ecosystem-exchange.md
says a consumer must.

Every line is validated before its payload is read. A line is refused, counted
and logged, never dropped silently, when it:

- is not a valid version 1 envelope (bad JSON, unknown field, wrong version);
- comes from a producer other than the one the caller expects;
- carries a record_type the caller does not handle;
- repeats a (producer, record_id) already read in this stream.

Blank lines are skipped. The reader never raises on a bad line; it raises
EnvelopeStreamError only when the file itself cannot be read.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from spec1_bridge.exchange import ExchangeEnvelope

logger = logging.getLogger(__name__)


class EnvelopeStreamError(RuntimeError):
    """The envelope stream cannot be opened or read."""


@dataclass(slots=True)
class EnvelopeRead:
    """Envelopes that passed, and why the others were refused, by line number."""

    envelopes: list[ExchangeEnvelope] = field(default_factory=list)
    refused: dict[int, str] = field(default_factory=dict)

    @property
    def refused_by_reason(self) -> Counter[str]:
        return Counter(reason.split(":", 1)[0] for reason in self.refused.values())


def read_envelope_lines(
    lines: Iterable[str],
    *,
    producer: str,
    record_types: Iterable[str],
    source: str = "stream",
) -> EnvelopeRead:
    """Validate envelope lines from one producer. See the module docstring."""
    allowed = frozenset(record_types)
    result = EnvelopeRead()
    seen: set[tuple[str, str]] = set()
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            envelope = ExchangeEnvelope.from_json(line)
        except ValidationError as error:
            first = error.errors()[0]
            where = ".".join(str(part) for part in first.get("loc", ())) or "line"
            result.refused[number] = f"invalid: {where}: {first.get('msg', 'invalid')}"
            continue
        if envelope.producer != producer:
            result.refused[number] = (
                f"wrong_producer: {envelope.producer!r}, expected {producer!r}"
            )
            continue
        if envelope.record_type not in allowed:
            result.refused[number] = f"unhandled_record_type: {envelope.record_type!r}"
            continue
        identity = (envelope.producer, envelope.record_id)
        if identity in seen:
            result.refused[number] = f"duplicate: {envelope.record_id!r}"
            continue
        seen.add(identity)
        result.envelopes.append(envelope)

    for number, reason in sorted(result.refused.items()):
        logger.warning("%s line %d refused: %s", source, number, reason)
    logger.info(
        "%s: %d envelopes read from %s, %d lines refused",
        source,
        len(result.envelopes),
        producer,
        len(result.refused),
    )
    return result


def read_envelope_file(
    path: Path | str, *, producer: str, record_types: Iterable[str]
) -> EnvelopeRead:
    """Read and validate a JSON Lines file of envelopes from one producer."""
    stream_path = Path(path)
    try:
        text = stream_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise EnvelopeStreamError(f"cannot read {stream_path}: {error}") from error
    return read_envelope_lines(
        text.splitlines(),
        producer=producer,
        record_types=record_types,
        source=stream_path.name,
    )
