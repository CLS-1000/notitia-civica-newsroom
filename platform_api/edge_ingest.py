"""POST /api/v1/internal/sync: the edge's only write path for published content.

Mounted only when PLATFORM_ROLE=edge. A bundle is accepted only if:

1. its HMAC-SHA256 signature under SYNC_INGEST_TOKEN is valid and its
   timestamp is within five minutes (the token itself is never sent);
2. every article's editorial_proof_hash recomputes from its body, sources,
   editor and signed_at, exactly as harlan_eternity.signoff computed it;
3. every edition's broadsheet hashes to html_sha256 and its proof hash
   recomputes from that HTML and the edition's verified sources;
4. every sealed payload hashes to the SHA-256 its row declares.

Then, in this order: a line in the gateway ledger, the content-addressed files
(read-only), and one database transaction. The publication triggers run on
every inserted row, so an unsigned article or edition is refused here too.
Rows already on the edge are left as they are (ON CONFLICT DO NOTHING).
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Final

import psycopg
from fastapi import FastAPI, HTTPException, Request, status
from psycopg import sql
from psycopg.types.json import Jsonb
from starlette.concurrency import run_in_threadpool

from field_dossier.editions import EDITIONS_DIR, LEDGER_NAME, append_event
from field_dossier.records import PUBLISHABLE_TIERS
from newsroom.harlan_eternity.signoff import canonical_proof_hash, canonical_timestamp
from platform_api.db import Connection, Database
from platform_api.edge_sync import (
    BUNDLE_VERSION,
    MAX_BUNDLE_BYTES,
    SIGNATURE_HEADER,
    SYNC_PATH,
    TIMESTAMP_HEADER,
    verify_signature,
)
from platform_api.ledger import GatewayLedger
from platform_api.settings import Settings

# Insert order follows the foreign keys.
TABLES: Final = (
    "triage_records",
    "source_registry",
    "articles",
    "story_candidates",
    "field_dossier_editions",
)
EDGE_ARCHIVE: Final = Path("archive") / "edge_sync"


class BundleError(ValueError):
    pass


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _check_articles(bundle: dict[str, Any]) -> None:
    for row in bundle["articles"]:
        if row.get("status") != "published":
            raise BundleError(f"article {row.get('slug')} is not published")
        expected = canonical_proof_hash(
            str(row.get("body_markdown") or ""),
            list(row.get("source_ids") or []),
            str(row.get("editor_name") or ""),
            str(row.get("signed_at") or ""),
        )
        if row.get("editorial_proof_hash") != expected:
            raise BundleError(
                f"article {row.get('slug')}: proof hash does not recompute"
            )
    published = {str(row["article_id"]) for row in bundle["articles"]}
    for row in bundle["story_candidates"]:
        if str(row.get("article_id")) not in published:
            raise BundleError(
                "a story candidate is not linked to an article in the bundle"
            )


def _verified_sources(lines: list[dict[str, Any]]) -> list[str]:
    """The same set Edition.verified_source_ids gives sign-off, or the proof won't match."""
    return sorted(
        {
            str(item["source_id"])
            for line in lines
            if line.get("analysis_tier") in PUBLISHABLE_TIERS
            for item in line.get("evidence", [])
        }
    )


def _check_editions(bundle: dict[str, Any]) -> None:
    for row in bundle["field_dossier_editions"]:
        dossier_id = str(row["dossier_id"])
        html = bundle["broadsheets"].get(dossier_id)
        if html is None or _sha(html.encode("utf-8")) != row.get("html_sha256"):
            raise BundleError(f"{dossier_id}: broadsheet does not match html_sha256")
        lines = bundle["dossier_records"].get(dossier_id) or []
        if not lines or any(line.get("run_id") != row.get("run_id") for line in lines):
            raise BundleError(
                f"{dossier_id}: ledger records missing or from another run"
            )
        signed_at = canonical_timestamp(datetime.fromisoformat(str(row["signed_at"])))
        expected = canonical_proof_hash(
            html, _verified_sources(lines), str(row.get("editor_name") or ""), signed_at
        )
        if row.get("editorial_proof_hash") != expected:
            raise BundleError(f"{dossier_id}: proof hash does not recompute")


def _check_blobs(bundle: dict[str, Any]) -> dict[str, bytes]:
    declared: dict[str, str] = {
        str(row["source_id"]): str(row["raw_sha256"])
        for row in bundle["source_registry"]
    }
    for lines in bundle["dossier_records"].values():
        for line in lines:
            for item in line.get("evidence", []):
                declared.setdefault(str(item["source_id"]), str(item.get("sha256")))
    payloads: dict[str, bytes] = {}
    for source_id, blob in bundle["blobs"].items():
        raw = base64.b64decode(blob["b64"], validate=True)
        if _sha(raw) != blob["sha256"] or declared.get(source_id) != blob["sha256"]:
            raise BundleError(
                f"{source_id}: payload does not match its declared SHA-256"
            )
        payloads[source_id] = raw
    return payloads


def _write_readonly(path: Path, raw: bytes) -> None:
    if path.exists():
        if _sha(path.read_bytes()) != _sha(raw):
            raise BundleError(f"{path.name} already exists with different content")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".partial")
    temp.write_bytes(raw)
    temp.chmod(0o444)
    temp.replace(path)


