"""Research leads are keyed on the page: one lead per page, repeats counted.

The importer runs for real against an httpx.MockTransport (see
test_spec1_importer), and the clean-up script against the throwaway ledger.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import psycopg
import pytest
from test_spec1_importer import (
    NEWS_URL,
    Web,
    _allocator,
    _OfflineEnricher,
    _record,
    _write,
)

from newsroom.harlan_eternity.custody import fetch_and_seal_source
from scripts import dedupe_research_leads as dedupe
from spec1_bridge import mycroft_triage, spec1_importer
from spec1_bridge.page_address import page_address
from spec1_bridge.spec1_importer import import_spec1_records

Conn = psycopg.Connection[tuple[Any, ...]]
OTHER_NEWS = "https://warontherocks.com/cogs-of-war/another-piece"


# --- The page key ------------------------------------------------------------------


@pytest.mark.parametrize(
    "variant",
    [
        "https://warontherocks.com/cogs-of-war/the-pentagons-ai-edge",
        "https://warontherocks.com/cogs-of-war/the-pentagons-ai-edge/",
        "HTTPS://WarOnTheRocks.com/cogs-of-war/the-pentagons-ai-edge",
        "https://warontherocks.com:443/cogs-of-war/the-pentagons-ai-edge#comments",
        "https://warontherocks.com/cogs-of-war/the-pentagons-ai-edge?utm_source=x&fbclid=y",
        "  https://warontherocks.com/cogs-of-war/the-pentagons-ai-edge  ",
    ],
)
def test_page_address_ignores_case_slash_port_fragment_and_tracking(
    variant: str,
) -> None:
    assert page_address(variant) == NEWS_URL


def test_page_address_keeps_what_can_name_a_different_page() -> None:
    assert page_address("https://example.org/a?id=1") != page_address(
        "https://example.org/a?id=2"
    )
    assert page_address("https://example.org/A") != page_address(
        "https://example.org/a"
    )
    assert page_address("https://example.org:8443/a") == "https://example.org:8443/a"
    assert page_address("https://example.org/") == "https://example.org/"
    assert page_address("https://example.org") == "https://example.org/"


# --- The importer checks the page before fetching ----------------------------------


def test_same_page_in_many_records_is_fetched_once(tmp_path: Path) -> None:
    store = _write(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec-1", signal_url=NEWS_URL),
            _record(record_id="rec-2", signal_url=NEWS_URL + "/"),
            _record(record_id="rec-3", signal_url=NEWS_URL + "?utm_source=feed"),
        ],
    )
    web = Web()
    result = import_spec1_records(
        store, _allocator(), archive_dir=tmp_path / "a", transport=web.transport
    )
    assert len(result.packets) == 1
    assert web.requests == [NEWS_URL]
    assert result.skipped == {"known_page": 2}
    assert result.resightings == {NEWS_URL: 2}


def test_known_page_is_skipped_before_any_fetch(tmp_path: Path) -> None:
    store = _write(
        tmp_path / "s.jsonl", [_record(record_id="rec-new", signal_url=NEWS_URL)]
    )
    web = Web()
    result = import_spec1_records(
        store,
        _allocator(),
        archive_dir=tmp_path / "a",
        transport=web.transport,
        is_known_page={NEWS_URL}.__contains__,
    )
    assert result.packets == []
    assert web.requests == []
    assert result.skipped == {"known_page": 1}
    assert result.resightings == {NEWS_URL: 1}


# --- End to end: one research lead per page, sightings counted ---------------------


@pytest.fixture
def offline_web(monkeypatch: pytest.MonkeyPatch) -> Web:
    web = Web()
    web.pages[OTHER_NEWS] = web.pages[NEWS_URL]
    real_seal = fetch_and_seal_source

    def offline_seal(*args: Any, **kwargs: Any) -> Any:
        return real_seal(*args, **{**kwargs, "transport": web.transport})

    monkeypatch.setattr(spec1_importer, "fetch_and_seal_source", offline_seal)
    return web


def research_rows(db: Conn) -> list[tuple[Any, ...]]:
    return db.execute(
        "SELECT page_url, sightings, status FROM research_leads ORDER BY page_url"
    ).fetchall()


def test_repeat_imports_add_sightings_not_rows(
    tmp_path: Path, db: Conn, offline_web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    first = _write(
        tmp_path / "first.jsonl",
        [
            _record(record_id="rec-1", signal_url=NEWS_URL),
            _record(record_id="rec-2", signal_url=NEWS_URL + "/"),
        ],
    )
    report = mycroft_triage.run_spec1(str(first), None, db, _OfflineEnricher())
    assert len(report.research) == 1
    assert research_rows(db) == [(NEWS_URL, 2, "needs_primary_source")]

    # A later run: two more records for the same page, one for a new page.
    later = _write(
        tmp_path / "later.jsonl",
        [
            _record(record_id="rec-3", signal_url=NEWS_URL),
            _record(record_id="rec-4", signal_url=NEWS_URL + "#top"),
            _record(record_id="rec-5", signal_url=OTHER_NEWS),
        ],
    )
    offline_web.requests.clear()
    report = mycroft_triage.run_spec1(str(later), None, db, _OfflineEnricher())
    assert len(report.research) == 1
    assert offline_web.requests == [OTHER_NEWS]
    assert research_rows(db) == [
        (OTHER_NEWS, 1, "needs_primary_source"),
        (NEWS_URL, 4, "needs_primary_source"),
    ]
    seen = db.execute(
        "SELECT last_seen_at IS NOT NULL FROM research_leads WHERE page_url = %s",
        (NEWS_URL,),
    ).fetchone()
    assert seen == (True,)


def test_importer_works_before_migration_013(
    tmp_path: Path, db: Conn, offline_web: Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without page_url the page check reads the receipt; sightings are skipped."""
    monkeypatch.chdir(tmp_path)
    db.execute(
        "ALTER TABLE research_leads DROP COLUMN page_url, DROP COLUMN sightings, "
        "DROP COLUMN last_seen_at"
    )
    store = _write(
        tmp_path / "s.jsonl", [_record(record_id="rec-1", signal_url=NEWS_URL)]
    )
    mycroft_triage.run_spec1(str(store), None, db, _OfflineEnricher())
    again = _write(
        tmp_path / "again.jsonl", [_record(record_id="rec-2", signal_url=NEWS_URL)]
    )
    offline_web.requests.clear()
    report = mycroft_triage.run_spec1(str(again), None, db, _OfflineEnricher())
    assert report.research == []
    assert offline_web.requests == []
    assert db.execute("SELECT count(*) FROM research_leads").fetchone() == (1,)


