"""Deterministic offline fallback: record live responses, replay them later.

A capture run wraps the live transport and writes every response it sees to
field_dossier/fixtures/<producer>.json.gz. When a producer cannot reach its
sources, the runner replays that file through the same adapter code, so the
parser, the scoring and the SHA-256 seal are exactly those of a live run. Every
record built from a replay is marked as a fixture, and the broadsheet says so.
"""

from __future__ import annotations

import base64
import gzip
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

FIXTURE_DIR: Final = Path(__file__).resolve().parent / "fixtures"
_WIRE_HEADERS: Final = frozenset(
    {"content-encoding", "content-length", "transfer-encoding"}
)


def request_key(url: httpx.URL | str) -> str:
    """The URL with its query sorted, so parameter order cannot miss a match."""
    parts = urlsplit(str(url))
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def fixture_path(producer: str, directory: Path = FIXTURE_DIR) -> Path:
    return directory / f"{producer}.json.gz"


class RecordingTransport(httpx.BaseTransport):
    """Pass requests to the live transport and keep a copy of each response."""

    def __init__(self, inner: httpx.BaseTransport | None = None) -> None:
        self._inner = inner or httpx.HTTPTransport()
        self.responses: dict[str, dict[str, Any]] = {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._inner.handle_request(request)
        body = response.read()
        if response.status_code < 400:
            self.responses[request_key(request.url)] = {
                "status": response.status_code,
                "content_type": response.headers.get("content-type", ""),
                "body": base64.b64encode(body).decode("ascii"),
            }
        # The body is already decoded, so the wire encoding headers no longer apply.
        headers = [
            (name, value)
            for name, value in response.headers.multi_items()
            if name.lower() not in _WIRE_HEADERS
        ]
        return httpx.Response(response.status_code, headers=headers, content=body)

    def save(self, path: Path) -> int:
        path.parent.mkdir(parents=True, exist_ok=True)
        document = {
            "captured_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "responses": dict(sorted(self.responses.items())),
        }
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            json.dump(document, handle, sort_keys=True)
        return len(self.responses)


@dataclass(frozen=True, slots=True)
class Fixture:
    captured_at: str
    responses: dict[str, dict[str, Any]]

    @classmethod
    def load(cls, path: Path) -> Fixture:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            document = json.load(handle)
        return cls(str(document["captured_at"]), dict(document["responses"]))


class ReplayTransport(httpx.BaseTransport):
    """Serve captured responses. A request that was never captured gets a 404."""

    def __init__(self, fixture: Fixture) -> None:
        self._fixture = fixture

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        found = self._fixture.responses.get(request_key(request.url))
        if found is None:
            return httpx.Response(404, text="not in fixture", request=request)
        return httpx.Response(
            int(found["status"]),
            headers={"content-type": str(found["content_type"])},
            content=base64.b64decode(found["body"]),
            request=request,
        )
