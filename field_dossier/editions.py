"""A beat's latest edition as the ledger recorded it, for review and sign-off.

Standard library only. Reads field_dossiers.jsonl (never the SQLite table, which
holds only each record's latest state) and the broadsheet rendered for that run,
and re-hashes every sealed payload the edition rests on.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from field_dossier.records import PUBLISHABLE_TIERS

LEDGER_NAME: Final = "field_dossiers.jsonl"
EDITIONS_DIR: Final = "editions"
_RUN_ID: Final = re.compile(r"run-([0-9a-f]{12})")


@dataclass(frozen=True, slots=True)
class Edition:
    beat: str
    dossier_id: str
    run_id: str
    edition_date: str
    records: tuple[dict[str, Any], ...]
    html_path: Path
    html: str
    custody: dict[str, str] = field(default_factory=dict)

    @property
    def verified(self) -> tuple[dict[str, Any], ...]:
        return tuple(
            r for r in self.records if r.get("analysis_tier") in PUBLISHABLE_TIERS
        )

    @property
    def html_run_id(self) -> str | None:
        found = _RUN_ID.search(self.html)
        return found.group(1) if found else None

    @property
    def verified_source_ids(self) -> list[str]:
        return sorted(
            {
                str(item["source_id"])
                for record in self.verified
                for item in record.get("evidence", [])
            }
        )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def custody_status(item: dict[str, Any]) -> str:
    path = Path(str(item.get("archive_path") or ""))
    if not path.is_file():
        return "missing"
    return "match" if sha256_file(path) == item.get("sha256") else "mismatch"


def broadsheet_path(dossier_dir: Path, beat: str) -> Path:
    return dossier_dir / f"field-dossier_{beat}.html"


def latest_edition(dossier_dir: Path, beat: str) -> Edition | None:
    """The beat's most recent run in the ledger, or None if it was never run."""
    ledger = dossier_dir / LEDGER_NAME
    if not ledger.is_file():
        return None
    runs: dict[str, list[dict[str, Any]]] = {}
    order: list[str] = []
    with ledger.open(encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("beat") != beat or "run_id" not in row or "record_id" not in row:
                continue
            run_id = str(row["run_id"])
            if run_id not in runs:
                runs[run_id] = []
                order.append(run_id)
            runs[run_id].append(row)
    if not order:
        return None
    run_id = order[-1]
    records = tuple(runs[run_id])
    html_path = broadsheet_path(dossier_dir, beat)
    html = html_path.read_text(encoding="utf-8") if html_path.is_file() else ""
    custody = {
        str(item["source_id"]): custody_status(item)
        for record in records
        for item in record.get("evidence", [])
    }
    return Edition(
        beat=beat,
        dossier_id=str(records[0]["dossier_id"]),
        run_id=run_id,
        edition_date=str(records[0]["edition"]),
        records=records,
        html_path=html_path,
        html=html,
        custody=custody,
    )


def append_event(dossier_dir: Path, event: dict[str, Any]) -> None:
    """One fsynced line in the Field Dossier ledger, before any database write."""
    ledger = dossier_dir / LEDGER_NAME
    ledger.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(event, sort_keys=True, separators=(",", ":"), default=str)
    with ledger.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
        handle.flush()
        os.fsync(handle.fileno())
