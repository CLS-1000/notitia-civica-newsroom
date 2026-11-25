"""Tests for spec1_bridge/pdx1_importer.py.

Fixture records follow pdx-1i's IntelligenceRecord.model_dump_json() exactly
(src/pdx1/models.py at ffa5f58): anomaly is null unless the record is a sigma
anomaly, url may be null, priority is ELEVATED | STANDARD | MONITOR. Sealing
runs for real through custody, against an httpx.MockTransport.
"""

from __future__ import annotations

import io
import itertools
import json
import uuid
from collections.abc import Callable
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg
import pytest

from newsroom.harlan_eternity.custody import fetch_and_seal_source
from spec1_bridge import mycroft_triage, pdx1_importer
from spec1_bridge.adapters.base_adapter import excerpt_is_verbatim, read_artifact_text
from spec1_bridge.moby_runner import allocate_source_id
from spec1_bridge.mycroft_triage import (
    Enrichment,
    OllamaEnricher,
    TriageReport,
    triage_packets,
)
from spec1_bridge.pdx1_importer import (
    Pdx1RecordError,
    classify_source_tier,
    import_pdx1_signals,
    parse_record,
    score_record,
)

ORESTAR_URL = (
    "https://secure.sos.state.or.us/orestar/gotoPublicTransactionSearch.do?id=1"
)
ORESTAR_PAGE = (
    "<html><body><h1>ORESTAR Transaction</h1>"
    "<p>Contribution $25,000 to Committee X</p></body></html>"
)
PRESS_URL = "https://www.oregonlive.com/politics/2026/10/story.html"
PRESS_PAGE = (
    "<html><body><p>Commissioner seat 3 said the vote was close.</p></body></html>"
)
SEI_URL = "https://apps.oregon.gov/sei/filing/42"
SEI_PAGE = (
    "<html><body><p>Statement of Economic Interest, filed 2026.</p></body></html>"
)
PDF_URL = "https://www.portland.gov/sites/default/files/record.bin"


def _record(**overrides: Any) -> dict[str, Any]:
    published = (datetime.now(UTC) - timedelta(days=5)).replace(microsecond=0)
    record: dict[str, Any] = {
        "record_id": "rec_a",
        "run_id": "pdx1_2026_1024_191904",
        "source": "ORESTAR",
        "source_type": "ORESTAR",
        "pattern": "Contribution $25,000 to Committee X",
        "outcome": "ESCALATE",
        "priority": "STANDARD",
        "confidence": 0.9,
        "tier": "HARD_RECORD",
        "gates": {
            "credibility": True,
            "volume": True,
            "velocity": True,
            "novelty": True,
            "detail": {},
        },
        "anomaly": None,
        "entity_ids": ["seat-metro-d2"],
        "signal_id": "sig_a",
        "dedup_hash": "",
        "url": ORESTAR_URL,
        "published_at": published.isoformat().replace("+00:00", "Z"),
        "created_at": "2026-11-01T14:41:18.943198Z",
        "origin": "live",
    }
    record.update(overrides)
    return record


ANOMALY = {
    "observed": 25000.0,
    "baseline_mean": 1200.0,
    "baseline_stddev": 900.0,
    "sigma": 25.3,
    "tier": "TIER_1",
    "window_days": 90,
    "sample_size": 40,
}


class Web:
    """Mock web: serves fixed pages and counts requests."""

    def __init__(self) -> None:
        self.requests: list[str] = []
        self.pages: dict[str, tuple[int, str, bytes]] = {
            ORESTAR_URL: (200, "text/html; charset=utf-8", ORESTAR_PAGE.encode()),
            PRESS_URL: (200, "text/html; charset=utf-8", PRESS_PAGE.encode()),
            SEI_URL: (200, "text/html; charset=utf-8", SEI_PAGE.encode()),
            PDF_URL: (200, "application/octet-stream", b"\x00\x01binary"),
        }

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        status, content_type, body = self.pages.get(
            url, (404, "text/plain", b"not found")
        )
        return httpx.Response(
            status, headers={"content-type": content_type}, content=body
        )

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handler)


def _write_store(path: Path, records: list[dict[str, Any] | str]) -> Path:
    lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _allocator() -> Callable[[], str]:
    counter = itertools.count(1)
    return lambda: f"S-{next(counter)}"


def _by_record(packets: list[Any]) -> dict[str, Any]:
    return {p.source_artifacts[0].metadata["pdx1_record_id"]: p for p in packets}


def test_classify_source_tier_uses_real_hosts() -> None:
    assert classify_source_tier(ORESTAR_URL) == "tier_1_primary"
    assert (
        classify_source_tier("https://data.wa.gov/resource/kv7h-kjye.json")
        == "tier_1_primary"
    )
    assert (
        classify_source_tier("https://olis.oregonlegislature.gov/liz/2025R1")
        == "tier_1_primary"
    )
    assert classify_source_tier(SEI_URL) == "tier_1_primary"
    assert classify_source_tier(PRESS_URL) == "tier_3_secondary"
    assert (
        classify_source_tier("https://sos.oregon.gov.example.com/x")
        == "tier_3_secondary"
    )


