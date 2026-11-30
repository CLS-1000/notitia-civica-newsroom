"""Field Dossier review and sign-off on the Penfield Desk, against a real ledger DB.

Editions are built with the real pipeline (run_beat) from a stub producer and a
mocked local verifier, so the gates see exactly what a live run writes.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_phase2_workstation import BASE_URL, FakeAnthropic, drafter

from field_dossier.beats import BEAT_BY_SLUG
from field_dossier.collectors import CollectResult, Producer
from field_dossier.editions import latest_edition
from field_dossier.pipeline import RunOptions, run_beat
from field_dossier.records import EvidencePackage, TangibleRecord, record_id_for
from field_dossier.store import DossierStore
from field_dossier.verifier import OllamaVerifier
from newsroom.harlan_eternity.signoff import (
    DOSSIER_REQUIRED_CHECKS,
    SignOffError,
    dossier_review,
    sign_and_publish_dossier,
)
from newsroom.penfield_desk.app import create_app

NOW = datetime(2026, 11, 27, 17, 0, tzinfo=UTC)
ALL_CHECKS = dict.fromkeys(DOSSIER_REQUIRED_CHECKS, True)
BODY = "Cracker Creek Placer, a historic gold placer, Baker County."


def ollama(supported: bool) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.2:triage"}]})
        answer = {"supported": supported, "reason": "checked"}
        return httpx.Response(200, json={"response": json.dumps(answer)})

    return httpx.MockTransport(handle)


def make_edition(
    tmp_path: Path,
    beat_slug: str = "geology_mining",
    *,
    fixture: bool = False,
    location: str = "44.7500, -118.2000",
    supported: bool = True,
) -> Path:
    archive = tmp_path / "archive"
    archive.mkdir(exist_ok=True)
    blob = archive / "S-900000001.blob"
    blob.write_text(BODY, encoding="utf-8")
    evidence = EvidencePackage(
        source_id="S-900000001",
        source_name="mrds_record_json",
        origin_url="https://mrdata.usgs.gov/mrds/show-mrds.php?dep_id=1",
        sha256=hashlib.sha256(blob.read_bytes()).hexdigest(),
        captured_at=NOW.isoformat(),
        archive_path=str(blob),
        tier="tier_1_primary",
        kind="mrds_record_json",
        fixture=fixture,
    )
    record = TangibleRecord(
        record_id=record_id_for(beat_slug, "probe", "k1"),
        beat=beat_slug,
        producer="probe",
        title="Cracker Creek Placer",
        central_finding="USGS MRDS records Cracker Creek Placer as a historic gold placer.",
        reference="T9S R38E Sec 30, Willamette Meridian",
        record_date="",
        score=72.0,
        signal="MINERAL_RECORD",
        open_question="Is it under an active claim?",
        records_to_pull=("https://mrdata.usgs.gov/mrds/show-mrds.php?dep_id=1",),
        evidence=(evidence,),
        excerpt="Cracker Creek Placer",
        location=location,
    )
    producer = Producer("probe", "Probe", lambda _ctx: CollectResult(records=[record]))
    beat = replace(BEAT_BY_SLUG[beat_slug], producers=(producer,))
    dossier_dir = tmp_path / "dossiers"
    verifier = OllamaVerifier({}, transport=ollama(supported))
    run_beat(
        beat,
        DossierStore(dossier_dir),
        RunOptions(env={}, as_of=NOW, fixture_dir=tmp_path / "no-fixtures"),
        verifier,
    )
    return dossier_dir


def failed(dossier_dir: Path, beat: str) -> set[str]:
    return {
        g["gate"] for g in dossier_review(beat, dossier_dir)["gates"] if not g["passed"]
    }


# --- Gates ----------------------------------------------------------------------------


def test_a_clean_verified_edition_passes_every_gate(tmp_path: Path) -> None:
    dossier_dir = make_edition(tmp_path)
    review = dossier_review("geology_mining", dossier_dir)
    assert review["issues"] == []
    assert {g["gate"] for g in review["gates"]} == {
        "broadsheet_matches_ledger",
        "llm_verified_records",
        "custody",
        "live_sources",
        "quarantine_banner",
        "coordinates_redacted",
    }


def test_tampered_payload_fails_custody(tmp_path: Path) -> None:
    dossier_dir = make_edition(tmp_path)
    blob = tmp_path / "archive" / "S-900000001.blob"
    blob.chmod(0o644)
    blob.write_text(BODY + " edited", encoding="utf-8")
    assert failed(dossier_dir, "geology_mining") == {"custody"}


def test_fixture_records_cannot_be_published(tmp_path: Path) -> None:
    assert "live_sources" in failed(
        make_edition(tmp_path, fixture=True), "geology_mining"
    )


def test_unverified_edition_cannot_be_published(tmp_path: Path) -> None:
    dossier_dir = make_edition(tmp_path, supported=False)
    assert "llm_verified_records" in failed(dossier_dir, "geology_mining")


def test_quarantine_banner_is_required(tmp_path: Path) -> None:
    dossier_dir = make_edition(tmp_path, "uap_ancient")
    assert failed(dossier_dir, "uap_ancient") == set()
    page = dossier_dir / "field-dossier_uap_ancient.html"
    page.write_text(page.read_text().replace("SOCIOLOGY &amp; ANOMALY", "REMOVED"))
    assert "quarantine_banner" in failed(dossier_dir, "uap_ancient")


def test_sacred_heritage_with_coordinates_in_the_page_is_refused(
    tmp_path: Path,
) -> None:
    dossier_dir = make_edition(tmp_path, "sacred_heritage", location="")
    assert failed(dossier_dir, "sacred_heritage") == set()
    page = dossier_dir / "field-dossier_sacred_heritage.html"
    page.write_text(
        page.read_text().replace("</body>", "<p>45.6123, -121.1876</p></body>")
    )
    assert "coordinates_redacted" in failed(dossier_dir, "sacred_heritage")


def test_a_rerendered_page_from_another_run_is_refused(tmp_path: Path) -> None:
    dossier_dir = make_edition(tmp_path)
    page = dossier_dir / "field-dossier_geology_mining.html"
    edition = latest_edition(dossier_dir, "geology_mining")
    assert edition is not None
    page.write_text(
        page.read_text().replace(f"run-{edition.run_id}", "run-000000000000")
    )
    assert "broadsheet_matches_ledger" in failed(dossier_dir, "geology_mining")


# --- Sign-off ------------------------------------------------------------------------------


def test_sign_off_publishes_freezes_and_ledgers_first(db: Conn, tmp_path: Path) -> None:
    dossier_dir = make_edition(tmp_path)
    result = sign_and_publish_dossier(
        "geology_mining",
        " Desk  Editor ",
        ALL_CHECKS,
        dossier_dir=dossier_dir,
        conn=db,
        clock=lambda: NOW,
    )
    row = db.execute(
        """
        SELECT status::text, analysis_tier::text, human_approved, editorial_proof_hash,
               html_sha256, editor_name, verified_count
          FROM field_dossier_editions WHERE dossier_id = %s
        """,
        (result["dossier_id"],),
    ).fetchone()
    assert row == (
        "published",
        "llm_verified",
        True,
        result["editorial_proof_hash"],
        result["html_sha256"],
        "Desk Editor",
        1,
    )
    frozen = dossier_dir / "editions" / f"{result['dossier_id']}.html"
    assert hashlib.sha256(frozen.read_bytes()).hexdigest() == result["html_sha256"]
    assert frozen.stat().st_mode & 0o222 == 0
    events = [
        json.loads(line)
        for line in (dossier_dir / "field_dossiers.jsonl").read_text().splitlines()
    ]
    assert events[-1]["event"] == "edition_signed"
    assert events[-1]["editorial_proof_hash"] == result["editorial_proof_hash"]
    assert result["source_ids"] == ["S-900000001"]

    with pytest.raises(SignOffError, match="already published"):
        sign_and_publish_dossier(
            "geology_mining",
            "Desk Editor",
            ALL_CHECKS,
            dossier_dir=dossier_dir,
            conn=db,
            clock=lambda: NOW,
        )


@pytest.mark.parametrize(
    ("editor", "checks", "expected"),
    [
        (
            "Desk Editor",
            {**ALL_CHECKS, "guardrails_reviewed": False},
            "quarantine banner",
        ),
        ("   ", ALL_CHECKS, "editor name is required"),
    ],
)
def test_refused_sign_off_writes_nothing(
    db: Conn, tmp_path: Path, editor: str, checks: dict[str, bool], expected: str
) -> None:
    dossier_dir = make_edition(tmp_path)
    ledger_before = (dossier_dir / "field_dossiers.jsonl").read_text()
    with pytest.raises(SignOffError) as refusal:
        sign_and_publish_dossier(
            "geology_mining", editor, checks, dossier_dir=dossier_dir, conn=db
        )
    assert any(expected in issue for issue in refusal.value.issues)
    assert db.execute("SELECT count(*) FROM field_dossier_editions").fetchone() == (0,)
    assert not (dossier_dir / "editions").exists()
    assert (dossier_dir / "field_dossiers.jsonl").read_text() == ledger_before


def test_gate_failure_blocks_sign_off(db: Conn, tmp_path: Path) -> None:
    dossier_dir = make_edition(tmp_path, fixture=True)
    with pytest.raises(SignOffError, match="live_sources"):
        sign_and_publish_dossier(
            "geology_mining",
            "Desk Editor",
            ALL_CHECKS,
            dossier_dir=dossier_dir,
            conn=db,
        )
    assert db.execute("SELECT count(*) FROM field_dossier_editions").fetchone() == (0,)


def test_signed_edition_reaches_the_gateway(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    from test_platform_api import account_key, bearer, make_client

    dossier_dir = make_edition(tmp_path)
    result = sign_and_publish_dossier(
        "geology_mining", "Desk Editor", ALL_CHECKS, dossier_dir=dossier_dir, conn=db
    )
    client = make_client(ledger_dsn, tmp_path, dossier_dir=dossier_dir)
    key = account_key(ledger_dsn, tmp_path, "pro")
    [item] = client.get("/api/v1/dossiers", headers=bearer(key)).json()["items"]
    assert item["dossier_id"] == result["dossier_id"]
    sheet = client.get(item["broadsheet"], headers=bearer(key))
    assert sheet.status_code == 200 and "FIELD DOSSIER" in sheet.text
    receipt = client.get("/api/v1/receipts/S-900000001", headers=bearer(key)).json()
    assert (
        receipt["custody"] == "match" and receipt["dossier_id"] == result["dossier_id"]
    )


# --- Desk routes -----------------------------------------------------------------------------


@pytest.fixture
def desk_client(ledger_dsn: str, db: Conn, tmp_path: Path) -> Any:
    dossier_dir = make_edition(tmp_path)
    app = create_app(
        ledger_dsn, lambda: drafter(FakeAnthropic()), dossier_dir=dossier_dir
    )
    with TestClient(app, base_url=BASE_URL) as client:
        yield client


def test_desk_shows_the_edition_switcher(desk_client: TestClient) -> None:
    page = desk_client.get("/").text
    assert 'class="edition-switch"' in page
    assert "WORLD STATE BRIEFS" in page and "FIELD DOSSIERS" in page


def test_dossier_page_has_three_panes(desk_client: TestClient) -> None:
    page = desk_client.get("/dossiers?beat=geology_mining").text
    for pane in (
        "SHA-256 Source Inspector",
        "Broadsheet Preview",
        "Claim / Lead Verifier",
        "Dossier Gates",
        "Human Sign-Off",
    ):
        assert pane in page, pane
    assert "custody: <strong>MATCH</strong>" in page
    assert "sandbox" in page and 'src="/dossiers/geology_mining/broadsheet"' in page
    for label in DOSSIER_REQUIRED_CHECKS.values():
        assert label in page
    assert desk_client.get("/dossiers?beat=nope").status_code == 404


def test_broadsheet_preview_allows_no_script(desk_client: TestClient) -> None:
    response = desk_client.get("/dossiers/geology_mining/broadsheet")
    assert response.status_code == 200
    assert "default-src 'none'" in response.headers["content-security-policy"]


def test_sign_route_needs_same_origin_and_every_check(
    desk_client: TestClient, db: Conn
) -> None:
    form = {f"check__{name}": "on" for name in DOSSIER_REQUIRED_CHECKS} | {
        "editor_name": "Desk Editor"
    }
    foreign = desk_client.post(
        "/dossiers/geology_mining/sign",
        data=form,
        headers={"Origin": "https://evil.example.com"},
    )
    assert foreign.status_code == 403
    partial = desk_client.post(
        "/dossiers/geology_mining/sign",
        data={"editor_name": "Desk Editor"},
        headers={"Origin": BASE_URL},
    )
    assert partial.status_code == 422 and "Not published" in partial.text
    assert db.execute("SELECT count(*) FROM field_dossier_editions").fetchone() == (0,)
    signed = desk_client.post(
        "/dossiers/geology_mining/sign", data=form, headers={"Origin": BASE_URL}
    )
    assert (
        signed.status_code == 200
        and "Published DOSSIER-2026-11-27-GEOLOGY_MINING" in signed.text
    )
    assert db.execute("SELECT status::text FROM field_dossier_editions").fetchone() == (
        "published",
    )


def test_code_verified_records_cannot_carry_an_edition_alone() -> None:
    from newsroom.dors_venabili.gatekeeper import dossier_gates

    def gates(tiers: list[str]) -> dict[str, bool]:
        records = [{"analysis_tier": tier, "is_fixture": False} for tier in tiers]
        return {
            g["gate"]: g["passed"]
            for g in dossier_gates(
                banner="",
                redact_sensitive_coords=False,
                records=records,
                html="run-abcdef123456",
                html_run_id="abcdef123456",
                run_id="abcdef123456",
                custody={},
            )
        }

    assert gates(["code_verified"])["llm_verified_records"] is False
    assert gates(["code_verified", "llm_verified"])["llm_verified_records"] is True
