"""Platform gateway, against a real migrated PostgreSQL clone per test.

The gate tests are the point of this file: nothing the gateway exposes can
publish, sign, or set human_approved, and an article or dossier edition that
has not been through sign-off never appears on a public route.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest
from conftest import Conn
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from psycopg import errors
from test_phase2_workstation import SLUG, seed, sign

from newsroom.penfield_desk.fleet import Fleet, RunOutcome
from platform_api import queries
from platform_api.app import create_app
from platform_api.auth import issue_key
from platform_api.billing.tiers import TIERS
from platform_api.db import Database
from platform_api.ledger import GatewayLedger
from platform_api.runs import BeatRunner
from platform_api.settings import Settings

LOOPBACK = ("127.0.0.1", 50000)
DESK_TOKEN = "desk-test-token"


def settings_for(dsn: str, tmp_path: Path, **extra: Any) -> Settings:
    fields: dict[str, Any] = {
        "dsn": dsn,
        "ledger_path": tmp_path / "platform_gateway.jsonl",
        "dossier_dir": tmp_path / "dossiers",
        "fleet_run_log": tmp_path / "fleet_runs.jsonl",
        "archive_root": tmp_path,
        "desk_token": DESK_TOKEN,
    }
    fields.update(extra)
    return Settings(**fields)


def immediate(job: Callable[[], None]) -> None:
    job()


def make_client(
    dsn: str,
    tmp_path: Path,
    *,
    client: tuple[str, int] = LOOPBACK,
    fleet: Fleet | None = None,
    beat_runner: BeatRunner | None = None,
    http: httpx.Client | None = None,
    **extra: Any,
) -> TestClient:
    config = settings_for(dsn, tmp_path, **extra)
    app = create_app(
        config,
        fleet=fleet or Fleet(dsn, config.fleet_run_log, env={}, spawn=immediate),
        beat_runner=beat_runner or BeatRunner(lambda _b, _e: None, spawn=immediate),
        http=http,
    )
    return TestClient(app, client=client)


def account_key(dsn: str, tmp_path: Path, tier: str) -> str:
    with Database(dsn).write() as conn:
        row = conn.execute(
            "INSERT INTO platform_accounts (tier) VALUES (%s) RETURNING account_id::text AS id",
            (tier,),
        ).fetchone()
        assert row is not None
        return issue_key(conn, GatewayLedger(tmp_path / "keys.jsonl"), row["id"], tier)


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def link_wsb(db: Conn, slug: str) -> None:
    db.execute(
        """
        INSERT INTO story_candidates
            (candidate_key, builder, trigger_kind, series, stage, title, why_news,
             source_ids, record_ids, numbers, records, decision, decided_at, article_id)
        SELECT %s, 'world_state_brief', 'pattern', 'wsb', 'drafted', 'Week in review',
               'Weekly brief', ARRAY['S-1'], ARRAY['r1', 'r2'],
               '[{"value": 2, "record_ids": ["r1"]}]', '[]', 'promoted', now(), article_id
          FROM articles WHERE slug = %s
        """,
        (f"wsb:{slug}", slug),
    )


def published_brief(db: Conn) -> None:
    seed(db)
    sign(db)
    link_wsb(db, SLUG)


def draft_brief(db: Conn, slug: str = "draft-brief") -> None:
    seed(db, slug=slug, headline="Unsigned draft headline")
    link_wsb(db, slug)


# --- Tiers -------------------------------------------------------------------------


def test_tiers_only_ever_add_entitlements() -> None:
    free, pro, team = TIERS["free"], TIERS["pro"], TIERS["team"]
    assert free.entitlements < pro.entitlements < team.entitlements
    assert (free.price_usd_month, pro.price_usd_month, team.price_usd_month) == (
        0,
        49,
        149,
    )


# --- Briefs ---------------------------------------------------------------------------


def test_free_reader_sees_headlines_only(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    published_brief(db)
    draft_brief(db)
    body = make_client(ledger_dsn, tmp_path).get("/api/v1/briefs").json()
    assert body["tier"] == "free"
    [item] = body["items"]
    assert item["slug"] == SLUG
    assert "body_markdown" not in item
    assert item["editorial_proof_hash"].endswith("…")


def test_pro_reader_gets_full_brief_and_a_claimed_tier_is_ignored(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    published_brief(db)
    client = make_client(ledger_dsn, tmp_path)
    claimed = client.get("/api/v1/briefs", headers={"X-Tier": "team"}).json()
    assert claimed["tier"] == "free"
    pro = client.get(
        "/api/v1/briefs", headers=bearer(account_key(ledger_dsn, tmp_path, "pro"))
    )
    [item] = pro.json()["items"]
    assert "body_markdown" in item and len(item["editorial_proof_hash"]) == 64


def test_unknown_key_is_refused(ledger_dsn: str, tmp_path: Path) -> None:
    response = make_client(ledger_dsn, tmp_path).get(
        "/api/v1/briefs", headers=bearer("nc_nope")
    )
    assert response.status_code == 401


# --- The publication gate cannot be bypassed --------------------------------------------

ALLOWED_WRITES = {
    ("POST", "/api/v1/fleet/run"),
    ("POST", "/api/v1/watches"),
    ("DELETE", "/api/v1/watches/{watch_id}"),
}


def test_gateway_has_no_publish_route(ledger_dsn: str, tmp_path: Path) -> None:
    app = make_client(ledger_dsn, tmp_path).app
    writes = {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods
        if method not in {"GET", "HEAD"}
    }
    assert writes == ALLOWED_WRITES


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v1/briefs"),
        ("PUT", f"/api/v1/briefs/{SLUG}"),
        ("POST", f"/api/v1/briefs/{SLUG}/publish"),
        ("POST", f"/api/v1/articles/{SLUG}/sign"),
        ("PATCH", "/api/v1/dossiers"),
        ("POST", "/api/v1/dossiers/DOSSIER-2026-11-27-GEOLOGY_MINING/publish"),
    ],
)
def test_publishing_through_the_gateway_without_sign_off_fails(
    db: Conn, ledger_dsn: str, tmp_path: Path, method: str, path: str
) -> None:
    draft_brief(db, slug=SLUG)
    client = make_client(ledger_dsn, tmp_path)
    key = account_key(ledger_dsn, tmp_path, "team")
    response = client.request(
        method,
        path,
        headers=bearer(key),
        json={"status": "published", "human_approved": True},
    )
    assert response.status_code in {404, 405}
    row = db.execute(
        "SELECT status::text, human_approved, editorial_proof_hash FROM articles WHERE slug = %s",
        (SLUG,),
    ).fetchone()
    assert row == ("drafting", False, None)
    assert client.get("/api/v1/briefs", headers=bearer(key)).json()["items"] == []


def test_read_connections_cannot_write(db: Conn, ledger_dsn: str) -> None:
    draft_brief(db)
    with (
        pytest.raises(errors.ReadOnlySqlTransaction),
        Database(ledger_dsn).read() as conn,
    ):
        conn.execute("UPDATE articles SET human_approved = true")
    assert db.execute("SELECT bool_or(human_approved) FROM articles").fetchone() == (
        False,
    )


def test_gateway_sql_never_writes_articles_or_editions() -> None:
    statements = [value for name, value in vars(queries).items() if name.isupper()]
    for sql in statements:
        flat = " ".join(str(sql).split()).upper()
        for table in ("ARTICLES", "FIELD_DOSSIER_EDITIONS", "STORY_CANDIDATES"):
            assert f"UPDATE {table}" not in flat
            assert f"INSERT INTO {table}" not in flat
        assert "HUMAN_APPROVED =" not in flat
        assert "HUMAN_APPROVED=" not in flat


def test_article_trigger_still_refuses_unsigned_publication(db: Conn) -> None:
    draft_brief(db, slug=SLUG)
    with pytest.raises(errors.CheckViolation, match="human_approved must be TRUE"):
        db.execute(
            "UPDATE articles SET status = 'published', analysis_tier = 'llm_verified' WHERE slug = %s",
            (SLUG,),
        )


def test_dossier_trigger_refuses_unsigned_publication(db: Conn) -> None:
    with pytest.raises(errors.CheckViolation, match="human_approved must be TRUE"):
        db.execute(
            """
            INSERT INTO field_dossier_editions
                (dossier_id, beat, edition_date, run_id, html_sha256, analysis_tier, status)
            VALUES ('DOSSIER-2026-11-27-GEOLOGY_MINING', 'geology_mining', '2026-11-27',
                    'abc', %s, 'llm_verified', 'published')
            """,
            ("0" * 64,),
        )


def test_fleet_run_never_publishes(db: Conn, ledger_dsn: str, tmp_path: Path) -> None:
    draft_brief(db, slug=SLUG)
    ran: list[str] = []

    def runner(conn: psycopg.Connection[Any]) -> RunOutcome:
        ran.append("seldon_civic")
        return RunOutcome(written=3, rejected=0)

    fleet = Fleet(
        ledger_dsn,
        tmp_path / "runs.jsonl",
        env={},
        runners={"seldon_civic": runner},
        spawn=immediate,
    )
    client = make_client(ledger_dsn, tmp_path, fleet=fleet)
    response = client.post(
        "/api/v1/fleet/run",
        json={"target": "engine", "key": "seldon_civic"},
        headers={"X-Desk-Token": DESK_TOKEN},
    )
    events = [json.loads(line) for line in response.text.splitlines()]
    assert ran == ["seldon_civic"]
    assert events[0]["event"] == "started"
    assert events[-1] == {
        "event": "finished",
        "engine": "seldon_civic",
        "status": "ok",
        "written": 3,
        "rejected": 0,
        "errors": [],
    }
    assert db.execute(
        "SELECT count(*) FROM articles WHERE status = 'published'"
    ).fetchone() == (0,)


# --- Field Dossier -------------------------------------------------------------------------

DOSSIER_ID = "DOSSIER-2026-11-20-GEOLOGY_MINING"


def publish_edition(db: Conn, html: bytes, published_at: datetime) -> None:
    """What a Phase 4 Desk sign-off will write; done by hand here."""
    db.execute(
        """
        INSERT INTO field_dossier_editions
            (dossier_id, beat, edition_date, run_id, html_sha256, record_count,
             verified_count, summary, analysis_tier, status, human_approved,
             editor_name, editorial_proof_hash, signed_at, published_at)
        VALUES (%s, 'geology_mining', '2026-11-20', 'run123', %s, 5, 3, 'Summary',
                'llm_verified', 'published', true, 'Desk Editor', %s, now(), %s)
        """,
        (DOSSIER_ID, hashlib.sha256(html).hexdigest(), "f" * 64, published_at),
    )


def test_dossiers_are_gated_by_tier(db: Conn, ledger_dsn: str, tmp_path: Path) -> None:
    html = b"<!doctype html><p>broadsheet</p>"
    publish_edition(db, html, datetime.now(UTC) - timedelta(days=1))
    db.execute(
        """
        INSERT INTO field_dossier_editions (dossier_id, beat, edition_date, run_id, html_sha256)
        VALUES ('DOSSIER-2026-11-27-SACRED_HERITAGE', 'sacred_heritage', '2026-11-27', 'r2', %s)
        """,
        ("0" * 64,),
    )
    editions = tmp_path / "dossiers" / "editions"
    editions.mkdir(parents=True)
    (editions / f"{DOSSIER_ID}.html").write_bytes(html)
    client = make_client(ledger_dsn, tmp_path)

    free = client.get("/api/v1/dossiers").json()
    assert free["delayed_days"] == 7 and free["items"] == []  # published a day ago

    pro_key = account_key(ledger_dsn, tmp_path, "pro")
    [item] = client.get("/api/v1/dossiers", headers=bearer(pro_key)).json()["items"]
    assert item["dossier_id"] == DOSSIER_ID  # the unsigned edition is never listed
    assert client.get(item["broadsheet"], headers=bearer(pro_key)).text == html.decode()
    assert client.get(item["broadsheet"]).status_code == 403

    (editions / f"{DOSSIER_ID}.html").write_bytes(html + b"tampered")
    assert client.get(item["broadsheet"], headers=bearer(pro_key)).status_code == 409


def test_free_reader_gets_delayed_samples(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    publish_edition(db, b"x", datetime.now(UTC) - timedelta(days=10))
    [item] = make_client(ledger_dsn, tmp_path).get("/api/v1/dossiers").json()["items"]
    assert "broadsheet" not in item and item["html_sha256"].endswith("…")


# --- Receipts ---------------------------------------------------------------------------------


def test_receipt_for_a_cited_source_checks_custody(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    published_brief(db)
    text = db.execute(
        "SELECT verbatim_text FROM source_registry WHERE source_id = 'S-1'"
    ).fetchone()
    assert text is not None
    (tmp_path / "archive").mkdir()
    (tmp_path / "archive" / "x.blob").write_text(text[0], encoding="utf-8")
    client = make_client(ledger_dsn, tmp_path)
    free = client.get("/api/v1/receipts/S-1").json()
    assert free["verification"] == "published" and free["custody"] == "match"
    assert free["sha256"].endswith("…")
    assert free["gatepost"] == {"status": "not_a_gatepost_record"}
    pro = client.get(
        "/api/v1/receipts/S-1", headers=bearer(account_key(ledger_dsn, tmp_path, "pro"))
    )
    assert len(pro.json()["sha256"]) == 64


def test_receipt_for_an_unpublished_source_is_not_found(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    draft_brief(db)
    client = make_client(ledger_dsn, tmp_path)
    assert client.get("/api/v1/receipts/S-1").status_code == 404
    assert client.get("/api/v1/receipts/../../etc").status_code == 404


def test_dossier_receipt_only_for_published_editions(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    publish_edition(db, b"x", datetime.now(UTC) - timedelta(days=1))
    blob = tmp_path / "dossiers" / "archive" / "S-900000001.blob"
    blob.parent.mkdir(parents=True)
    blob.write_bytes(b"sealed")
    line = {
        "run_id": "run123",
        "analysis_tier": "llm_verified",
        "evidence": [
            {
                "source_id": "S-900000001",
                "sha256": hashlib.sha256(b"sealed").hexdigest(),
                "archive_path": str(blob),
                "origin_url": "https://mrdata.usgs.gov/x",
                "tier": "tier_1_primary",
                "kind": "mrds_record_json",
            }
        ],
    }
    other = {
        **line,
        "run_id": "unpublished",
        "evidence": [{**line["evidence"][0], "source_id": "S-900000002"}],
    }  # type: ignore[dict-item]
    (tmp_path / "dossiers" / "field_dossiers.jsonl").write_text(
        json.dumps(line) + "\n" + json.dumps(other) + "\n"
    )
    client = make_client(ledger_dsn, tmp_path)
    found = client.get("/api/v1/receipts/S-900000001").json()
    assert found["dossier_id"] == DOSSIER_ID and found["custody"] == "match"
    assert client.get("/api/v1/receipts/S-900000002").status_code == 404


# --- Civic map ----------------------------------------------------------------------------------


def pdx1_store(path: Path) -> Path:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE intelligence_records (record_id TEXT PRIMARY KEY, source TEXT);
        CREATE TABLE record_entities (record_id TEXT, entity_id TEXT);
        INSERT INTO intelligence_records VALUES ('a', 'ORESTAR'), ('b', 'WA_PDC'), ('c', 'PORTLAND_PRESS');
        INSERT INTO record_entities VALUES ('a', 'metro'), ('b', 'metro'), ('c', 'metro');
        """
    )
    conn.commit()
    conn.close()
    return path


