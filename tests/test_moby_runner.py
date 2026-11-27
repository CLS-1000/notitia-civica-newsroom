from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from spec1_bridge.exchange import ExchangeEnvelope
from spec1_bridge.moby_runner import (
    MOBY_SOURCE_TIER,
    entry_to_envelope,
    parse_manifest_line,
    run_manifest,
    write_envelopes,
)


class _FakeCursor:
    def __init__(self, row: tuple[Any, ...] | None = None, rowcount: int = 1) -> None:
        self._row = row
        self.rowcount = rowcount

    def fetchone(self) -> tuple[Any, ...] | None:
        return self._row


class _FakeConn:
    def __init__(self) -> None:
        self._seq = 100
        self.rows: dict[str, str] = {}

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> _FakeCursor:
        if "nextval(" in sql:
            self._seq += 1
            return _FakeCursor((self._seq,))
        if "SELECT source_id FROM source_registry" in sql:
            return _FakeCursor(None)
        if "INSERT INTO source_registry" in sql:
            source_id = str(params[0])
            raw_sha256 = str(params[4])
            if source_id in self.rows:
                return _FakeCursor(rowcount=0)
            self.rows[source_id] = raw_sha256
            return _FakeCursor(rowcount=1)
        if "SELECT raw_sha256 FROM source_registry" in sql:
            source_id = str(params[0])
            digest = self.rows.get(source_id)
            return _FakeCursor((digest,) if digest is not None else None)
        raise AssertionError(f"unexpected SQL: {sql}")


def test_moby_entry_to_envelope_roundtrip(tmp_path: Path) -> None:
    payload = b"moby harvested json"
    digest = hashlib.sha256(payload).hexdigest()
    line = json.dumps(
        {
            "domain": "example.org",
            "retrieved_at_utc": "2026-11-26T10:00:00Z",
            "analysis_tier": "rule_based",
            "sha256": digest,
            "file": "blobs/example.json",
        }
    )
    entry = parse_manifest_line(line)
    envelope = entry_to_envelope(entry, source_id="S-101")

    assert envelope.producer == "moby-dork"
    assert envelope.record_type == "harvest_source"
    assert envelope.record_id == "S-101"
    assert envelope.created_at == datetime(2026, 11, 26, 10, 0, tzinfo=UTC)
    assert envelope.payload["tier"] == MOBY_SOURCE_TIER
    assert envelope.payload["analysis_tier"] == "rule_based"

    out = tmp_path / "moby.jsonl"
    assert write_envelopes([envelope], out) == 1
    parsed = ExchangeEnvelope.from_json(out.read_text(encoding="utf-8").strip())
    assert parsed == envelope


def test_run_manifest_emits_envelopes_and_skips_bad_digest(tmp_path: Path) -> None:
    good_bytes = b'{"ok": true}'
    good_sha = hashlib.sha256(good_bytes).hexdigest()
    (tmp_path / "good.json").write_bytes(good_bytes)
    (tmp_path / "bad.json").write_bytes(b"tampered")

    manifest = tmp_path / "harvest_manifest.jsonl"
    manifest.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "domain": "good.example",
                        "retrieved_at_utc": "2026-11-26T10:00:00Z",
                        "analysis_tier": "rule_based",
                        "sha256": good_sha,
                        "file": "good.json",
                    }
                ),
                json.dumps(
                    {
                        "domain": "bad.example",
                        "retrieved_at_utc": "2026-11-26T10:00:00Z",
                        "analysis_tier": "rule_based",
                        "sha256": good_sha,
                        "file": "bad.json",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    conn = _FakeConn()
    report = run_manifest(manifest, conn, base_dir=tmp_path)  # type: ignore[arg-type]

    assert report.registered == ["S-101"]
    assert len(report.rejected) == 1
    assert len(report.envelopes) == 1
    assert report.envelopes[0].record_id == "S-101"
    assert report.envelopes[0].producer == "moby-dork"


def test_manifest_receipt_envelope_omits_analysis_tier() -> None:
    line = json.dumps(
        {
            "source_id": "S-202",
            "url": "https://www.oregon.gov/doc.pdf",
            "tier": "tier_1_primary",
            "raw_sha256": "b" * 64,
            "archive_path": "archive/warc/S-202.blob",
            "retrieved_at": "2026-11-26T10:00:00Z",
        }
    )
    entry = parse_manifest_line(line)
    envelope = entry_to_envelope(entry)

    assert envelope.producer == "newsroom"
    assert envelope.record_id == "S-202"
    assert "analysis_tier" not in envelope.payload