# --- The clean-up script -----------------------------------------------------------


def insert_lead(
    db: Conn, url: str, *, status: str = "needs_primary_source", at: str
) -> str:
    receipt = {
        "artifacts": [{"origin_url": url, "metadata": {"signal_source": "wotr"}}]
    }
    row = db.execute(
        """
        INSERT INTO research_leads
            (lead_id, adapter_name, subject_domain, anomaly_score, failed_gate,
             failed_reason, paste_ready_prompt, receipt, status, created_at)
        VALUES (gen_random_uuid(), 'spec1_importer', 'spec1_osint', 1, 'authority',
                'secondary only', 'Assess this.', %s, %s, %s)
        RETURNING lead_id::text
        """,
        (json.dumps(receipt), status, at),
    ).fetchone()
    assert row is not None
    return str(row[0])


@pytest.fixture
def duplicates(db: Conn) -> dict[str, str]:
    return {
        "first": insert_lead(db, NEWS_URL, at="2026-12-20T09:00:00Z"),
        "copy": insert_lead(db, NEWS_URL + "/", at="2026-12-20T09:01:00Z"),
        "copy2": insert_lead(db, NEWS_URL + "?utm_source=x", at="2026-12-20T09:02:00Z"),
        "other": insert_lead(db, OTHER_NEWS, at="2026-12-20T09:03:00Z"),
    }


def statuses(db: Conn) -> dict[str, tuple[str, int, str | None]]:
    rows = db.execute(
        "SELECT lead_id::text, status, sightings, page_url FROM research_leads"
    ).fetchall()
    return {str(r[0]): (r[1], r[2], r[3]) for r in rows}


def test_cleanup_dry_run_reports_and_changes_nothing(
    ledger_dsn: str,
    db: Conn,
    duplicates: dict[str, str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = statuses(db)
    assert dedupe.main(["--dsn", ledger_dsn]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary == {
        "leads": 4,
        "pages": 2,
        "to_dismiss": 2,
        "duplicate_rate": 0.5,
        "dismiss_by_source": {"wotr": 2},
        "applied": False,
    }
    assert statuses(db) == before


def test_cleanup_apply_keeps_the_earliest_and_counts_sightings(
    ledger_dsn: str, db: Conn, duplicates: dict[str, str]
) -> None:
    assert dedupe.main(["--dsn", ledger_dsn, "--apply"]) == 0
    after = statuses(db)
    assert after[duplicates["first"]] == ("needs_primary_source", 3, NEWS_URL)
    assert after[duplicates["copy"]] == ("dismissed", 1, NEWS_URL)
    assert after[duplicates["copy2"]] == ("dismissed", 1, NEWS_URL)
    assert after[duplicates["other"]] == ("needs_primary_source", 1, OTHER_NEWS)
    assert db.execute("SELECT count(*) FROM research_leads").fetchone() == (4,)
    # Running it again changes nothing more.
    assert dedupe.main(["--dsn", ledger_dsn, "--apply"]) == 0
    assert statuses(db) == after


def test_cleanup_keeps_a_promoted_lead_over_an_earlier_one(
    ledger_dsn: str, db: Conn
) -> None:
    early = insert_lead(db, NEWS_URL, at="2026-12-20T09:00:00Z")
    promoted = insert_lead(db, NEWS_URL, status="promoted", at="2026-12-20T10:00:00Z")
    assert dedupe.main(["--dsn", ledger_dsn, "--apply"]) == 0
    after = statuses(db)
    assert after[promoted] == ("promoted", 2, NEWS_URL)
    assert after[early][0] == "dismissed"


def test_cleanup_apply_refuses_before_migration_013(
    ledger_dsn: str, db: Conn, duplicates: dict[str, str]
) -> None:
    db.execute(
        "ALTER TABLE research_leads DROP COLUMN page_url, DROP COLUMN sightings, "
        "DROP COLUMN last_seen_at"
    )
    assert dedupe.main(["--dsn", ledger_dsn, "--apply"]) == 2
    rows = db.execute("SELECT DISTINCT status FROM research_leads").fetchall()
    assert rows == [("needs_primary_source",)]
