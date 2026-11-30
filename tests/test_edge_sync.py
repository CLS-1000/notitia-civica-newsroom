"""Desk -> edge sync, with two real migrated databases: the laptop's and the VM's.

The edge must refuse anything whose proof does not recompute, anything not
signed with SYNC_INGEST_TOKEN, and anything its own publication triggers
refuse, and must leave its database unchanged when it does.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Conn
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from psycopg import sql
from psycopg.conninfo import make_conninfo
from test_dossier_desk import ALL_CHECKS, make_edition
from test_phase2_workstation import SLUG
from test_platform_api import account_key, bearer, make_client, published_brief

from newsroom.harlan_eternity.signoff import (
    canonical_proof_hash,
    sign_and_publish_dossier,
)
from platform_api import edge_sync
from platform_api.edge_sync import (
    SIGNATURE_HEADER,
    SYNC_PATH,
    TIMESTAMP_HEADER,
    build_bundle,
    encode,
    signature,
    verify_signature,
)
from platform_api.ledger import GatewayLedger

TOKEN = "sync-test-token"


@pytest.fixture
def edge_dsn(server_dsn: str, template_database: str) -> Iterator[str]:
    """A second migrated database: the Hetzner VM's radiant_ledger."""
    name = f"notitia_edge_{secrets.token_hex(6)}"
    with psycopg.connect(server_dsn, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(template_database)
            )
        )
    try:
        yield make_conninfo(server_dsn, dbname=name)
    finally:
        with psycopg.connect(server_dsn, autocommit=True) as admin:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )


def edge_client(edge_dsn: str, root: Path, token: str | None = TOKEN) -> TestClient:
    return make_client(
        edge_dsn,
        root,
        role="edge",
        sync_ingest_token=token,
        dossier_dir=root / "dossiers",
        archive_root=root,
    )


def desk_state(db: Conn, desk: Path) -> Path:
    """A signed WSB article and a signed geology edition on the desk."""
    published_brief(db)
    text = db.execute(
        "SELECT verbatim_text FROM source_registry WHERE source_id = 'S-1'"
    ).fetchone()
    assert text is not None
    (desk / "archive").mkdir(parents=True, exist_ok=True)
    (desk / "archive" / "x.blob").write_text(text[0], encoding="utf-8")
    dossier_dir = make_edition(desk)
    sign_and_publish_dossier(
        "geology_mining", "Desk Editor", ALL_CHECKS, dossier_dir=dossier_dir, conn=db
    )
    return dossier_dir


def post(client: TestClient, bundle: dict[str, Any], token: str = TOKEN) -> Any:
    body = encode(bundle)
    stamp = str(int(time.time()))
    return client.post(
        SYNC_PATH,
        content=body,
        headers={
            "content-type": "application/json",
            TIMESTAMP_HEADER: stamp,
            SIGNATURE_HEADER: signature(token, stamp, body),
        },
    )


def bundle_from(db: Conn, desk: Path, dossier_dir: Path) -> dict[str, Any]:
    with psycopg.connect(db.info.dsn, password=db.info.password) as conn:
        built = build_bundle(
            conn,
            archive_root=desk,
            dossier_dir=dossier_dir,
            synced_articles=set(),
            synced_editions=set(),
        )
    # Through JSON, as the wire carries it.
    return json.loads(encode(built))


def edge_counts(edge_dsn: str) -> tuple[int, int]:
    with psycopg.connect(edge_dsn) as conn:
        articles = conn.execute("SELECT count(*) FROM articles").fetchone()
        editions = conn.execute(
            "SELECT count(*) FROM field_dossier_editions"
        ).fetchone()
    assert articles is not None and editions is not None
    return int(articles[0]), int(editions[0])


# --- Signing ------------------------------------------------------------------------------


def test_signature_must_match_and_be_fresh() -> None:
    body = b'{"x":1}'
    now = 1_800_000_000
    good = signature(TOKEN, str(now), body)
    assert verify_signature(TOKEN, str(now), good, body, now=now) is None
    assert (
        verify_signature(TOKEN, str(now), good, body + b" ", now=now) == "bad signature"
    )
    assert verify_signature("other", str(now), good, body, now=now) == "bad signature"
    assert "window" in str(verify_signature(TOKEN, str(now), good, body, now=now + 301))
    assert verify_signature(TOKEN, "soon", good, body, now=now) == "bad timestamp"