def test_parse_record_accepts_null_anomaly_and_null_url() -> None:
    record = parse_record(json.dumps(_record(url=None)))
    assert record.sigma is None
    assert record.anomaly is None
    assert record.url is None
    assert record.published_at.tzinfo is not None


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"priority": "HIGH"}, "unknown priority"),
        ({"tier": "TIER_1"}, "unknown tier"),
        ({"anomaly": {"score": 0.8}}, "numeric sigma"),
        ({"published_at": "yesterday"}, "bad published_at"),
        ({"record_id": None}, "record_id"),
    ],
)
def test_parse_record_rejects_what_pdx1_never_writes(
    overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(Pdx1RecordError, match=message):
        parse_record(json.dumps(_record(**overrides)))


def test_score_is_priority_floor_raised_by_sigma() -> None:
    assert score_record(parse_record(json.dumps(_record(priority="MONITOR")))) == 30.0
    assert score_record(parse_record(json.dumps(_record(priority="STANDARD")))) == 45.0
    assert score_record(parse_record(json.dumps(_record(priority="ELEVATED")))) == 60.0
    three_sigma = dict(ANOMALY, sigma=3.0)
    assert (
        score_record(
            parse_record(json.dumps(_record(priority="MONITOR", anomaly=three_sigma)))
        )
        == 60.0
    )
    assert (
        score_record(
            parse_record(json.dumps(_record(priority="ELEVATED", anomaly=ANOMALY)))
        )
        == 100.0
    )


def test_import_end_to_end_seals_for_real(tmp_path: Path) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "pdx1_signals.jsonl",
        [
            _record(record_id="rec_anomaly", priority="ELEVATED", anomaly=ANOMALY),
            _record(record_id="rec_plain"),
            _record(record_id="rec_monitor", priority="MONITOR"),
            _record(record_id="rec_no_url", url=None),
            "{not json",
            _record(
                record_id="rec_inferred",
                tier="INFERRED",
                url=SEI_URL,
                pattern="Seat 2 linked to PAC",
            ),
            _record(
                record_id="rec_press",
                tier="REPORTED",
                url=PRESS_URL,
                pattern="not in page",
            ),
        ],
    )
    result = import_pdx1_signals(
        store, _allocator(), archive_dir=tmp_path / "archive", transport=web.transport
    )
    leads = _by_record(result.packets)

    assert set(leads) == {"rec_anomaly", "rec_plain", "rec_inferred", "rec_press"}
    assert result.skipped == {"below_priority": 1, "no_url": 1, "malformed": 1}
    assert any("line 5" in error for error in result.errors)

    anomaly = leads["rec_anomaly"]
    artifact = anomaly.source_artifacts[0]
    assert anomaly.anomaly_score == 100.0
    assert anomaly.evidence_bar_passed is True
    assert anomaly.analysis_tier == "rule_based"
    assert artifact.tier == "tier_1_primary"
    assert artifact.source_id.startswith("S-") and artifact.source_id[2:].isdigit()
    assert anomaly.lead_id == str(
        uuid.uuid5(pdx1_importer.PDX1_NAMESPACE, "rec_anomaly")
    )
    assert anomaly.verbatim_excerpts == {
        artifact.source_id: "Contribution $25,000 to Committee X"
    }

    assert leads["rec_inferred"].evidence_bar_passed is False
    assert leads["rec_press"].source_artifacts[0].tier == "tier_3_secondary"

    for packet in result.packets:
        sealed = packet.source_artifacts[0]
        text = read_artifact_text(
            Path(sealed.raw_payload_path).read_bytes(), sealed.metadata["content_type"]
        )
        assert text is not None
        for excerpt in packet.verbatim_excerpts.values():
            assert excerpt and excerpt_is_verbatim(excerpt, text)


def test_duplicate_record_ids_in_one_store_count_as_known(tmp_path: Path) -> None:
    web = Web()
    store = _write_store(tmp_path / "s.jsonl", [_record(), _record()])
    result = import_pdx1_signals(
        store, _allocator(), archive_dir=tmp_path / "a", transport=web.transport
    )
    assert len(result.packets) == 1
    assert result.skipped == {"known": 1}
    assert len(web.requests) == 1


def test_seal_failure_and_unreadable_source_are_skipped(tmp_path: Path) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec_404", url="https://secure.sos.state.or.us/missing"),
            _record(record_id="rec_binary", url=PDF_URL),
            _record(record_id="rec_ok"),
        ],
    )
    result = import_pdx1_signals(
        store, _allocator(), archive_dir=tmp_path / "a", transport=web.transport
    )
    assert list(_by_record(result.packets)) == ["rec_ok"]
    assert result.skipped == {"seal_failed": 1, "no_source_text": 1}
    assert any("rec_404" in error for error in result.errors)


