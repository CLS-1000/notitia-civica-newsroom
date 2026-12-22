"""[Lane Brief] and [Story File]: everything a lane brought in, and what left."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_phase2_workstation import BASE_URL, SLUG, seed, sign

from newsroom.penfield_desk import tangibles
from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.fleet import ENGINES

LANE = "ubik_oregon"


@pytest.fixture
def desk(ledger_dsn: str, db: Conn) -> Iterator[TestClient]:
    with TestClient(create_app(ledger_dsn, lambda: None), base_url=BASE_URL) as client:
        yield client


def lead(db: Conn, question: str, adapter: str = LANE, days_ago: int = 0) -> str:
    record = uuid.uuid4()
    db.execute(
        """
        INSERT INTO triage_records
            (record_id, adapter_name, subject_domain, anomaly_score, source_ids,
             decomposition_receipt, paste_ready_prompt, public_question, created_at)
        VALUES (%s, %s, 'oregon_legislature', 10, ARRAY['S-1'], '{}', 'x', %s, %s)
        """,
        (record, adapter, question, datetime.now(UTC) - timedelta(days=days_ago)),
    )
    return str(record)


def research(db: Conn, question: str, status: str) -> None:
    receipt = {"artifacts": [{"origin_url": "https://news.example.com/a"}]}
    db.execute(
        """
        INSERT INTO research_leads
            (lead_id, adapter_name, subject_domain, anomaly_score, failed_gate,
             failed_reason, public_question, paste_ready_prompt, receipt, status)
        VALUES (%s, %s, 'oregon_legislature', 5, 'authority', 'news only', %s, 'x',
                %s, %s)
        """,
        (uuid.uuid4(), LANE, question, json.dumps(receipt), status),
    )


def test_a_lane_brief_keeps_what_the_desk_did_not_take(
    desk: TestClient, db: Conn
) -> None:
    seed(db)
    sign(db)
    lead(db, "Nobody picked this up")
    lead(db, "Too old", days_ago=30)
    research(db, "Only in the news", "needs_primary_source")
    research(db, "Set aside by the editor", "dismissed")

    brief = tangibles.lane_brief(db, LANE, 7)

    assert [entry.place for entry in brief.taken] == ["public"]
    assert {heading: len(shown) for heading, shown, _ in brief.excess} == {
        "Waiting": 1,
        "Needs a primary source": 1,
        "Set aside": 1,
    }
    page = desk.get(f"/tangibles/lanes/{LANE}").text
    for text in (
        "[Oregon Civic Lane Brief]",
        "[What The Desk Took]",
        "[The Excess]",
        "Nobody picked this up",
        "Only in the news",
        "https://news.example.com/a",
        "Set aside by the editor",
    ):
        assert text in page
    assert "Too old" not in page
    assert "Too old" in desk.get(f"/tangibles/lanes/{LANE}?days=60").text
    assert f"/tangibles/lanes/{LANE}" in desk.get("/tangibles").text


def test_a_story_signed_in_counts_as_taken(desk: TestClient, db: Conn) -> None:
    seed(db)
    record = lead(db, "Signed in, not drafted yet")
    db.execute(
        "INSERT INTO desk_admissions (origin, target_id, editor_name) "
        "VALUES ('lead', %s, 'Desk Editor')",
        (record,),
    )
    brief = tangibles.lane_brief(db, LANE, 7)
    assert "Signed in, not drafted yet" in [entry.label for entry in brief.taken]


def test_a_restricted_address_is_never_printed(desk: TestClient, db: Conn) -> None:
    seed(db)
    sign(db)
    assert "https://example.gov/x" in desk.get(f"/tangibles/lanes/{LANE}").text
    db.execute(
        "INSERT INTO restricted_sources (source_id, reason) "
        "VALUES ('S-1', 'site location'), ('S-2', 'site location')"
    )
    for path in (f"lanes/{LANE}", f"stories/{SLUG}"):
        page = desk.get(f"/tangibles/{path}").text
        assert "Editor Eyes Only" in page and "https://example.gov/x" not in page


def test_a_long_list_says_how_many_it_left_out(
    desk: TestClient, db: Conn, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tangibles, "LIST_LIMIT", 2)
    for number in range(5):
        lead(db, f"Lead {number}")
    page = desk.get(f"/tangibles/lanes/{LANE}").text
    assert "Waiting (5)" in page and "3 more are not listed" in page


def test_a_story_file_needs_a_signature(desk: TestClient, db: Conn) -> None:
    seed(db)
    assert desk.get(f"/tangibles/stories/{SLUG}").status_code == 404
    proof = sign(db)["editorial_proof_hash"]

    page = desk.get(f"/tangibles/stories/{SLUG}").text
    for text in (
        "[Sign-Offs]",
        "[Source Register]",
        "The audit period is not stated.",
        "started in manual mode",
        "Desk Editor",
        "Oregon Civic",
        proof,
    ):
        assert text in page
    assert f"/tangibles/stories/{SLUG}" in desk.get("/tangibles").text


def test_every_lane_has_a_brief_even_with_nothing_in_it(desk: TestClient) -> None:
    for engine in ENGINES:
        assert desk.get(f"/tangibles/lanes/{engine.key}").status_code == 200
    assert desk.get("/tangibles/lanes/nothing").status_code == 404
    assert desk.get("/tangibles?days=0").status_code == 422


def test_an_observation_lane_lists_its_observations(desk: TestClient, db: Conn) -> None:
    db.execute(
        """
        INSERT INTO sociology_telemetry.narrative_observations
            (domain, narrative_label, observed_text, metrics)
        VALUES (6, 'uap_cluster', 'Three reports near one flight path', %s)
        """,
        (json.dumps({"receipt": {"detector": "valis_uap"}}),),
    )
    page = desk.get("/tangibles/lanes/valis_uap").text
    assert "Three reports near one flight path" in page
    assert "Observation (1)" in page


def test_the_pages_change_nothing(desk: TestClient, db: Conn) -> None:
    seed(db)
    sign(db)
    before = db.execute(
        "SELECT md5(string_agg(a::text, '')) FROM articles a"
    ).fetchone()
    for path in ("", f"/lanes/{LANE}", f"/stories/{SLUG}"):
        assert desk.get(f"/tangibles{path}").status_code == 200
        assert desk.post(f"/tangibles{path}").status_code == 405
    after = db.execute("SELECT md5(string_agg(a::text, '')) FROM articles a").fetchone()
    assert before == after


def test_before_migration_015_a_brief_still_opens(desk: TestClient, db: Conn) -> None:
    seed(db)
    sign(db)
    db.execute("DROP TABLE desk_admissions, desk_settings")
    assert desk.get(f"/tangibles/lanes/{LANE}").status_code == 200
    assert desk.get(f"/tangibles/stories/{SLUG}").status_code == 200