def test_civic_map_by_tier(ledger_dsn: str, tmp_path: Path) -> None:
    store = pdx1_store(tmp_path / "pdx1.db")
    graph = httpx.MockTransport(
        lambda request: httpx.Response(
            200, json={"nodes": [{"id": "metro"}], "ties": []}
        )
    )
    client = make_client(
        ledger_dsn,
        tmp_path,
        pdx1_store_path=store,
        pdx1_api_url="http://127.0.0.1:8002",
        http=httpx.Client(transport=graph),
    )
    free = client.get("/api/v1/civic-map").json()
    assert free["records_by_source"] == {"ORESTAR": 1, "OLIS": 0, "WA_PDC": 1}
    assert "graph" not in free
    pro = client.get(
        "/api/v1/civic-map", headers=bearer(account_key(ledger_dsn, tmp_path, "pro"))
    ).json()
    assert pro["graph"]["nodes"] == [{"id": "metro"}]
    assert {row["source"] for row in pro["entities"]} == {"ORESTAR", "WA_PDC"}


# --- Fleet run guard ------------------------------------------------------------------------------


def test_fleet_run_is_loopback_and_token_only(ledger_dsn: str, tmp_path: Path) -> None:
    body = {"target": "engine", "key": "seldon_civic"}
    remote = make_client(ledger_dsn, tmp_path, client=("203.0.113.9", 4000))
    assert (
        remote.post(
            "/api/v1/fleet/run", json=body, headers={"X-Desk-Token": DESK_TOKEN}
        ).status_code
        == 403
    )
    local = make_client(ledger_dsn, tmp_path)
    assert local.post("/api/v1/fleet/run", json=body).status_code == 403
    unset = make_client(ledger_dsn, tmp_path, desk_token=None)
    assert (
        unset.post(
            "/api/v1/fleet/run", json=body, headers={"X-Desk-Token": "x"}
        ).status_code
        == 503
    )