def test_known_leads_are_not_fetched_again(tmp_path: Path) -> None:
    store = _write_store(
        tmp_path / "s.jsonl", [_record(record_id="rec_a"), _record(record_id="rec_b")]
    )
    first = import_pdx1_signals(
        store, _allocator(), archive_dir=tmp_path / "a", transport=Web().transport
    )
    known = {p.lead_id for p in first.packets}

    web = Web()
    calls: list[str] = []

    def allocate() -> str:
        calls.append("x")
        return "S-1"

    second = import_pdx1_signals(
        store,
        allocate,
        is_known=known.__contains__,
        archive_dir=tmp_path / "b",
        transport=web.transport,
    )
    assert second.packets == []
    assert second.skipped == {"known": 2}
    assert web.requests == []
    assert calls == []


def test_missing_store_and_bad_priority(tmp_path: Path) -> None:
    result = import_pdx1_signals(tmp_path / "missing.jsonl", _allocator())
    assert result.packets == []
    assert result.errors and "store not found" in result.errors[0]
    with pytest.raises(ValueError, match="min_priority"):
        import_pdx1_signals(
            tmp_path / "missing.jsonl", _allocator(), min_priority="HIGH"
        )


class _OfflineEnricher(OllamaEnricher):
    def enrich(self, packet: Any) -> Enrichment:
        return Enrichment("unavailable", "test", error="offline")


def test_only_hard_primary_records_clear_triage(
    tmp_path: Path, db: psycopg.Connection[tuple[Any, ...]]
) -> None:
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec_hard", priority="ELEVATED", anomaly=ANOMALY),
            _record(
                record_id="rec_inferred", tier="INFERRED", url=SEI_URL, pattern="x"
            ),
            _record(record_id="rec_press", tier="REPORTED", url=PRESS_URL, pattern="x"),
        ],
    )
    result = import_pdx1_signals(
        store,
        lambda: allocate_source_id(db),
        archive_dir=tmp_path / "a",
        transport=Web().transport,
    )
    report = triage_packets(result.packets, "oregon_civic", db, _OfflineEnricher())

    assert report.written == [str(uuid.uuid5(pdx1_importer.PDX1_NAMESPACE, "rec_hard"))]
    assert {(r.gate, r.reason) for r in report.rejected} == {
        ("authority", "evidence bar not passed"),
        ("authority", "no tier 1 or tier 2 source"),
    }
    row = db.execute(
        "SELECT adapter_name, analysis_tier::text, anomaly_score FROM triage_records"
    ).fetchone()
    assert row == ("pdx1_importer", "rule_based", 100.0)
    receipt = db.execute("SELECT decomposition_receipt FROM triage_records").fetchone()
    assert receipt is not None
    (artifact,) = receipt[0]["artifacts"]
    meta = artifact["metadata"]
    assert meta["engine"] == "pdx-1i"
    assert meta["pdx1_record_id"] == "rec_hard"
    assert meta["pdx1_tier"] == "HARD_RECORD"
    assert meta["pdx1_origin"] == "live"
    assert artifact["tier"] == "tier_1_primary"


def test_cli_pdx1_store_writes_then_dedupes(
    tmp_path: Path, ledger_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mycroft_triage, "OllamaEnricher", _OfflineEnricher)
    monkeypatch.setattr(mycroft_triage, "run_adapter", lambda *_args: TriageReport())
    web = Web()
    real_seal = fetch_and_seal_source

    def offline_seal(*args: Any, **kwargs: Any) -> Any:
        return real_seal(*args, **{**kwargs, "transport": web.transport})

    monkeypatch.setattr(pdx1_importer, "fetch_and_seal_source", offline_seal)
    store = _write_store(
        tmp_path / "s.jsonl",
        [_record(priority="ELEVATED"), _record(record_id="rec_m", priority="MONITOR")],
    )

    def run(*extra: str) -> dict[str, Any]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            assert (
                mycroft_triage.main(
                    ["--dsn", ledger_dsn, "--pdx1-store", str(store), *extra]
                )
                == 0
            )
        result: dict[str, Any] = json.loads(buffer.getvalue())
        return result

    assert run()["pdx1_importer"] == {"written": 1, "rejected": 0}
    assert run()["pdx1_importer"] == {"written": 0, "rejected": 0}
    assert len(web.requests) == 1
    assert run("--pdx1-min-priority", "MONITOR")["pdx1_importer"] == {
        "written": 0,
        "rejected": 1,
        "rejected_by": {"freshness_anomaly": 1},
    }


SEARCH_URL = "https://secure.sos.state.or.us/orestar/gotoPublicTransactionDetail.do?tranId=4417392"
SEARCH_PAGE = '<html><body><form name="cneSearchForm"><p>Contributor/Payee Information</p></form></body></html>'
SEI_LANDING = "https://www.oregon.gov/ogec/Pages/sei-filings.aspx"
PDC_OLD = "https://www.pdc.wa.gov/browse/campaign-explorer"
PDC_NEW = "https://www.pdc.wa.gov/political-disclosure-reporting-data"
SHARED_A = "https://www.portland.gov/council/agenda?week=1"
SHARED_B = "https://www.portland.gov/council/agenda?week=2"
SHARED_PAGE = "<html><body><p>Council agendas are posted weekly.</p></body></html>"


