"""Gateway settings, read from the environment once at start-up."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
HOST: Final = "127.0.0.1"
PORT: Final = 8001
DEFAULT_DSN: Final = "dbname=radiant_ledger"
FREE_DOSSIER_DELAY_DAYS: Final = 7
FREE_DOSSIER_SAMPLE: Final = 3


def _path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


@dataclass(frozen=True, slots=True)
class Settings:
    dsn: str
    ledger_path: Path
    dossier_dir: Path
    fleet_run_log: Path
    archive_root: Path
    pdx1_api_url: str | None = None
    pdx1_api_key: str | None = None
    pdx1_store_path: Path | None = None
    desk_token: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        values = os.environ if env is None else env
        return cls(
            dsn=values.get("RADIANT_DSN") or values.get("DATABASE_URL") or DEFAULT_DSN,
            ledger_path=_path(values.get("PLATFORM_LEDGER_PATH"))
            or REPO_ROOT / "data" / "platform_gateway.jsonl",
            dossier_dir=_path(values.get("FIELD_DOSSIER_DIR"))
            or REPO_ROOT / "generated" / "field_dossiers",
            fleet_run_log=REPO_ROOT / "data" / "fleet_runs.jsonl",
            archive_root=REPO_ROOT,
            pdx1_api_url=(values.get("PDX1_API_URL") or "").rstrip("/") or None,
            pdx1_api_key=values.get("PDX1_API_KEY") or None,
            pdx1_store_path=_path(values.get("PDX1_STORE_PATH")),
            desk_token=values.get("PLATFORM_DESK_TOKEN") or None,
        )
