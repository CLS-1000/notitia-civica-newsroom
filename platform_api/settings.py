"""Gateway settings, read once at start-up from the repo's .env and the environment.

Precedence follows spec1_bridge.model_config: <repo>/.env, then the process
environment. The .env file is parsed as plain KEY=VALUE lines and never
executed. On the Hetzner VM, systemd's EnvironmentFile points at the same file.

Deployment values (URLs, tokens, keys, origins) have no defaults here: an
unset value turns its feature off rather than pointing somewhere guessed.

PLATFORM_ROLE:
- desk (default): the laptop. Mounts POST /api/v1/fleet/run, which also
  refuses any request that came through a proxy.
- edge: the public VM behind Caddy. Never mounts /fleet/run and never imports
  engine, collector or Fleet code. Mounts POST /api/v1/internal/sync, which
  accepts only bundles signed with SYNC_INGEST_TOKEN.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final, Literal

from spec1_bridge.model_config import parse_dotenv

REPO_ROOT: Final = Path(__file__).resolve().parents[1]
HOST: Final = "127.0.0.1"
PORT: Final = 8001
DEFAULT_DSN: Final = "dbname=radiant_ledger"
FREE_DOSSIER_DELAY_DAYS: Final = 7
FREE_DOSSIER_SAMPLE: Final = 3
ROLES: Final = ("desk", "edge")
Role = Literal["desk", "edge"]


def _path(value: str | None) -> Path | None:
    return Path(value).expanduser() if value else None


def _origins(value: str | None) -> tuple[str, ...]:
    return tuple(
        item.strip().rstrip("/") for item in (value or "").split(",") if item.strip()
    )


def load_env(
    home: Path = REPO_ROOT, environ: Mapping[str, str] | None = None
) -> dict[str, str]:
    """<home>/.env first, then the process environment for anything it leaves out.

    PLATFORM_ROLE is the one exception: a role set by the process (the systemd
    unit's Environment=PLATFORM_ROLE=edge) wins, so a .env copied from the
    laptop can never turn the public VM into a desk.
    """
    process = dict(os.environ if environ is None else environ)
    values = {**process, **parse_dotenv(home / ".env")}
    if process.get("PLATFORM_ROLE", "").strip():
        values["PLATFORM_ROLE"] = process["PLATFORM_ROLE"]
    return values


@dataclass(frozen=True, slots=True)
class Settings:
    dsn: str
    ledger_path: Path
    dossier_dir: Path
    fleet_run_log: Path
    archive_root: Path
    role: Role = "desk"
    public_api_url: str | None = None
    cors_origins: tuple[str, ...] = field(default_factory=tuple)
    pdx1_api_url: str | None = None
    pdx1_api_key: str | None = None
    pdx1_store_path: Path | None = None
    desk_token: str | None = None
    # Shared secret for the desk -> edge sync. The edge verifies an HMAC of each
    # bundle with it; the desk signs with it. It is never sent over the wire.
    sync_ingest_token: str | None = None
    # Desk only: where run_publish_sync.py pushes signed bundles.
    edge_sync_url: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        values = load_env() if env is None else env
        role = values.get("PLATFORM_ROLE", "desk").strip() or "desk"
        if role not in ROLES:
            raise ValueError(
                f"PLATFORM_ROLE must be one of {', '.join(ROLES)}, not {role!r}"
            )
        return cls(
            dsn=values.get("RADIANT_DSN") or values.get("DATABASE_URL") or DEFAULT_DSN,
            ledger_path=_path(values.get("PLATFORM_LEDGER_PATH"))
            or REPO_ROOT / "data" / "platform_gateway.jsonl",
            dossier_dir=_path(values.get("FIELD_DOSSIER_DIR"))
            or REPO_ROOT / "generated" / "field_dossiers",
            fleet_run_log=REPO_ROOT / "data" / "fleet_runs.jsonl",
            archive_root=REPO_ROOT,
            role="edge" if role == "edge" else "desk",
            public_api_url=(values.get("PUBLIC_API_URL") or "").rstrip("/") or None,
            cors_origins=_origins(values.get("CORS_ORIGINS")),
            pdx1_api_url=(values.get("PDX1_API_URL") or "").rstrip("/") or None,
            pdx1_api_key=values.get("PDX1_API_KEY") or None,
            pdx1_store_path=_path(values.get("PDX1_STORE_PATH")),
            desk_token=values.get("PLATFORM_DESK_TOKEN") or None,
            sync_ingest_token=values.get("SYNC_INGEST_TOKEN") or None,
            edge_sync_url=(values.get("EDGE_SYNC_URL") or "").rstrip("/") or None,
        )
