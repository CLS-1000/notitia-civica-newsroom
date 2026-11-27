"""The gateway app: read routes, Desk-only fleet runs, and Team watchlists."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from field_dossier.beats import BEAT_BY_SLUG
from newsroom.penfield_desk.fleet import ENGINE_BY_KEY, Fleet
from platform_api import queries
from platform_api.auth import Principal, key_from, resolve
from platform_api.billing import tiers
from platform_api.db import Database
from platform_api.ledger import GatewayLedger
from platform_api.runs import (
    BeatRunner,
    field_dossier_work,
    runnable_engines,
    start_engines,
    stream_beat,
    stream_engines,
)
from platform_api.settings import (
    FREE_DOSSIER_DELAY_DAYS,
    FREE_DOSSIER_SAMPLE,
    HOST,
    PORT,
    Settings,
)

WSB_EDITIONS: Final = ("wsb", "cib", "cong-int", "fin", "narr-ops")
SOURCE_ID: Final = re.compile(r"S-[0-9]{1,12}")
DOSSIER_ID: Final = re.compile(r"DOSSIER-\d{4}-\d{2}-\d{2}-[A-Z_]{3,40}")
LOOPBACK: Final = frozenset({"127.0.0.1", "::1"})
FREE_HASH_CHARS: Final = 12
RUN_STREAM_SECONDS: Final = 600.0
WatchKind = Literal["keyword", "jurisdiction", "commodity"]
WatchSource = Literal["proc_track", "pdx1", "lead_hunter"]
ALL_WATCH_SOURCES: Final[tuple[WatchSource, ...]] = (
    "proc_track",
    "pdx1",
    "lead_hunter",
)


def current_principal(request: Request) -> Principal:
    """The caller's tier, looked up from their API key in the database."""
    database: Database = request.app.state.database
    with database.read() as conn:
        return resolve(conn, key_from(request))


Who = Annotated[Principal, Depends(current_principal)]


class WatchIn(BaseModel):
    kind: WatchKind
    value: str = Field(min_length=1, max_length=200)
    sources: list[WatchSource] = Field(
        default_factory=lambda: list(ALL_WATCH_SOURCES), min_length=1
    )


class FleetRunIn(BaseModel):
    target: Literal["engine", "beat", "all_engines"]
    key: str | None = None


def short_hash(value: str | None, principal: Principal) -> str | None:
    """Full SHA-256 for receipt-drawer tiers; a prefix for the free tier."""
    if value is None or principal.can(tiers.RECEIPTS_FULL):
        return value
    return value[:FREE_HASH_CHARS] + "…"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1 << 20):
            digest.update(chunk)
    return digest.hexdigest()