def test_beat_run_streams_and_allows_one_at_a_time(
    ledger_dsn: str, tmp_path: Path
) -> None:
    def work(beat: str, emit: Callable[[dict[str, Any]], None]) -> None:
        emit({"event": "rendered", "beat": beat})

    client = make_client(
        ledger_dsn, tmp_path, beat_runner=BeatRunner(work, spawn=immediate)
    )
    response = client.post(
        "/api/v1/fleet/run",
        json={"target": "beat", "key": "geology_mining"},
        headers={"X-Desk-Token": DESK_TOKEN},
    )
    events = [json.loads(line)["event"] for line in response.text.splitlines()]
    assert events == ["started", "rendered", "finished"]

    held = BeatRunner(lambda _b, _e: None, spawn=lambda _job: None)  # never finishes
    busy = make_client(ledger_dsn, tmp_path, beat_runner=held)
    assert held.start("geology_mining") is not None
    again = busy.post(
        "/api/v1/fleet/run",
        json={"target": "beat", "key": "uap_ancient"},
        headers={"X-Desk-Token": DESK_TOKEN},
    )
    assert again.status_code == 409


# --- Watches ------------------------------------------------------------------------------------


def test_watches_are_team_only(ledger_dsn: str, tmp_path: Path) -> None:
    client = make_client(ledger_dsn, tmp_path)
    assert client.get("/api/v1/watches").status_code == 403
    pro = bearer(account_key(ledger_dsn, tmp_path, "pro"))
    assert (
        client.post(
            "/api/v1/watches", json={"kind": "keyword", "value": "x"}, headers=pro
        ).status_code
        == 403
    )