def test_hollow_sources_are_skipped(tmp_path: Path) -> None:
    """The Kali run of 2026-11-01: search forms, landing pages, one page for many records."""
    web = Web()
    web.pages.update(
        {
            SEARCH_URL: (200, "text/html", SEARCH_PAGE.encode()),
            SHARED_A: (200, "text/html", SHARED_PAGE.encode()),
            SHARED_B: (200, "text/html", SHARED_PAGE.encode()),
            PDC_NEW: (200, "text/html", b"<html><body><p>Data</p></body></html>"),
        }
    )
    real_handler = web.handler

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == PDC_OLD.replace(
            "browse/campaign-explorer", "browse/old"
        ):
            web.requests.append(str(request.url))
            return httpx.Response(301, headers={"location": PDC_NEW})
        return real_handler(request)

    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec_search", url=SEARCH_URL),
            _record(record_id="rec_sei", url=SEI_LANDING),
            _record(
                record_id="rec_redirect",
                url=PDC_OLD.replace("browse/campaign-explorer", "browse/old"),
            ),
            _record(record_id="rec_shared_a", url=SHARED_A),
            _record(record_id="rec_shared_b", url=SHARED_B),
            _record(record_id="rec_ok"),
        ],
    )
    result = import_pdx1_signals(
        store,
        _allocator(),
        archive_dir=tmp_path / "a",
        transport=httpx.MockTransport(handler),
    )

    assert list(_by_record(result.packets)) == ["rec_ok"]
    assert result.skipped == {"hollow_source": 5}
    assert SEI_LANDING not in web.requests  # a known landing page is never fetched
    for record_id in (
        "rec_search",
        "rec_sei",
        "rec_redirect",
        "rec_shared_a",
        "rec_shared_b",
    ):
        assert any(error.startswith(record_id) for error in result.errors)


def test_landing_and_search_detection() -> None:
    assert pdx1_importer.is_landing_page(SEI_LANDING)
    assert pdx1_importer.is_landing_page(PDC_OLD + "/")
    assert not pdx1_importer.is_landing_page(SEI_URL)
    assert pdx1_importer.is_search_form(SEARCH_URL, SEARCH_PAGE)
    assert not pdx1_importer.is_search_form(SEARCH_URL, ORESTAR_PAGE)
    assert not pdx1_importer.is_search_form(PRESS_URL, SEARCH_PAGE)


def test_only_live_and_cache_records_are_imported(tmp_path: Path) -> None:
    """Fixture replays and pre-origin records are refused before any fetch."""
    web = Web()
    no_origin = _record(record_id="rec_old")
    del no_origin["origin"]
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec_live"),
            _record(
                record_id="rec_cache",
                origin="cache",
                url=SEI_URL,
                pattern="Statement of Economic Interest",
            ),
            _record(record_id="rec_fixture", origin="fixture"),
            no_origin,
            _record(record_id="rec_odd", origin="synthetic"),
        ],
    )
    result = import_pdx1_signals(
        store, _allocator(), archive_dir=tmp_path / "a", transport=web.transport
    )

    assert set(_by_record(result.packets)) == {"rec_live", "rec_cache"}
    assert result.skipped == {"not_live": 3}
    assert sorted(web.requests) == sorted([ORESTAR_URL, SEI_URL])
    assert (
        _by_record(result.packets)["rec_cache"]
        .source_artifacts[0]
        .metadata["pdx1_origin"]
        == "cache"
    )


def _no_origin(**overrides: Any) -> dict[str, Any]:
    """A store line as production wrote it at ffa5f58: no origin key at all."""
    record = _record(**overrides)
    del record["origin"]
    return record


RUN_ID = "pdx1_2026_1024_191904"  # _record's run_id


def _write_sidecar(
    path: Path, entries: list[tuple[str, str] | tuple[str, str, str] | str]
) -> Path:
    """Sidecar lines as pdx-1i scripts/backfill_origin.py writes them.

    An entry is (record_id, origin), (record_id, origin, run_id) or a raw line.
    """
    lines = [
        e
        if isinstance(e, str)
        else json.dumps(
            {
                "record_id": e[0],
                "run_id": e[2] if len(e) > 2 else RUN_ID,
                "origin": e[1],
                "rule": 2,
                "evidence": {"source": "ORESTAR"},
                "classified_at": "2026-11-24T12:00:00+00:00",
            }
        )
        for e in entries
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _meta(result: Any, record_id: str) -> dict[str, Any]:
    meta: dict[str, Any] = (
        _by_record(result.packets)[record_id].source_artifacts[0].metadata
    )
    return meta


def test_store_origin_beats_the_sidecar(tmp_path: Path) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec_live"),
            _record(record_id="rec_fixture", origin="fixture"),
        ],
    )
    sidecar = _write_sidecar(
        tmp_path / "o.jsonl", [("rec_live", "fixture"), ("rec_fixture", "live")]
    )
    result = import_pdx1_signals(
        store,
        _allocator(),
        archive_dir=tmp_path / "a",
        transport=web.transport,
        origin_sidecar=sidecar,
    )

    assert set(_by_record(result.packets)) == {"rec_live"}
    assert _meta(result, "rec_live")["pdx1_origin"] == "live"
    assert _meta(result, "rec_live")["pdx1_origin_from"] == "store"
    assert result.skipped == {"not_live": 1}
    assert result.sidecar_origins == {}