def within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def create_app(
    settings: Settings | None = None,
    *,
    fleet: Fleet | None = None,
    beat_runner: BeatRunner | None = None,
    http: httpx.Client | None = None,
) -> FastAPI:
    config = settings or Settings.from_env()
    database = Database(config.dsn)
    ledger = GatewayLedger(config.ledger_path)
    desk_fleet = fleet or Fleet(config.dsn, config.fleet_run_log)
    beats = beat_runner or BeatRunner(field_dossier_work(desk_fleet.env))
    client = http or httpx.Client(timeout=10.0)

    app = FastAPI(
        title="Notitia Civica platform gateway",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
    )
    app.state.database = database

    def require(entitlement: str, who: Principal) -> None:
        if not who.can(entitlement):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, f"requires a tier with {entitlement}"
            )

    # --- World State Brief -------------------------------------------------------

    @app.get("/api/v1/briefs")
    def briefs(
        who: Who,
        edition: str = Query("wsb"),
        limit: int = Query(20, ge=1, le=100),
    ) -> dict[str, Any]:
        if edition not in WSB_EDITIONS:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown edition")
        with database.read() as conn:
            rows = conn.execute(
                queries.BRIEFS, {"series": edition, "limit": limit}
            ).fetchall()
        full = who.can(tiers.BRIEF_FULL)
        items = []
        for row in rows:
            item: dict[str, Any] = {
                "slug": row["slug"],
                "headline": row["headline"],
                "deck": row["deck"],
                "published_at": row["published_at"],
                "edition": row["series"],
                "editorial_proof_hash": short_hash(row["editorial_proof_hash"], who),
            }
            if full:
                item["body_markdown"] = row["body_markdown"]
                item["source_ids"] = list(row["source_ids"] or [])
            items.append(item)
        return {"edition": edition, "tier": who.tier.slug, "items": items}

    # --- Field Dossier -----------------------------------------------------------

    @app.get("/api/v1/dossiers")
    def dossiers(
        who: Who,
        beat: str | None = Query(None),
        limit: int = Query(20, ge=1, le=100),
    ) -> dict[str, Any]:
        if beat is not None and beat not in BEAT_BY_SLUG:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown beat")
        full = who.can(tiers.DOSSIER_ALL)
        cutoff = datetime.now(UTC)
        if not full:
            cutoff -= timedelta(days=FREE_DOSSIER_DELAY_DAYS)
            limit = min(limit, FREE_DOSSIER_SAMPLE)
        with database.read() as conn:
            rows = conn.execute(
                queries.DOSSIERS,
                {"beat": beat, "published_before": cutoff, "limit": limit},
            ).fetchall()
        items = []
        for row in rows:
            item = {
                "dossier_id": row["dossier_id"],
                "beat": row["beat"],
                "beat_title": BEAT_BY_SLUG[row["beat"]].title,
                "banner": BEAT_BY_SLUG[row["beat"]].banner,
                "edition_date": row["edition_date"],
                "published_at": row["published_at"],
                "summary": row["summary"],
                "record_count": row["record_count"],
                "verified_count": row["verified_count"],
                "editorial_proof_hash": short_hash(row["editorial_proof_hash"], who),
                "html_sha256": short_hash(row["html_sha256"], who),
            }
            if who.can(tiers.FEED_PROMPT):
                item["broadsheet"] = f"/api/v1/dossiers/{row['dossier_id']}/broadsheet"
            items.append(item)
        return {
            "tier": who.tier.slug,
            "delayed_days": 0 if full else FREE_DOSSIER_DELAY_DAYS,
            "items": items,
        }

    @app.get("/api/v1/dossiers/{dossier_id}/broadsheet", response_class=HTMLResponse)
    def broadsheet(dossier_id: str, who: Who) -> HTMLResponse:
        require(tiers.FEED_PROMPT, who)
        if not DOSSIER_ID.fullmatch(dossier_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown dossier")
        with database.read() as conn:
            row = conn.execute(queries.DOSSIER, {"dossier_id": dossier_id}).fetchone()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no published dossier")
        path = config.dossier_dir / "editions" / f"{dossier_id}.html"
        if not path.is_file() or not within(path, config.dossier_dir):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "broadsheet file missing")
        if sha256_file(path) != row["html_sha256"]:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "broadsheet changed since sign-off"
            )
        return HTMLResponse(path.read_text(encoding="utf-8"))

    # --- Civic map ----------------------------------------------------------------

    def entity_counts() -> list[dict[str, Any]]:
        path = config.pdx1_store_path
        if path is None or not path.is_file():
            return []
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            conn.row_factory = sqlite3.Row
            return [dict(row) for row in conn.execute(queries.PDX1_ENTITY_COUNTS)]
        finally:
            conn.close()

    @app.get("/api/v1/civic-map")
    def civic_map(who: Who) -> dict[str, Any]:
        rows = entity_counts()
        totals: dict[str, int] = {"ORESTAR": 0, "OLIS": 0, "WA_PDC": 0}
        for row in rows:
            totals[row["source"]] += int(row["records"])
        result: dict[str, Any] = {
            "tier": who.tier.slug,
            "store_configured": config.pdx1_store_path is not None,
            "records_by_source": totals,
        }
        if not who.can(tiers.CIVIC_GRAPH):
            return result
        result["entities"] = rows
        result["graph"] = None
        if config.pdx1_api_url is None:
            result["graph_error"] = "PDX1_API_URL is not set"
            return result
        headers = {"X-API-Key": config.pdx1_api_key} if config.pdx1_api_key else {}
        try:
            response = client.get(f"{config.pdx1_api_url}/graph", headers=headers)
            response.raise_for_status()
            graph = response.json()
            result["graph"] = {
                "nodes": graph.get("nodes", []),
                "ties": graph.get("ties", []),
            }
        except (httpx.HTTPError, ValueError) as error:
            result["graph_error"] = f"pdx-1i graph unavailable: {type(error).__name__}"
        return result

    # --- Receipts -------------------------------------------------------------------

    def dossier_receipt(source_id: str) -> dict[str, Any] | None:
        """A Field Dossier source, only if it belongs to a published edition."""
        ledger_path = config.dossier_dir / "field_dossiers.jsonl"
        if not ledger_path.is_file():
            return None
        with database.read() as conn:
            published = {
                row["run_id"]: row["dossier_id"]
                for row in conn.execute(queries.PUBLISHED_RUN_IDS).fetchall()
            }
        if not published:
            return None
        with ledger_path.open(encoding="utf-8") as handle:
            for line in handle:
                if source_id not in line:
                    continue
                row = json.loads(line)
                if row.get("run_id") not in published:
                    continue
                for item in row.get("evidence", []):
                    if item.get("source_id") == source_id:
                        return {
                            "source_id": source_id,
                            "product": "field_dossier",
                            "dossier_id": published[row["run_id"]],
                            "origin_url": item.get("origin_url"),
                            "tier": item.get("tier"),
                            "kind": item.get("kind"),
                            "sha256": item.get("sha256"),
                            "captured_at": item.get("captured_at"),
                            "archive_path": item.get("archive_path"),
                            "analysis_tier": row.get("analysis_tier"),
                            "fixture": item.get("fixture", False),
                        }
        return None

    def custody_check(archive_path: str | None, expected: str | None) -> str:
        if not archive_path or not expected:
            return "no_archive_record"
        path = Path(archive_path)
        if not path.is_absolute():
            path = config.archive_root / path
        allowed = (config.archive_root, config.dossier_dir)
        if not any(within(path, root) for root in allowed) or not path.is_file():
            return "archive_unavailable"
        return "match" if sha256_file(path) == expected else "mismatch"

    @app.get("/api/v1/receipts/{source_id}")
    def receipt(source_id: str, who: Who) -> dict[str, Any]:
        if not SOURCE_ID.fullmatch(source_id):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown source")
        with database.read() as conn:
            source = conn.execute(queries.SOURCE, {"source_id": source_id}).fetchone()
            cited = conn.execute(queries.CITED_BY, {"source_id": source_id}).fetchall()
            gatepost = conn.execute(
                queries.GATEPOST_IMPORT, {"source_id": source_id}
            ).fetchone()
        if source is not None and cited:
            receipt_row = gatepost["decomposition_receipt"] if gatepost else None
            return {
                "source_id": source_id,
                "product": "world_state_brief",
                "tier": source["tier"],
                "domain": source["domain"],
                "url": source["url"],
                "retrieved_at": source["retrieved_at"],
                "sha256": short_hash(source["raw_sha256"], who),
                "custody": custody_check(source["archive_path"], source["raw_sha256"]),
                "tier_review_flagged": source["tier_review_flagged"],
                "gatepost": (
                    {
                        "status": "signed_chain_verified_at_import",
                        "chain_id": receipt_row.get("chain_id"),
                        "record_hash": receipt_row.get("record_hash"),
                    }
                    if isinstance(receipt_row, dict)
                    else {"status": "not_a_gatepost_record"}
                ),
                "verification": "published",
                "cited_by": [
                    {
                        "slug": row["slug"],
                        "headline": row["headline"],
                        "published_at": row["published_at"],
                    }
                    for row in cited
                ],
            }
        found = dossier_receipt(source_id)
        if found is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, "no published item cites this source"
            )
        found["custody"] = custody_check(found.pop("archive_path"), found["sha256"])
        found["sha256"] = short_hash(found["sha256"], who)
        found["gatepost"] = {"status": "not_a_gatepost_record"}
        found["verification"] = "published"
        return found

    # --- Fleet runs (Desk only) --------------------------------------------------------

    def desk_only(request: Request) -> None:
        host = request.client.host if request.client else ""
        if host not in LOOPBACK:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "fleet runs are loopback only"
            )
        if config.desk_token is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "PLATFORM_DESK_TOKEN is not set"
            )
        given = request.headers.get("x-desk-token", "")
        if not hmac.compare_digest(given.encode(), config.desk_token.encode()):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "desk token required")

    def ndjson(events: Iterator[dict[str, Any]]) -> Iterator[bytes]:
        for event in events:
            yield (json.dumps(event, default=str) + "\n").encode()

    @app.post("/api/v1/fleet/run", dependencies=[Depends(desk_only)])
    def fleet_run(body: FleetRunIn) -> StreamingResponse:
        if body.target == "beat":
            if body.key not in BEAT_BY_SLUG:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown beat")
            run = beats.start(body.key)
            if run is None:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "a beat is already running"
                )
            ledger.append("fleet_run", {"target": "beat", "key": body.key})
            events = stream_beat(run, RUN_STREAM_SECONDS)
        else:
            if body.target == "engine":
                if body.key not in ENGINE_BY_KEY:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "unknown engine")
                keys = [body.key]
            else:
                keys = runnable_engines(desk_fleet)
            ledger.append("fleet_run", {"target": body.target, "keys": keys})
            events = stream_engines(
                desk_fleet, start_engines(desk_fleet, keys), RUN_STREAM_SECONDS
            )
        return StreamingResponse(ndjson(events), media_type="application/x-ndjson")

    # --- Watches (Team) ------------------------------------------------------------------

    def team_account(who: Principal) -> str:
        require(tiers.WATCHES, who)
        if who.account_id is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "an API key is required")
        return who.account_id

    @app.get("/api/v1/watches")
    def list_watches(who: Who) -> dict[str, Any]:
        account = team_account(who)
        with database.read() as conn:
            rows = conn.execute(queries.WATCHES, {"account_id": account}).fetchall()
        return {"items": rows}

    @app.post("/api/v1/watches", status_code=status.HTTP_201_CREATED)
    def add_watch(body: WatchIn, who: Who) -> dict[str, Any]:
        account = team_account(who)
        value = " ".join(body.value.split())
        if not value:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "value is blank")
        params = {
            "watch_id": str(uuid.uuid4()),
            "account_id": account,
            "kind": body.kind,
            "value": value,
            "sources": sorted(set(body.sources)),
        }
        ledger.append("watch_added", params)
        with database.write() as conn:
            row = conn.execute(queries.INSERT_WATCH, params).fetchone()
        return dict(row) if row else params

    @app.delete("/api/v1/watches/{watch_id}", status_code=status.HTTP_204_NO_CONTENT)
    def remove_watch(watch_id: uuid.UUID, who: Who) -> None:
        account = team_account(who)
        params = {"watch_id": str(watch_id), "account_id": account}
        ledger.append("watch_removed", params)
        with database.write() as conn:
            row = conn.execute(queries.REMOVE_WATCH, params).fetchone()
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "no such watch")

    @app.get("/api/v1/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "bind": f"{HOST}:{PORT}"}

    return app


def main() -> None:
    import uvicorn

    uvicorn.run(create_app(), host=HOST, port=PORT)


if __name__ == "__main__":
    main()