def test_team_watch_lifecycle_is_ledgered_first(
    ledger_dsn: str, tmp_path: Path
) -> None:
    client = make_client(ledger_dsn, tmp_path)
    team = bearer(account_key(ledger_dsn, tmp_path, "team"))
    created = client.post(
        "/api/v1/watches",
        json={
            "kind": "commodity",
            "value": "  gold  placer ",
            "sources": ["proc_track"],
        },
        headers=team,
    )
    assert created.status_code == 201
    watch = created.json()
    assert watch["value"] == "gold placer" and watch["sources"] == ["proc_track"]
    assert [
        item["watch_id"]
        for item in client.get("/api/v1/watches", headers=team).json()["items"]
    ] == [watch["watch_id"]]
    assert (
        client.delete(f"/api/v1/watches/{watch['watch_id']}", headers=team).status_code
        == 204
    )
    assert client.get("/api/v1/watches", headers=team).json()["items"] == []
    other = bearer(account_key(ledger_dsn, tmp_path, "team"))
    assert (
        client.delete(f"/api/v1/watches/{uuid.uuid4()}", headers=other).status_code
        == 404
    )
    events = [
        json.loads(line)["event"]
        for line in (tmp_path / "platform_gateway.jsonl").read_text().splitlines()
    ]
    assert events[:2] == ["watch_added", "watch_removed"]