def test_sidecar_fills_a_missing_origin_and_keeps_each_origin_distinct(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _no_origin(record_id="rec_live"),
            _no_origin(
                record_id="rec_cache",
                url=SEI_URL,
                pattern="Statement of Economic Interest",
            ),
            _no_origin(record_id="rec_fixture", url=PRESS_URL),
            _no_origin(record_id="rec_unlisted", url=PRESS_URL),
        ],
    )
    sidecar = _write_sidecar(
        tmp_path / "o.jsonl",
        [
            ("rec_live", "live"),
            ("rec_cache", "cache"),
            ("rec_fixture", "fixture"),
            ("rec_not_in_store", "live"),
        ],
    )
    before = (store.read_bytes(), sidecar.read_bytes())
    with caplog.at_level("INFO", logger=pdx1_importer.__name__):
        result = import_pdx1_signals(
            store,
            _allocator(),
            archive_dir=tmp_path / "a",
            transport=web.transport,
            origin_sidecar=sidecar,
        )

    assert set(_by_record(result.packets)) == {"rec_live", "rec_cache"}
    assert _meta(result, "rec_live")["pdx1_origin"] == "live"
    assert _meta(result, "rec_cache")["pdx1_origin"] == "cache"
    assert _meta(result, "rec_cache")["pdx1_origin_from"] == "sidecar"
    # A filled fixture is refused exactly like a stored one, before any fetch.
    assert result.skipped == {"not_live": 2}
    assert sorted(web.requests) == sorted([ORESTAR_URL, SEI_URL])
    assert result.sidecar_origins == {"live": 1, "cache": 1, "fixture": 1}
    assert "origin from sidecar for 3 record(s)" in caplog.text
    # Read-only: neither file changes.
    assert (store.read_bytes(), sidecar.read_bytes()) == before


@pytest.mark.parametrize("sidecar_kind", ["unset", "missing", "unreadable"])
def test_without_a_usable_sidecar_the_import_is_unchanged(
    tmp_path: Path, sidecar_kind: str
) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl", [_record(record_id="rec_live"), _no_origin()]
    )
    sidecar: Path | None = {
        "unset": None,
        "missing": tmp_path / "absent.jsonl",
        # A directory fails to open with an OSError, as a mode-700 path would.
        "unreadable": tmp_path,
    }[sidecar_kind]
    result = import_pdx1_signals(
        store,
        _allocator(),
        archive_dir=tmp_path / "a",
        transport=web.transport,
        origin_sidecar=sidecar,
    )

    assert set(_by_record(result.packets)) == {"rec_live"}
    assert result.skipped == {"not_live": 1}
    assert result.sidecar_origins == {}
    assert result.errors == []


def test_conflicting_sidecar_origins_are_skipped_not_guessed(tmp_path: Path) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _no_origin(record_id="rec_conflict"),
            _no_origin(
                record_id="rec_repeat",
                url=SEI_URL,
                pattern="Statement of Economic Interest",
            ),
            # The store's own origin still wins over a conflict in the sidecar.
            _record(record_id="rec_stored", url=PRESS_URL, pattern="vote was close"),
        ],
    )
    sidecar = _write_sidecar(
        tmp_path / "o.jsonl",
        [
            ("rec_conflict", "live"),
            ("rec_conflict", "fixture"),
            ("rec_repeat", "live"),
            ("rec_repeat", "live"),
            ("rec_stored", "live"),
            ("rec_stored", "cache"),
            "not json",
            json.dumps({"record_id": "rec_x"}),
        ],
    )
    result = import_pdx1_signals(
        store,
        _allocator(),
        archive_dir=tmp_path / "a",
        transport=web.transport,
        origin_sidecar=sidecar,
    )

    assert set(_by_record(result.packets)) == {"rec_repeat", "rec_stored"}
    assert result.skipped == {"origin_conflict": 1}
    assert any("rec_conflict" in e and "conflicting" in e for e in result.errors)
    assert result.sidecar_origins == {"live": 1}
    assert ORESTAR_URL not in web.requests