def test_only_the_edge_mounts_ingest_and_only_the_desk_mounts_fleet(
    ledger_dsn: str, edge_dsn: str, tmp_path: Path
) -> None:
    def writes(client: TestClient) -> set[str]:
        return {
            route.path
            for route in client.app.routes
            if isinstance(route, APIRoute) and route.methods - {"GET", "HEAD"}
        }

    assert writes(make_client(ledger_dsn, tmp_path / "desk")) == {
        "/api/v1/fleet/run",
        "/api/v1/watches",
        "/api/v1/watches/{watch_id}",
    }
    assert writes(edge_client(edge_dsn, tmp_path / "edge")) == {
        SYNC_PATH,
        "/api/v1/watches",
        "/api/v1/watches/{watch_id}",
    }


def test_unsigned_or_unconfigured_ingest_is_refused(
    edge_dsn: str, tmp_path: Path
) -> None:
    edge = edge_client(edge_dsn, tmp_path / "edge")
    assert post(edge, {"version": 1}, token="wrong").status_code == 401
    assert edge.post(SYNC_PATH, content=b"{}").status_code == 401
    closed = edge_client(edge_dsn, tmp_path / "closed", token=None)
    assert post(closed, {"version": 1}).status_code == 503


# --- End to end --------------------------------------------------------------------------------


def test_push_populates_the_edge_through_its_triggers(
    db: Conn, ledger_dsn: str, edge_dsn: str, tmp_path: Path
) -> None:
    desk, edge_root = tmp_path / "desk", tmp_path / "edge"
    dossier_dir = desk_state(db, desk)
    edge = edge_client(edge_dsn, edge_root)
    state = desk / "edge_sync_state.json"

    def push() -> dict[str, Any]:
        return edge_sync.push(
            dsn=ledger_dsn,
            url="http://testserver",
            token=TOKEN,
            archive_root=desk,
            dossier_dir=dossier_dir,
            state_path=state,
            ledger=GatewayLedger(desk / "gateway.jsonl"),
            http=edge,
        )

    first = push()
    assert first["sent"] is True
    assert first["edge"]["inserted"]["articles"] == 1
    assert first["edge"]["inserted"]["field_dossier_editions"] == 1
    assert "S-2" in first["blobs_not_sent"]  # its archive file does not hash as sealed
    assert edge_counts(edge_dsn) == (1, 1)

    [brief] = edge.get("/api/v1/briefs?edition=wsb").json()["items"]
    assert brief["slug"] == SLUG
    key = account_key(edge_dsn, edge_root, "pro")
    [edition] = edge.get("/api/v1/dossiers", headers=bearer(key)).json()["items"]
    assert edge.get(edition["broadsheet"], headers=bearer(key)).status_code == 200
    assert edge.get("/api/v1/receipts/S-1").json()["custody"] == "match"
    dossier_receipt = edge.get(
        "/api/v1/receipts/S-900000001", headers=bearer(key)
    ).json()
    assert dossier_receipt["custody"] == "match"

    again = push()
    assert (
        again["sent"] is False and again["articles"] == [] and again["editions"] == []
    )
    assert json.loads(state.read_text())["editions"] == [edition["dossier_id"]]


def test_resending_a_bundle_changes_nothing(
    db: Conn, edge_dsn: str, tmp_path: Path
) -> None:
    desk = tmp_path / "desk"
    bundle = bundle_from(db, desk, desk_state(db, desk))
    edge = edge_client(edge_dsn, tmp_path / "edge")
    assert post(edge, bundle).status_code == 200
    second = post(edge, bundle).json()
    assert set(second["inserted"].values()) == {0}
    assert edge_counts(edge_dsn) == (1, 1)


# --- Tampering ---------------------------------------------------------------------------------