def test_bad_watch_is_rejected(ledger_dsn: str, tmp_path: Path) -> None:
    client = make_client(ledger_dsn, tmp_path)
    team = bearer(account_key(ledger_dsn, tmp_path, "team"))
    assert (
        client.post(
            "/api/v1/watches", json={"kind": "person", "value": "x"}, headers=team
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/watches",
            json={"kind": "keyword", "value": "x", "sources": ["moby"]},
            headers=team,
        ).status_code
        == 422
    )


# --- Roles, proxies, CORS, environment ---------------------------------------------------


def test_edge_role_has_no_fleet_route_and_loads_no_engine_code(
    ledger_dsn: str, tmp_path: Path
) -> None:
    import subprocess
    import sys

    script = f"""
import sys
from pathlib import Path
from platform_api.app import create_app
from platform_api.settings import Settings
app = create_app(Settings(dsn={ledger_dsn!r}, ledger_path=Path({str(tmp_path / "l.jsonl")!r}),
    dossier_dir=Path({str(tmp_path)!r}), fleet_run_log=Path({str(tmp_path / "f.jsonl")!r}),
    archive_root=Path({str(tmp_path)!r}), role="edge"))
paths = sorted(getattr(r, "path", "") for r in app.routes)
assert "/api/v1/fleet/run" not in paths, paths
heavy = [m for m in ("newsroom.penfield_desk.fleet", "platform_api.runs",
    "platform_api.desk_routes", "field_dossier.collectors", "field_dossier.beats",
    "spec1_bridge.adapters.base_adapter") if m in sys.modules]
assert heavy == [], heavy
print("ok")
"""
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "ok"
    edge = make_client(ledger_dsn, tmp_path, role="edge")
    response = edge.post(
        "/api/v1/fleet/run",
        json={"target": "all_engines"},
        headers={"X-Desk-Token": DESK_TOKEN},
    )
    assert response.status_code in {404, 405}