def test_unknown_sidecar_origin_is_not_imported(tmp_path: Path) -> None:
    web = Web()
    store = _write_store(tmp_path / "s.jsonl", [_no_origin(record_id="rec_u")])
    sidecar = _write_sidecar(tmp_path / "o.jsonl", [("rec_u", "unknown")])
    result = import_pdx1_signals(
        store,
        _allocator(),
        archive_dir=tmp_path / "a",
        transport=web.transport,
        origin_sidecar=sidecar,
    )

    assert result.packets == []
    assert result.skipped == {"not_live": 1}
    assert result.sidecar_origins == {"unknown": 1}
    assert web.requests == []


def test_sidecar_run_id_must_match_the_records_own(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    web = Web()
    no_run = _no_origin(record_id="rec_no_run", url=SEI_URL)
    del no_run["run_id"]
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _no_origin(record_id="rec_match"),
            _no_origin(record_id="rec_other_run", url=SEI_URL),
            _no_origin(record_id="rec_two_runs", url=SEI_URL),
            no_run,
        ],
    )
    sidecar = _write_sidecar(
        tmp_path / "o.jsonl",
        [
            ("rec_match", "live"),
            ("rec_other_run", "live", "pdx1_2026_1023_060000"),
            # Same origin twice, but one line names another run: not trusted.
            ("rec_two_runs", "live"),
            ("rec_two_runs", "live", "pdx1_2026_1023_060000"),
            ("rec_no_run", "live"),
        ],
    )
    with caplog.at_level("INFO", logger=pdx1_importer.__name__):
        result = import_pdx1_signals(
            store,
            _allocator(),
            archive_dir=tmp_path / "a",
            transport=web.transport,
            origin_sidecar=sidecar,
        )

    assert set(_by_record(result.packets)) == {"rec_match"}
    assert result.skipped == {"origin_run_mismatch": 3}
    for record_id in ("rec_other_run", "rec_two_runs", "rec_no_run"):
        assert any(e.startswith(record_id) and "run_id" in e for e in result.errors), (
            record_id
        )
    assert result.sidecar_origins == {"live": 1}
    assert web.requests == [ORESTAR_URL]


def test_malformed_sidecar_lines_are_logged_by_number(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    bad = ["not json", json.dumps({"record_id": "rec_x", "origin": "live"})]
    entries: list[tuple[str, str] | tuple[str, str, str] | str] = [("rec_a", "live")]
    entries += [bad[i % 2] for i in range(25)]  # sidecar lines 2..26
    sidecar = _write_sidecar(tmp_path / "o.jsonl", entries)
    with caplog.at_level("WARNING", logger=pdx1_importer.__name__):
        loaded = pdx1_importer.load_origin_sidecar(sidecar)

    assert loaded.origins == {"rec_a": "live"}
    assert loaded.malformed_lines == tuple(range(2, 27))
    shown = ", ".join(str(n) for n in range(2, 22))
    assert f"25 malformed line(s) ignored in {sidecar}: line {shown}, ..." in (
        caplog.text
    )

    caplog.clear()
    few = _write_sidecar(tmp_path / "few.jsonl", [("rec_a", "live"), "nope"])
    with caplog.at_level("WARNING", logger=pdx1_importer.__name__):
        pdx1_importer.load_origin_sidecar(few)
    assert "1 malformed line(s) ignored" in caplog.text
    assert caplog.text.rstrip().endswith("line 2")


def test_a_non_utf8_sidecar_line_is_malformed_not_fatal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _no_origin(record_id="rec_a"),
            _no_origin(record_id="rec_bad", url=SEI_URL),
        ],
    )
    good = json.dumps({"record_id": "rec_a", "run_id": RUN_ID, "origin": "live"})
    # A stray byte inside an otherwise valid line, where the text would decode
    # with a replacement character and still parse as JSON.
    bad = (
        b'{"record_id": "rec_bad", "run_id": "' + RUN_ID.encode() + b'", '
        b'"origin": "live", "evidence": "\x95 caf\xe9"}'
    )
    sidecar = tmp_path / "o.jsonl"
    sidecar.write_bytes(good.encode() + b"\n" + bad + b"\n")
    with pytest.raises(UnicodeDecodeError):
        sidecar.read_text(encoding="utf-8")

    with caplog.at_level("WARNING", logger=pdx1_importer.__name__):
        result = import_pdx1_signals(
            store,
            _allocator(),
            archive_dir=tmp_path / "a",
            transport=web.transport,
            origin_sidecar=sidecar,
        )

    assert set(_by_record(result.packets)) == {"rec_a"}
    assert result.sidecar_origins == {"live": 1}
    assert result.skipped == {"not_live": 1}
    assert "1 malformed line(s) ignored" in caplog.text
    assert caplog.text.rstrip().endswith("line 2")
    assert web.requests == [ORESTAR_URL]