def _column_types(conn: Connection, table: str) -> dict[str, str]:
    rows = conn.execute(
        """
        SELECT a.attname AS name, format_type(a.atttypid, a.atttypmod) AS type
          FROM pg_attribute a
         WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped
        """,
        (table,),
    ).fetchall()
    return {str(row["name"]): str(row["type"]) for row in rows}


def _insert(
    conn: Connection, table: str, row: dict[str, Any], types: dict[str, str]
) -> bool:
    columns = [name for name in row if name in types]
    values = [
        Jsonb(row[name]) if types[name] == "jsonb" else row[name] for name in columns
    ]
    # Types come from the catalog, never from the bundle.
    placeholders = sql.SQL(", ").join(
        sql.SQL("%s::{}").format(sql.SQL(types[name])) for name in columns
    )
    statement = sql.SQL(
        "INSERT INTO {} ({}) VALUES ({}) ON CONFLICT DO NOTHING"
    ).format(
        sql.Identifier(table),
        sql.SQL(", ").join(sql.Identifier(name) for name in columns),
        placeholders,
    )
    return conn.execute(statement, values).rowcount == 1


def _edge_dossier_ids(dossier_dir: Path) -> set[str]:
    ledger = dossier_dir / LEDGER_NAME
    if not ledger.is_file():
        return set()
    with ledger.open(encoding="utf-8") as handle:
        return {
            str(json.loads(line).get("dossier_id"))
            for line in handle
            if line.strip() and '"record_id"' in line
        }


def ingest(
    bundle: dict[str, Any],
    *,
    database: Database,
    config: Settings,
    ledger: GatewayLedger,
) -> dict[str, Any]:
    if bundle.get("version") != BUNDLE_VERSION:
        raise BundleError("unsupported bundle version")
    for key in (*TABLES, "broadsheets", "dossier_records", "blobs"):
        if key not in bundle:
            raise BundleError(f"bundle has no {key}")
    _check_articles(bundle)
    _check_editions(bundle)
    payloads = _check_blobs(bundle)

    ledger.append(
        "edge_sync_received",
        {
            "articles": [str(row["article_id"]) for row in bundle["articles"]],
            "editions": [
                str(row["dossier_id"]) for row in bundle["field_dossier_editions"]
            ],
            "blobs": sorted(payloads),
        },
    )

    # Content-addressed files first; an unpublished file is harmless.
    edge_paths: dict[str, Path] = {}
    for source_id, raw in payloads.items():
        relative = EDGE_ARCHIVE / f"{source_id}_{_sha(raw)[:12]}.blob"
        _write_readonly(config.archive_root / relative, raw)
        edge_paths[source_id] = relative
    for dossier_id, html in bundle["broadsheets"].items():
        _write_readonly(
            config.dossier_dir / EDITIONS_DIR / f"{dossier_id}.html",
            html.encode("utf-8"),
        )

    # Edition records go to the edge's Field Dossier ledger before the database.
    known = _edge_dossier_ids(config.dossier_dir)
    for dossier_id, lines in bundle["dossier_records"].items():
        if dossier_id in known:
            continue
        for line in lines:
            evidence = [
                {
                    **item,
                    "archive_path": str(
                        config.archive_root / edge_paths[str(item["source_id"])]
                    )
                    if str(item["source_id"]) in edge_paths
                    else "",
                }
                for item in line.get("evidence", [])
            ]
            append_event(config.dossier_dir, {**line, "evidence": evidence})

    inserted = dict.fromkeys(TABLES, 0)
    try:
        with database.write() as conn:
            for table in TABLES:
                types = _column_types(conn, table)
                for row in bundle[table]:
                    if (
                        table == "source_registry"
                        and str(row["source_id"]) in edge_paths
                    ):
                        row = {
                            **row,
                            "archive_path": str(edge_paths[str(row["source_id"])]),
                        }
                    inserted[table] += int(_insert(conn, table, row, types))
    except psycopg.Error as error:
        # The publication triggers raise check_violation for anything unsigned.
        raise BundleError(
            f"refused by the edge database: {error.diag.message_primary or error}"
        ) from error
    return {
        "inserted": inserted,
        "blobs": len(payloads),
        "broadsheets": len(bundle["broadsheets"]),
    }


def mount_ingest_route(
    app: FastAPI, config: Settings, database: Database, ledger: GatewayLedger
) -> None:
    @app.post(SYNC_PATH)
    async def sync(request: Request) -> dict[str, Any]:
        if config.sync_ingest_token is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, "SYNC_INGEST_TOKEN is not set"
            )
        declared = int(request.headers.get("content-length") or 0)
        if declared > MAX_BUNDLE_BYTES:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "bundle too large"
            )
        body = await request.body()
        if len(body) > MAX_BUNDLE_BYTES:
            raise HTTPException(
                status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "bundle too large"
            )
        problem = verify_signature(
            config.sync_ingest_token,
            request.headers.get(TIMESTAMP_HEADER, ""),
            request.headers.get(SIGNATURE_HEADER, ""),
            body,
        )
        if problem is not None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, problem)
        try:
            bundle = json.loads(body)
            if not isinstance(bundle, dict):
                raise BundleError("bundle is not a JSON object")
            return await run_in_threadpool(
                ingest, bundle, database=database, config=config, ledger=ledger
            )
        except (BundleError, ValueError, KeyError, TypeError) as error:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_CONTENT, str(error)
            ) from error
