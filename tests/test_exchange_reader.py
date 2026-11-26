"""spec1_bridge.exchange_reader: the consumer side of the exchange standard.

Every envelope here is an invented FIXTURE, not a real record.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from spec1_bridge.exchange import ExchangeEnvelope
from spec1_bridge.exchange_reader import (
    EnvelopeStreamError,
    read_envelope_file,
    read_envelope_lines,
)

CREATED = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


def line(**overrides: Any) -> str:
    values: dict[str, Any] = {
        "producer": "proc_track",
        "record_type": "chamber_flow",
        "record_id": "fixture-1",
        "created_at": CREATED,
        "payload": {"fixture": True},
    } | overrides
    return ExchangeEnvelope(**values).to_json()


def read(lines: list[str]) -> Any:
    return read_envelope_lines(
        lines, producer="proc_track", record_types={"chamber_flow"}
    )


def test_valid_lines_are_read_in_order() -> None:
    result = read([line(record_id="a"), line(record_id="b")])
    assert [item.record_id for item in result.envelopes] == ["a", "b"]
    assert result.refused == {}


def test_blank_lines_are_skipped_not_refused() -> None:
    result = read(["", line(), "   "])
    assert len(result.envelopes) == 1
    assert result.refused == {}


def test_each_bad_line_is_refused_with_its_line_number() -> None:
    unknown_field = json.loads(line(record_id="x"))
    unknown_field["record_typ"] = "chamber_flow"
    future = json.loads(line(record_id="y"))
    future["schema_version"] = "2"
    result = read(
        [
            line(record_id="ok"),
            "{not json",
            json.dumps(unknown_field),
            json.dumps(future),
            line(record_id="z", producer="gatepost"),
            line(record_id="w", record_type="brief"),
            line(record_id="ok"),
        ]
    )
    assert [item.record_id for item in result.envelopes] == ["ok"]
    reasons = {number: text.split(":", 1)[0] for number, text in result.refused.items()}
    assert reasons == {
        2: "invalid",
        3: "invalid",
        4: "invalid",
        5: "wrong_producer",
        6: "unhandled_record_type",
        7: "duplicate",
    }
    assert result.refused_by_reason["invalid"] == 3


def test_refusals_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="spec1_bridge.exchange_reader"):
        read(["{not json"])
    assert "line 1 refused: invalid" in caplog.text


def test_new_producers_are_accepted() -> None:
    for producer, record_type in (
        ("lead_hunter", "lead"),
        ("threat-signal-console", "threat_signal"),
    ):
        result = read_envelope_lines(
            [line(producer=producer, record_type=record_type)],
            producer=producer,
            record_types={record_type},
        )
        assert len(result.envelopes) == 1


def test_file_reader(tmp_path: Path) -> None:
    stream = tmp_path / "fixture_chamber_flow.jsonl"
    stream.write_text(line(record_id="a") + "\n" + line(record_id="b") + "\n")
    result = read_envelope_file(
        stream, producer="proc_track", record_types={"chamber_flow"}
    )
    assert len(result.envelopes) == 2


def test_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(EnvelopeStreamError, match="cannot read"):
        read_envelope_file(
            tmp_path / "missing.jsonl", producer="proc_track", record_types=set()
        )