def test_non_utf8_store_lines_are_malformed_and_the_rest_imports(
    tmp_path: Path,
) -> None:
    web = Web()
    good = json.dumps(_record(record_id="rec_good")).encode()
    # Windows-1252 bytes (0x95 is a bullet) inside an otherwise valid line.
    bad = json.dumps(_record(record_id="rec_bad", pattern="BULLET")).encode()
    bad = bad.replace(b"BULLET", b"\x95 caf\xe9")
    lines = [good] + [bad] * 22 + [b"{not json"]
    store = tmp_path / "s.jsonl"
    store.write_bytes(b"\n".join(lines) + b"\n")
    with pytest.raises(UnicodeDecodeError):
        store.read_text(encoding="utf-8")

    result = import_pdx1_signals(
        store, _allocator(), archive_dir=tmp_path / "a", transport=web.transport
    )

    assert set(_by_record(result.packets)) == {"rec_good"}
    assert result.skipped == {"malformed": 23}
    shown = ", ".join(str(n) for n in range(2, 22))
    assert (
        f"store {store}: 22 line(s) not UTF-8, skipped as malformed: line {shown}, ..."
    ) in result.errors
    # A line that decodes but is not JSON is still reported on its own.
    assert any(e.startswith("line 24: not JSON") for e in result.errors)
    assert web.requests == [ORESTAR_URL]


def test_an_empty_store_origin_is_missing_and_the_sidecar_fills_it(
    tmp_path: Path,
) -> None:
    assert parse_record(json.dumps(_record(origin=""))).origin is None
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec_empty", origin=""),
            _record(record_id="rec_empty_fixture", origin="", url=SEI_URL),
            _record(record_id="rec_empty_unlisted", origin="", url=PRESS_URL),
        ],
    )
    sidecar = _write_sidecar(
        tmp_path / "o.jsonl",
        [("rec_empty", "live"), ("rec_empty_fixture", "fixture")],
    )
    result = import_pdx1_signals(
        store,
        _allocator(),
        archive_dir=tmp_path / "a",
        transport=web.transport,
        origin_sidecar=sidecar,
    )

    assert set(_by_record(result.packets)) == {"rec_empty"}
    assert _meta(result, "rec_empty")["pdx1_origin"] == "live"
    assert _meta(result, "rec_empty")["pdx1_origin_from"] == "sidecar"
    assert result.sidecar_origins == {"live": 1, "fixture": 1}
    assert result.skipped == {"not_live": 2}
    assert web.requests == [ORESTAR_URL]


def test_dry_run_counts_what_would_be_fetched_and_fetches_nothing(
    tmp_path: Path,
) -> None:
    web = Web()
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(record_id="rec_store_live", priority="ELEVATED"),
            _no_origin(record_id="rec_side_live"),
            _no_origin(record_id="rec_side_cache", priority="ELEVATED"),
            _no_origin(record_id="rec_side_fixture"),
            _no_origin(record_id="rec_monitor", priority="MONITOR"),
            _no_origin(record_id="rec_known"),
            _no_origin(record_id="rec_no_url", url=None, entity_ids=[]),
            _no_origin(
                record_id="rec_press",
                source_type="PORTLAND_PRESS",
                url=PRESS_URL,
            ),
        ],
    )
    sidecar = _write_sidecar(
        tmp_path / "o.jsonl",
        [
            ("rec_side_live", "live"),
            ("rec_side_cache", "cache"),
            ("rec_side_fixture", "fixture"),
            ("rec_monitor", "live"),
            ("rec_known", "live"),
            ("rec_no_url", "live"),
            ("rec_press", "live"),
        ],
    )
    known = pdx1_importer.lead_id_for(
        parse_record(json.dumps(_record(record_id="rec_known")))
    )

    def no_ids() -> str:
        raise AssertionError("a dry run allocates no source ids")

    result = import_pdx1_signals(
        store,
        no_ids,
        is_known=lambda lead_id: lead_id == known,
        archive_dir=tmp_path / "a",
        transport=web.transport,
        origin_sidecar=sidecar,
        dry_run=True,
    )

    assert web.requests == []
    assert not (tmp_path / "a").exists()
    assert result.packets == []
    assert result.would_fetch == {
        ("live", "ELEVATED"): 1,
        ("live", "STANDARD"): 2,
        ("cache", "ELEVATED"): 1,
    }
    assert result.would_fetch_from == {"store": 1, "sidecar": 3}
    assert result.skipped == {
        "not_live": 1,
        "below_priority": 1,
        "known": 1,
        "no_url": 1,
    }
    # Only records past the origin and priority screens are broken down.
    assert result.screened == {
        ("ORESTAR", "would_fetch"): 3,
        ("ORESTAR", "known"): 1,
        ("ORESTAR", "no_url"): 1,
        ("PORTLAND_PRESS", "would_fetch"): 1,
    }
    # The no-URL record's non-empty fields, as found: url and the empty
    # entity_ids are absent, and no URL is made from what is there.
    no_url = {name for (st, name) in result.no_url_fields if st == "ORESTAR"}
    assert "url" not in no_url and "entity_ids" not in no_url
    assert {"record_id", "run_id", "pattern", "signal_id"} <= no_url
    assert all(count == 1 for count in result.no_url_fields.values())


