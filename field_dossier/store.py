"""The Field Dossier ledger: fsynced append-only JSONL first, then SQLite WAL.

The JSONL file is the record of what each edition held. Every line is flushed
and fsynced before the SQLite state is touched, so a crash between the two
leaves the ledger ahead of the table, never behind it.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Final

from field_dossier.records import FieldDossier, TangibleRecord, canonical_json
from spec1_bridge.adapters.base_adapter import connect_sqlite

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
OUTPUT_DIR: Final = REPO_ROOT / "generated" / "field_dossiers"
LEDGER_NAME: Final = "field_dossiers.jsonl"
DATABASE_NAME: Final = "field_dossiers.db"
ARCHIVE_NAME: Final = "archive"

# Sealed payloads go to the Field Dossier archive, not the newsroom's. Source
# ids still satisfy the custody format (S-<digits>), and start far above the
# newsroom's Postgres sequence so the two can never be mistaken for each other.
SOURCE_ID_BASE: Final = 900_000_000

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS field_dossier_records (
    record_id     TEXT PRIMARY KEY,
    beat          TEXT NOT NULL,
    producer      TEXT NOT NULL,
    content_hash  TEXT NOT NULL,
    analysis_tier TEXT NOT NULL,
    is_fixture    INTEGER NOT NULL,
    first_edition TEXT NOT NULL,
    last_edition  TEXT NOT NULL,
    last_run_id   TEXT NOT NULL,
    payload       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS field_dossier_records_beat
    ON field_dossier_records (beat, last_edition);
CREATE TABLE IF NOT EXISTS field_dossier_source_ids (
    seq INTEGER PRIMARY KEY AUTOINCREMENT
);
"""


class DossierStore:
    def __init__(self, root: Path = OUTPUT_DIR) -> None:
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        self.ledger_path = root / LEDGER_NAME
        self.database_path = root / DATABASE_NAME
        self.archive_dir = root / ARCHIVE_NAME
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return connect_sqlite(self.database_path)

    def allocate_source_id(self) -> str:
        conn = self._connect()
        try:
            with conn:
                cursor = conn.execute(
                    "INSERT INTO field_dossier_source_ids DEFAULT VALUES"
                )
                seq = cursor.lastrowid
        finally:
            conn.close()
        if seq is None:
            raise RuntimeError("could not allocate a source id")
        return f"S-{SOURCE_ID_BASE + seq}"

    def append_ledger(self, dossier: FieldDossier) -> int:
        """Append one line per record, fsynced, and return how many were written."""
        lines = [
            canonical_json(
                {
                    "edition": dossier.edition_date,
                    "as_of": dossier.as_of,
                    "dossier_id": dossier.dossier_id,
                    "run_id": dossier.run_id,
                    **record.as_ledger_row(),
                }
            )
            for record in dossier.records
        ]
        if not lines:
            return 0
        with self.ledger_path.open("a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return len(lines)

    def upsert(self, dossier: FieldDossier) -> None:
        conn = self._connect()
        try:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO field_dossier_records (
                        record_id, beat, producer, content_hash, analysis_tier,
                        is_fixture, first_edition, last_edition, last_run_id, payload
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (record_id) DO UPDATE SET
                        content_hash  = excluded.content_hash,
                        analysis_tier = excluded.analysis_tier,
                        is_fixture    = excluded.is_fixture,
                        last_edition  = excluded.last_edition,
                        last_run_id   = excluded.last_run_id,
                        payload       = excluded.payload
                    """,
                    [
                        (
                            record.record_id,
                            record.beat,
                            record.producer,
                            record.content_hash,
                            record.analysis_tier,
                            int(record.is_fixture),
                            dossier.edition_date,
                            dossier.edition_date,
                            dossier.run_id,
                            canonical_json(record.as_ledger_row()),
                        )
                        for record in dossier.records
                    ],
                )
        finally:
            conn.close()

    def commit(self, dossier: FieldDossier) -> int:
        """Ledger first, then SQLite."""
        written = self.append_ledger(dossier)
        self.upsert(dossier)
        return written

    def count(self, beat: str | None = None) -> int:
        conn = self._connect()
        try:
            if beat is None:
                row = conn.execute(
                    "SELECT count(*) FROM field_dossier_records"
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT count(*) FROM field_dossier_records WHERE beat = ?", (beat,)
                ).fetchone()
        finally:
            conn.close()
        return int(row[0])


def read_ledger(path: Path) -> Iterable[dict[str, object]]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def dedupe(records: Iterable[TangibleRecord]) -> list[TangibleRecord]:
    """One record per record_id, keeping the higher score, then sort for output.

    Ordering is score descending, then record_id, so an edition with the same
    records always renders in the same order.
    """
    best: dict[str, TangibleRecord] = {}
    for record in records:
        held = best.get(record.record_id)
        if held is None or record.score > held.score:
            best[record.record_id] = record
    return sorted(best.values(), key=lambda item: (-item.score, item.record_id))