@pytest.mark.parametrize(
    "header",
    ["X-Forwarded-For", "Forwarded", "X-Real-IP", "Via", "X-Forwarded-Host"],
)
def test_desk_refuses_fleet_runs_that_came_through_a_proxy(
    ledger_dsn: str, tmp_path: Path, header: str
) -> None:
    client = make_client(ledger_dsn, tmp_path)  # loopback client, right token
    response = client.post(
        "/api/v1/fleet/run",
        json={"target": "engine", "key": "seldon_civic"},
        headers={"X-Desk-Token": DESK_TOKEN, header: "203.0.113.9"},
    )
    assert response.status_code == 403
    assert "proxy" in response.json()["detail"]


def test_cors_allows_only_configured_origins(ledger_dsn: str, tmp_path: Path) -> None:
    preflight = {
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "Authorization",
    }
    allowed = "https://cls-1000.github.io"
    client = make_client(ledger_dsn, tmp_path, cors_origins=(allowed,))
    ok = client.options("/api/v1/briefs", headers={"Origin": allowed, **preflight})
    assert ok.headers.get("access-control-allow-origin") == allowed
    other = client.options(
        "/api/v1/briefs", headers={"Origin": "https://evil.example", **preflight}
    )
    assert "access-control-allow-origin" not in other.headers
    closed = make_client(ledger_dsn, tmp_path)
    response = closed.get("/api/v1/health", headers={"Origin": allowed})
    assert "access-control-allow-origin" not in response.headers