def test_cli_dry_run_prints_counts_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a dry run fetches nothing")

    monkeypatch.setattr(pdx1_importer, "fetch_and_seal_source", refuse)
    monkeypatch.setattr(mycroft_triage, "run_adapter", refuse)
    monkeypatch.setattr(mycroft_triage, "OllamaEnricher", refuse)

    def unreachable(*_args: Any, **_kwargs: Any) -> Any:
        raise psycopg.OperationalError("no ledger in this test")

    monkeypatch.setattr(psycopg, "connect", unreachable)
    store = _write_store(
        tmp_path / "s.jsonl",
        [_no_origin(priority="ELEVATED"), _record(record_id="rec_b")],
    )
    sidecar = _write_sidecar(tmp_path / "o.jsonl", [("rec_a", "live")])
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = mycroft_triage.main(
            [
                "--dry-run",
                "--pdx1-store",
                str(store),
                "--pdx1-origin-sidecar",
                str(sidecar),
                "--pdx1-min-priority",
                "STANDARD",
            ]
        )

    assert code == 0
    counts = json.loads(buffer.getvalue())["pdx1_importer_dry_run"]
    assert counts["would_fetch"] == 2
    assert counts["by_origin_and_priority"] == {"live": {"ELEVATED": 1, "STANDARD": 1}}
    assert counts["by_origin_from"] == {"sidecar": 1, "store": 1}
    assert counts["by_source"] == {"ORESTAR": {"would_fetch": 2}}
    assert counts["no_url_fields"] == {}
    assert counts["known_check"] is False
    assert counts["sidecar_origins"] == {"live": 1}


def test_cli_dry_run_needs_a_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PDX1_STORE_PATH", raising=False)
    with pytest.raises(SystemExit):
        mycroft_triage.main(["--dry-run"])


def test_cli_reads_the_sidecar_from_the_environment(
    tmp_path: Path, ledger_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mycroft_triage, "OllamaEnricher", _OfflineEnricher)
    monkeypatch.setattr(mycroft_triage, "run_adapter", lambda *_args: TriageReport())
    web = Web()
    real_seal = fetch_and_seal_source

    def offline_seal(*args: Any, **kwargs: Any) -> Any:
        return real_seal(*args, **{**kwargs, "transport": web.transport})

    monkeypatch.setattr(pdx1_importer, "fetch_and_seal_source", offline_seal)
    store = _write_store(tmp_path / "s.jsonl", [_no_origin(priority="ELEVATED")])

    def run() -> dict[str, Any]:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            assert (
                mycroft_triage.main(["--dsn", ledger_dsn, "--pdx1-store", str(store)])
                == 0
            )
        result: dict[str, Any] = json.loads(buffer.getvalue())
        return result

    monkeypatch.delenv("PDX1_ORIGIN_SIDECAR_PATH", raising=False)
    assert run()["pdx1_importer"] == {"written": 0, "rejected": 0}
    sidecar = _write_sidecar(tmp_path / "o.jsonl", [("rec_a", "live")])
    monkeypatch.setenv("PDX1_ORIGIN_SIDECAR_PATH", str(sidecar))
    assert run()["pdx1_importer"] == {"written": 1, "rejected": 0}
    assert web.requests == [ORESTAR_URL]


PDC_REPORT = (
    "https://my.pdc.wa.gov/public/registrations/campaign-finance-report/110401493"
)
PDC_ROW = "https://data.wa.gov/resource/kv7h-kjye.json?id=21807083&$select=id,amount"
PDC_ROW_BODY = b'[{"id":"21807083","amount":"96.62"}]'
PDC_MISSING = "https://data.wa.gov/resource/kv7h-kjye.json?id=1&$select=id,amount"


def test_evidence_url_is_sealed_and_url_is_kept(tmp_path: Path) -> None:
    web = Web()
    web.pages.update(
        {
            PDC_ROW: (200, "application/json", PDC_ROW_BODY),
            PDC_MISSING: (200, "application/json", b"[]"),
        }
    )
    store = _write_store(
        tmp_path / "s.jsonl",
        [
            _record(
                record_id="rec_pdc",
                source_type="WA_PDC",
                url=PDC_REPORT,
                evidence_url=PDC_ROW,
                pattern="x",
            ),
            _record(
                record_id="rec_gone",
                source_type="WA_PDC",
                url=PDC_REPORT,
                evidence_url=PDC_MISSING,
                pattern="x",
            ),
        ],
    )
    result = import_pdx1_signals(
        store, _allocator(), archive_dir=tmp_path / "a", transport=web.transport
    )

    leads = _by_record(result.packets)
    assert set(leads) == {"rec_pdc"}
    artifact = leads["rec_pdc"].source_artifacts[0]
    assert artifact.origin_url == PDC_ROW
    assert artifact.tier == "tier_1_primary"
    assert artifact.metadata["pdx1_url"] == PDC_REPORT
    assert PDC_REPORT not in web.requests
    assert result.skipped == {"hollow_source": 1}
    assert any(e.startswith("rec_gone") for e in result.errors)
