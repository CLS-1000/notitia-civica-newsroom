"""POST /api/v1/fleet/run: desk role only, mounted by create_app on the laptop.

Never imported when PLATFORM_ROLE=edge, so the public VM loads no engine,
collector or Fleet code and has no route that starts a run.

A request is accepted only when all of these hold:
- it came from the loopback interface;
- it carries no proxy header (Forwarded, X-Forwarded-*, X-Real-IP, Via).
  Behind Caddy every request reaches uvicorn from 127.0.0.1, so loopback
  alone would let the internet in;
- it carries the X-Desk-Token matching PLATFORM_DESK_TOKEN.
"""

from __future__ import annotations

import hmac
import json
from collections.abc import Iterator
from typing import Any, Final, Literal

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from field_dossier.catalog import INFO_BY_SLUG
from newsroom.penfield_desk.fleet import ENGINE_BY_KEY, Fleet
from platform_api.ledger import GatewayLedger
from platform_api.runs import (
    BeatRunner,
    field_dossier_work,
    runnable_engines,
    start_engines,
    stream_beat,
    stream_engines,
)
from platform_api.settings import Settings

LOOPBACK: Final = frozenset({"127.0.0.1", "::1"})
PROXY_HEADERS: Final = (
    "forwarded",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "via",
)
RUN_STREAM_SECONDS: Final = 600.0


class FleetRunIn(BaseModel):
    target: Literal["engine", "beat", "all_engines"]
    key: str | None = None


def mount_fleet_routes(
    app: FastAPI,
    config: Settings,
    ledger: GatewayLedger,
    *,
    fleet: Fleet | None = None,
    beat_runner: BeatRunner | None = None,
) -> None:
    desk_fleet = fleet or Fleet(config.dsn, config.fleet_run_log)
    beats = beat_runner or BeatRunner(field_dossier_work(desk_fleet.env))

    def desk_only(request: Request) -> None:
        host = request.client.host if request.client else ""
        if host not in LOOPBACK:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "fleet runs are loopback only"
            )
        if any(name in request.headers for name in PROXY_HEADERS):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "fleet runs are refused through a proxy"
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
            if body.key not in INFO_BY_SLUG:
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