def test_edited_article_body_is_refused(
    db: Conn, edge_dsn: str, tmp_path: Path
) -> None:
    desk = tmp_path / "desk"
    bundle = bundle_from(db, desk, desk_state(db, desk))
    bundle["articles"][0]["body_markdown"] += " One more sentence."
    response = post(edge_client(edge_dsn, tmp_path / "edge"), bundle)
    assert response.status_code == 422 and "proof hash" in response.json()["detail"]
    assert edge_counts(edge_dsn) == (0, 0)


def test_edited_broadsheet_is_refused(db: Conn, edge_dsn: str, tmp_path: Path) -> None:
    desk = tmp_path / "desk"
    bundle = bundle_from(db, desk, desk_state(db, desk))
    [dossier_id] = bundle["broadsheets"]
    bundle["broadsheets"][dossier_id] += "<!-- edited -->"
    response = post(edge_client(edge_dsn, tmp_path / "edge"), bundle)
    assert response.status_code == 422 and "html_sha256" in response.json()["detail"]
    assert edge_counts(edge_dsn) == (0, 0)
    assert not (tmp_path / "edge" / "dossiers" / "editions").exists()


def test_swapped_payload_is_refused(db: Conn, edge_dsn: str, tmp_path: Path) -> None:
    desk = tmp_path / "desk"
    bundle = bundle_from(db, desk, desk_state(db, desk))
    raw = b"not what was sealed"
    bundle["blobs"]["S-1"] = {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "b64": base64.b64encode(raw).decode(),
    }
    response = post(edge_client(edge_dsn, tmp_path / "edge"), bundle)
    assert response.status_code == 422 and "S-1" in response.json()["detail"]
    assert edge_counts(edge_dsn) == (0, 0)


def test_edge_trigger_refuses_an_unsigned_article_even_with_a_consistent_hash(
    db: Conn, edge_dsn: str, tmp_path: Path
) -> None:
    """A forger who can sign bundles still cannot publish without human approval."""
    desk = tmp_path / "desk"
    bundle = bundle_from(db, desk, desk_state(db, desk))
    article = bundle["articles"][0]
    article["human_approved"] = False
    article["editorial_proof_hash"] = canonical_proof_hash(
        article["body_markdown"],
        article["source_ids"],
        article["editor_name"],
        article["signed_at"],
    )
    response = post(edge_client(edge_dsn, tmp_path / "edge"), bundle)
    assert response.status_code == 422
    assert "human_approved must be TRUE" in response.json()["detail"]
    assert edge_counts(edge_dsn) == (0, 0)  # the whole transaction rolled back


def test_edge_trigger_refuses_an_unverified_edition(
    db: Conn, edge_dsn: str, tmp_path: Path
) -> None:
    desk = tmp_path / "desk"
    bundle = bundle_from(db, desk, desk_state(db, desk))
    bundle["field_dossier_editions"][0]["analysis_tier"] = "rule_based"
    response = post(edge_client(edge_dsn, tmp_path / "edge"), bundle)
    assert response.status_code == 422
    assert "analysis_tier must be llm_verified" in response.json()["detail"]
    assert edge_counts(edge_dsn) == (0, 0)


def test_edge_recomputes_the_proof_over_the_same_sources_sign_off_used(
    tmp_path: Path,
) -> None:
    """A code_verified record's own source is in the proof on both sides."""
    from field_dossier.editions import Edition
    from platform_api.edge_ingest import _verified_sources

    def line(tier: str, source: str) -> dict[str, Any]:
        return {"analysis_tier": tier, "evidence": [{"source_id": source}]}

    lines = [
        line("llm_verified", "S-1"),
        line("code_verified", "S-2"),
        line("llm_rejected", "S-3"),
        line("rule_based", "S-4"),
    ]
    edition = Edition(
        beat="uap_ancient",
        dossier_id="DOSSIER-2026-11-30-UAP_ANCIENT",
        run_id="abcdef123456",
        edition_date="2026-11-30",
        records=tuple(lines),
        html_path=tmp_path / "edition.html",
        html="",
    )
    assert _verified_sources(lines) == edition.verified_source_ids == ["S-1", "S-2"]