def test_broadsheet_links_use_public_api_url(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    publish_edition(db, b"x", datetime.now(UTC) - timedelta(days=1))
    client = make_client(
        ledger_dsn, tmp_path, public_api_url="https://api.notitiacivica.com"
    )
    key = account_key(ledger_dsn, tmp_path, "pro")
    [item] = client.get("/api/v1/dossiers", headers=bearer(key)).json()["items"]
    assert item["broadsheet"] == (
        f"https://api.notitiacivica.com/api/v1/dossiers/{DOSSIER_ID}/broadsheet"
    )


def test_fact_briefs_are_listed_under_all_but_no_named_edition(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    seed(db)
    sign(db)  # published, never linked to a story candidate: a FACT BRIEF
    client = make_client(ledger_dsn, tmp_path)
    [item] = client.get("/api/v1/briefs").json()["items"]
    assert item["slug"] == SLUG and item["edition"] == "fact-brief"
    assert item["badge"] == "analysis" and item["section"] == "ledger"
    assert [
        i["slug"]
        for i in client.get("/api/v1/briefs?edition=fact-brief").json()["items"]
    ] == [SLUG]
    assert client.get("/api/v1/briefs?edition=wsb").json()["items"] == []
    assert client.get("/api/v1/briefs?edition=nope").status_code == 404


def test_wsb_article_is_listed_once_under_its_edition(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    published_brief(db)
    client = make_client(ledger_dsn, tmp_path)
    [item] = client.get("/api/v1/briefs?edition=wsb").json()["items"]
    assert item["edition"] == "wsb"
    assert client.get("/api/v1/briefs?edition=fact-brief").json()["items"] == []


def test_settings_read_dotenv_first(tmp_path: Path) -> None:
    from platform_api.settings import load_env

    (tmp_path / ".env").write_text(
        "PLATFORM_ROLE=edge\n"
        "PUBLIC_API_URL=https://api.notitiacivica.com/\n"
        "CORS_ORIGINS=https://cls-1000.github.io, http://127.0.0.1:4321/\n"
        "PDX1_API_URL=http://127.0.0.1:8002\n"
    )
    values = load_env(tmp_path, {"PLATFORM_DESK_TOKEN": "t"})
    config = Settings.from_env(values)
    assert config.role == "edge"  # from .env
    assert config.desk_token == "t"  # what .env leaves out comes from the process
    assert config.public_api_url == "https://api.notitiacivica.com"
    assert config.cors_origins == (
        "https://cls-1000.github.io",
        "http://127.0.0.1:4321",
    )
    assert config.pdx1_api_url == "http://127.0.0.1:8002"
    with pytest.raises(ValueError, match="PLATFORM_ROLE"):
        Settings.from_env({"PLATFORM_ROLE": "public"})


def test_a_role_set_by_the_process_beats_dotenv(tmp_path: Path) -> None:
    """The VM's systemd unit sets PLATFORM_ROLE=edge; a copied desk .env cannot undo it."""
    from platform_api.settings import load_env

    (tmp_path / ".env").write_text("PLATFORM_ROLE=desk\nPUBLIC_API_URL=https://x\n")
    config = Settings.from_env(load_env(tmp_path, {"PLATFORM_ROLE": "edge"}))
    assert config.role == "edge" and config.public_api_url == "https://x"
