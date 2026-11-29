"""Desk -> edge sync: signed bundles of published rows, their files and payloads.

The desk (laptop) builds a bundle of newly published articles and Field
Dossier editions, with every row they depend on, the frozen broadsheet HTML,
the edition's ledger records, and the sealed source payloads. It signs the
bundle with HMAC-SHA256 under SYNC_INGEST_TOKEN and POSTs it to the edge's
/api/v1/internal/sync. The secret itself never travels.

The edge (platform_api.edge_ingest) recomputes every proof hash, then inserts
the rows inside one transaction, so trg_enforce_publication_gates and
trg_enforce_dossier_publication_gates check every row again on arrival.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx
import psycopg
from psycopg.rows import dict_row

from platform_api import queries
from platform_api.ledger import GatewayLedger

BUNDLE_VERSION: Final = 1
TIMESTAMP_HEADER: Final = "x-sync-timestamp"
SIGNATURE_HEADER: Final = "x-sync-signature"
MAX_SKEW_SECONDS: Final = 300
MAX_BUNDLE_BYTES: Final = 50 * 1024 * 1024
MAX_BLOB_BYTES: Final = 8 * 1024 * 1024
SYNC_PATH: Final = "/api/v1/internal/sync"


# --- Signing (both sides) -------------------------------------------------------


def signature(token: str, timestamp: str, body: bytes) -> str:
    message = timestamp.encode("ascii") + b"." + body
    return hmac.new(token.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify_signature(
    token: str, timestamp: str, given: str, body: bytes, *, now: float | None = None
) -> str | None:
    """None if the bundle is authentic and fresh, else why it is refused."""
    try:
        sent = int(timestamp)
    except ValueError:
        return "bad timestamp"
    current = time.time() if now is None else now
    if abs(current - sent) > MAX_SKEW_SECONDS:
        return "timestamp outside the allowed window"
    if not hmac.compare_digest(signature(token, timestamp, body), given):
        return "bad signature"
    return None


def encode(bundle: Mapping[str, Any]) -> bytes:
    return json.dumps(
        bundle, sort_keys=True, separators=(",", ":"), default=str
    ).encode()


# --- Building (desk) ------------------------------------------------------------


def _blob(path: Path, expected: str) -> dict[str, str] | None:
    """A sealed payload, only if it is small enough and still hashes as sealed."""
    try:
        if path.stat().st_size > MAX_BLOB_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if hashlib.sha256(raw).hexdigest() != expected:
        return None
    return {"sha256": expected, "b64": base64.b64encode(raw).decode("ascii")}


def _edition_lines(dossier_dir: Path, run_id: str) -> list[dict[str, Any]]:
    ledger = dossier_dir / "field_dossiers.jsonl"
    if not ledger.is_file():
        return []
    lines = []
    with ledger.open(encoding="utf-8") as handle:
        for line in handle:
            if run_id in line:
                row = json.loads(line)
                if row.get("run_id") == run_id and "record_id" in row:
                    lines.append(row)
    return lines


def build_bundle(
    conn: psycopg.Connection[Any],
    *,
    archive_root: Path,
    dossier_dir: Path,
    synced_articles: set[str],
    synced_editions: set[str],
) -> dict[str, Any]:
    """Everything published since the last sync, and what it rests on."""
    with conn.cursor(row_factory=dict_row) as cursor:
        articles = [
            row
            for row in cursor.execute(
                f"SELECT a.* FROM articles a WHERE {queries.ARTICLE_IS_PUBLISHED}"
            ).fetchall()
            if str(row["article_id"]) not in synced_articles
        ]
        article_ids = [row["article_id"] for row in articles]
        source_ids = sorted(
            {sid for row in articles for sid in row["source_ids"] or []}
        )
        triage_ids = [
            row["triage_record_id"] for row in articles if row["triage_record_id"]
        ]
        triage = cursor.execute(
            "SELECT * FROM triage_records WHERE record_id = ANY(%s)", (triage_ids,)
        ).fetchall()
        triage_sources = sorted(
            {sid for row in triage for sid in row["source_ids"] or []}
        )
        sources = cursor.execute(
            "SELECT * FROM source_registry WHERE source_id = ANY(%s)",
            (sorted(set(source_ids) | set(triage_sources)),),
        ).fetchall()
        candidates = cursor.execute(
            "SELECT * FROM story_candidates WHERE article_id = ANY(%s)", (article_ids,)
        ).fetchall()
        editions = [
            row
            for row in cursor.execute(
                f"SELECT e.* FROM field_dossier_editions e WHERE {queries.EDITION_IS_PUBLISHED}"
            ).fetchall()
            if row["dossier_id"] not in synced_editions
        ]

    blobs: dict[str, dict[str, str]] = {}
    skipped: list[str] = []
    for source in sources:
        path = Path(source["archive_path"])
        found = _blob(
            path if path.is_absolute() else archive_root / path, source["raw_sha256"]
        )
        if found is None:
            skipped.append(str(source["source_id"]))
        else:
            blobs[str(source["source_id"])] = found

    broadsheets: dict[str, str] = {}
    records: dict[str, list[dict[str, Any]]] = {}
    for edition in editions:
        dossier_id = edition["dossier_id"]
        frozen = dossier_dir / "editions" / f"{dossier_id}.html"
        html = frozen.read_text(encoding="utf-8") if frozen.is_file() else ""
        if hashlib.sha256(html.encode("utf-8")).hexdigest() != edition["html_sha256"]:
            raise RuntimeError(
                f"frozen broadsheet for {dossier_id} is missing or changed"
            )
        broadsheets[dossier_id] = html
        records[dossier_id] = _edition_lines(dossier_dir, edition["run_id"])
        for line in records[dossier_id]:
            for item in line.get("evidence", []):
                sid = str(item["source_id"])
                if sid in blobs:
                    continue
                found = _blob(
                    Path(str(item.get("archive_path"))), str(item.get("sha256"))
                )
                if found is None:
                    skipped.append(sid)
                else:
                    blobs[sid] = found

    return {
        "version": BUNDLE_VERSION,
        "created_at": datetime.now(UTC).isoformat(),
        "triage_records": triage,
        "source_registry": sources,
        "articles": articles,
        "story_candidates": candidates,
        "field_dossier_editions": editions,
        "broadsheets": broadsheets,
        "dossier_records": records,
        "blobs": blobs,
        "blobs_not_sent": sorted(set(skipped)),
    }


def bundle_is_empty(bundle: Mapping[str, Any]) -> bool:
    return not bundle["articles"] and not bundle["field_dossier_editions"]


# --- Pushing (desk) ---------------------------------------------------------------


def _load_state(path: Path) -> dict[str, list[str]]:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"articles": [], "editions": []}
    return {
        "articles": list(state.get("articles", [])),
        "editions": list(state.get("editions", [])),
    }


def _save_state(path: Path, state: Mapping[str, list[str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(state, sort_keys=True, indent=1), encoding="utf-8")
    with temp.open("rb") as handle:
        os.fsync(handle.fileno())
    temp.replace(path)


def push(
    *,
    dsn: str,
    url: str,
    token: str,
    archive_root: Path,
    dossier_dir: Path,
    state_path: Path,
    ledger: GatewayLedger,
    http: httpx.Client | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Send what the edge has not seen yet; record it as synced only on success."""
    state = _load_state(state_path)
    with psycopg.connect(dsn) as conn:
        bundle = build_bundle(
            conn,
            archive_root=archive_root,
            dossier_dir=dossier_dir,
            synced_articles=set(state["articles"]),
            synced_editions=set(state["editions"]),
        )
    summary = {
        "articles": [str(row["article_id"]) for row in bundle["articles"]],
        "editions": [row["dossier_id"] for row in bundle["field_dossier_editions"]],
        "blobs": len(bundle["blobs"]),
        "blobs_not_sent": bundle["blobs_not_sent"],
    }
    if bundle_is_empty(bundle) or dry_run:
        return {**summary, "sent": False}
    body = encode(bundle)
    if len(body) > MAX_BUNDLE_BYTES:
        raise RuntimeError(f"bundle is {len(body)} bytes, over {MAX_BUNDLE_BYTES}")
    stamp = str(int(time.time()))
    headers = {
        "content-type": "application/json",
        TIMESTAMP_HEADER: stamp,
        SIGNATURE_HEADER: signature(token, stamp, body),
    }
    client = http or httpx.Client(timeout=120.0)
    try:
        response = client.post(f"{url}{SYNC_PATH}", content=body, headers=headers)
    finally:
        if http is None:
            client.close()
    if response.status_code != 200:
        raise RuntimeError(
            f"edge refused the bundle: HTTP {response.status_code} {response.text[:300]}"
        )
    ledger.append(
        "edge_sync_pushed",
        {**summary, "bundle_sha256": hashlib.sha256(body).hexdigest()},
    )
    _save_state(
        state_path,
        {
            "articles": sorted(set(state["articles"]) | set(summary["articles"])),
            "editions": sorted(set(state["editions"]) | set(summary["editions"])),
        },
    )
    return {**summary, "sent": True, "edge": response.json()}
