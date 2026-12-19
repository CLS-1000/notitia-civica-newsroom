"""Offline tests for Engine 5 (Finance and Markets)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from newsroom.harlan_eternity.custody import USER_AGENT, fetch_and_seal_source
from newsroom.penfield_desk.fleet import _finance_markets
from spec1_bridge.adapters.base_adapter import EvidenceTarget
from spec1_bridge.adapters.federal_civic import FederalCivicAdapter
from spec1_bridge.adapters.finance_markets import (
    CFTC_COT_URL,
    DEFAULT_COT_MARKETS,
    FDIC_FAILURES_URL,
    KIND_CFTC_COT,
    KIND_FDIC_FAILURE,
    KIND_SEC_8K,
    KIND_SEC_FORM4,
    KIND_TREASURY_DEBT,
    TREASURY_DEBT_URL,
    FinanceMarketsAdapter,
    WatchlistEntry,
    analyze_cftc_cot,
    analyze_form4_filings,
    analyze_treasury_debt,
    cftc_market_url,
    extract_sec_8k_signals,
    load_watchlist_jsonl,
    parse_fdic_failures,
    parse_form4_xml,
    sec_filing_url,
    sec_submissions_url,
)
from spec1_bridge.contracts import SourceArtifact


def test_analyze_treasury_debt_flags_large_jump() -> None:
    rows = [
        {
            "record_date": f"2026-10-{day:02d}",
            "tot_pub_debt_out_amt": str(35_000_000_000_000 + day * 1_000_000_000),
        }
        for day in range(1, 15)
    ]
    rows.append({"record_date": "2026-10-15", "tot_pub_debt_out_amt": "35200000000000"})
    signal = analyze_treasury_debt(rows)
    assert signal is not None
    assert signal["record_date"] == "2026-10-15"
    assert signal["delta_dollars"] > 150_000_000_000.0


def test_parse_fdic_failures_and_verify_evidence_bar(tmp_path: Path) -> None:
    adapter = FinanceMarketsAdapter(clock=lambda: datetime(2026, 10, 20, tzinfo=UTC))
    payload = {
        "data": [
            {
                "data": {
                    "CERT": "99999",
                    "NAME": "Example State Bank",
                    "CITY": "Portland",
                    "PSTALP": "OR",
                    "FAILDATE": "2026-10-10",
                    "ASSET": "500000",
                    "DEP": "450000",
                }
            }
        ]
    }
    rows = parse_fdic_failures(
        payload["data"], as_of=datetime(2026, 10, 20, tzinfo=UTC).date()
    )
    assert len(rows) == 1
    assert adapter.record_key(rows[0]) == "fdic:failure:99999:2026-10-10"

    blob = tmp_path / "fdic.json"
    blob.write_text(json.dumps(payload), encoding="utf-8")
    now = datetime(2026, 10, 20, tzinfo=UTC)
    artifact = SourceArtifact(
        source_id="S-500",
        tier="tier_1_primary",
        origin_url=FDIC_FAILURES_URL,
        sha256_hash="a" * 64,
        raw_payload_path=str(blob),
        captured_at=now,
        metadata={
            "kind": KIND_FDIC_FAILURE,
            "cert": "99999",
            "fail_date": "2026-10-10",
        },
    )
    assert adapter.verify_evidence_bar([artifact]) is True

    bad_host = SourceArtifact(
        source_id="S-501",
        tier="tier_1_primary",
        origin_url="https://example.com/fake.json",
        sha256_hash="a" * 64,
        raw_payload_path=str(blob),
        captured_at=now,
        metadata={
            "kind": KIND_FDIC_FAILURE,
            "cert": "99999",
            "fail_date": "2026-10-10",
        },
    )
    assert adapter.verify_evidence_bar([bad_host]) is False
    assert TREASURY_DEBT_URL.startswith("https://")
    assert KIND_TREASURY_DEBT == "treasury_debt_to_penny"


def test_load_watchlist_jsonl(tmp_path: Path) -> None:
    wl = tmp_path / "watchlist.jsonl"
    wl.write_text(
        '{"cik": "320193", "name": "Apple Inc.", "why_watched": "Supply chain"}\n'
        "\n"
        '{"cik": "0000789019", "name": "Microsoft Corp", "why_watched": "Cloud"}\n',
        encoding="utf-8",
    )
    entries = load_watchlist_jsonl(wl)
    assert entries == [
        WatchlistEntry("0000320193", "Apple Inc.", "Supply chain"),
        WatchlistEntry("0000789019", "Microsoft Corp", "Cloud"),
    ]

    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"cik": "123"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="cik and name are required"):
        load_watchlist_jsonl(bad)


def test_sec_8k_material_items_and_evidence_bar(tmp_path: Path) -> None:
    entry = WatchlistEntry("0000320193", "Example Corp", "Debt covenants")
    payload = {
        "name": "Example Corp",
        "filings": {
            "recent": {
                "form": ["8-K", "8-K", "10-Q"],
                "filingDate": ["2026-10-15", "2026-10-12", "2026-10-10"],
                "accessionNumber": [
                    "0000320193-26-000010",
                    "0000320193-26-000009",
                    "0000320193-26-000008",
                ],
                "items": [["5.02", "9.01"], ["7.01"], []],
                "primaryDocument": ["d8k1.htm", "d8k2.htm", "d10q.htm"],
            }
        },
    }
    signals = extract_sec_8k_signals(
        payload, entry, as_of=datetime(2026, 10, 20, tzinfo=UTC).date()
    )
    assert len(signals) == 1
    assert signals[0]["items"] == ["5.02"]
    assert signals[0]["accession_number"] == "0000320193-26-000010"

    blob = tmp_path / "sub.json"
    blob.write_text(json.dumps(payload), encoding="utf-8")
    adapter = FinanceMarketsAdapter()
    artifact = SourceArtifact(
        source_id="S-800",
        tier="tier_1_primary",
        origin_url=sec_submissions_url(entry.cik),
        sha256_hash="b" * 64,
        raw_payload_path=str(blob),
        captured_at=datetime(2026, 10, 20, tzinfo=UTC),
        metadata={
            "kind": KIND_SEC_8K,
            "cik": entry.cik,
            "accession_number": "0000320193-26-000010",
        },
    )
    assert adapter.verify_evidence_bar([artifact]) is True


def test_sec_form4_baseline_and_insider_redaction(tmp_path: Path) -> None:
    xml_template = """<?xml version="1.0"?>
<ownershipDocument>
  <reportingOwner>
    <reportingOwnerId>
      <rptOwnerName>Jane Private Executive</rptOwnerName>
    </reportingOwnerId>
    <reportingOwnerRelationship>
      <isDirector>0</isDirector>
      <isOfficer>1</isOfficer>
      <isTenPercentOwner>0</isTenPercentOwner>
      <officerTitle>Chief Financial Officer</officerTitle>
    </reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>
    <nonDerivativeTransaction>
      <transactionCoding><transactionCode>S</transactionCode></transactionCoding>
      <transactionAmounts>
        <transactionShares><value>{shares}</value></transactionShares>
        <transactionPricePerShare><value>100</value></transactionPricePerShare>
      </transactionAmounts>
    </nonDerivativeTransaction>
  </nonDerivativeTable>
</ownershipDocument>"""

    entry = WatchlistEntry("0000320193", "Example Corp", "Watch")
    parsed_big = parse_form4_xml(xml_template.format(shares=50000))
    assert parsed_big is not None
    assert parsed_big["insider_name"] == "Jane Private Executive"
    assert parsed_big["insider_role"] == "an officer"

    filings = [
        {
            "insider_name": "Jane Private Executive",
            "insider_role": "an officer",
            "officer_title": "Chief Financial Officer",
            "transaction_codes": ["S"],
            "shares": 1000.0 + i * 100.0,
            "total_dollars": 100_000.0 + i * 10_000.0,
            "accession_number": f"0000320193-26-00000{i}",
            "filing_date": f"2026-09-0{i + 1}",
            "url": sec_filing_url(entry.cik, f"0000320193-26-00000{i}", "f4.xml"),
        }
        for i in range(4)
    ]
    filings.append(
        {
            **parsed_big,
            "accession_number": "0000320193-26-000099",
            "filing_date": "2026-10-15",
            "url": sec_filing_url(
                entry.cik, "0000320193-26-000099", "xslF345X05/f4.xml"
            ),
        }
    )
    assert filings[-1]["url"].endswith("/f4.xml")

    signals = analyze_form4_filings(
        filings, entry, as_of=datetime(2026, 10, 20, tzinfo=UTC).date()
    )
    assert len(signals) == 1
    sig = signals[0]

    adapter = FinanceMarketsAdapter()
    q, reason = adapter.public_interest_for(sig)
    prompt = adapter.build_paste_ready_prompt(sig, [])
    receipt = adapter.receipt_details(sig)

    for public_text in (q, reason, prompt):
        assert "Jane Private Executive" not in public_text
        assert "Chief Financial Officer" not in public_text
        assert "an officer" in public_text
        assert "Example Corp" in public_text

    assert "insider_name" not in receipt
    assert receipt["editor_only"]["insider_name"] == "Jane Private Executive"
    assert receipt["editor_only"]["officer_title"] == "Chief Financial Officer"

    blob = tmp_path / "f4.xml"
    blob.write_text(xml_template.format(shares=50000), encoding="utf-8")
    artifact = SourceArtifact(
        source_id="S-400",
        tier="tier_1_primary",
        origin_url=sig["url"],
        sha256_hash="c" * 64,
        raw_payload_path=str(blob),
        captured_at=datetime(2026, 10, 20, tzinfo=UTC),
        metadata={
            "kind": KIND_SEC_FORM4,
            "cik": entry.cik,
            "accession_number": sig["accession_number"],
        },
    )
    assert adapter.verify_evidence_bar([artifact]) is True


def test_cftc_cot_threshold_math_and_evidence_bar(tmp_path: Path) -> None:
    assert "UST 10Y NOTE - CHICAGO BOARD OF TRADE" in DEFAULT_COT_MARKETS
    assert "WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE" in DEFAULT_COT_MARKETS

    rows = [
        {
            "report_date_as_yyyy_mm_dd": f"2026-07-{day:02d}T00:00:00.000",
            "noncomm_positions_long_all": str(100_000 + i * 500 + (i % 3) * 300),
            "noncomm_positions_short_all": "80000",
            "comm_positions_long_all": "200000",
            "comm_positions_short_all": "210000",
        }
        for i, day in enumerate(range(1, 13))
    ]
    rows.append(
        {
            "report_date_as_yyyy_mm_dd": "2026-10-13T00:00:00.000",
            "noncomm_positions_long_all": "180000",
            "noncomm_positions_short_all": "80000",
            "comm_positions_long_all": "200000",
            "comm_positions_short_all": "210000",
        }
    )
    market = "GOLD - COMMODITY EXCHANGE INC."
    signal = analyze_cftc_cot(rows, market)
    assert signal is not None
    assert signal["kind"] == KIND_CFTC_COT
    assert signal["trader_category"] == "noncommercial"
    assert signal["sigma"] >= 3.0

    blob = tmp_path / "cot.json"
    blob.write_text(json.dumps(rows), encoding="utf-8")
    adapter = FinanceMarketsAdapter()
    artifact = SourceArtifact(
        source_id="S-600",
        tier="tier_1_primary",
        origin_url=cftc_market_url(market),
        sha256_hash="d" * 64,
        raw_payload_path=str(blob),
        captured_at=datetime(2026, 10, 20, tzinfo=UTC),
        metadata={"kind": KIND_CFTC_COT, "market": market, "report_date": "2026-10-13"},
    )
    assert adapter.verify_evidence_bar([artifact]) is True
    assert CFTC_COT_URL.endswith("/6dca-aqww.json")


def test_skip_notes_and_headers_scoping(tmp_path: Path) -> None:
    no_ua = _finance_markets({})
    assert no_ua.skip_notes() == ["SEC skipped: SEC_USER_AGENT not set"]
    assert all(not req.name.startswith("sec:") for req in no_ua.poll_requests())

    no_wl = _finance_markets(
        {"SEC_USER_AGENT": "NotitiaCivica/1.0 contact@example.org"}
    )
    assert no_wl.skip_notes() == ["SEC skipped: no FINANCE_WATCHLIST_PATH"]
    assert all(not req.name.startswith("sec:") for req in no_wl.poll_requests())

    bad_cot = FinanceMarketsAdapter(cot_markets=("NO_SUCH_MARKET",))
    bad_cot.assemble_records({"cot:NO_SUCH_MARKET": []})
    assert "COT: no rows for NO_SUCH_MARKET" in bad_cot.skip_notes()

    wl = tmp_path / "wl.jsonl"
    wl.write_text(
        '{"cik": "320193", "name": "Apple", "why_watched": "Test"}\n', encoding="utf-8"
    )
    full = _finance_markets(
        {
            "SEC_USER_AGENT": "NotitiaCivica/1.0 contact@example.org",
            "FINANCE_WATCHLIST_PATH": str(wl),
            "COT_MARKETS": "GOLD - COMMODITY EXCHANGE INC.",
        }
    )
    assert full.skip_notes() == []
    assert full.seal_headers_for(
        "https://data.sec.gov/submissions/CIK0000320193.json"
    ) == {"User-Agent": "NotitiaCivica/1.0 contact@example.org"}
    assert full.seal_headers_for(FDIC_FAILURES_URL) == {}

    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(200, json={"ok": True})

    transport = httpx.MockTransport(handler)
    rec_default = fetch_and_seal_source(
        "https://banks.data.fdic.gov/api/failures",
        "S-700",
        "tier_1_primary",
        archive_dir=tmp_path / "arch1",
        transport=transport,
    )
    assert seen_headers[-1].get("user-agent") == USER_AGENT
    assert "contact@example.org" not in json.dumps(rec_default)

    rec_sec = fetch_and_seal_source(
        "https://data.sec.gov/submissions/CIK0000320193.json",
        "S-701",
        "tier_1_primary",
        archive_dir=tmp_path / "arch2",
        transport=transport,
        headers=full.seal_headers_for(
            "https://data.sec.gov/submissions/CIK0000320193.json"
        ),
    )
    assert seen_headers[-1].get("user-agent") == "NotitiaCivica/1.0 contact@example.org"
    assert "contact@example.org" not in json.dumps(rec_sec)

    fed = FederalCivicAdapter(
        api_key="secret-congress-key",
        transport=transport,
        archive_dir=tmp_path / "arch_fed",
        spool_path=tmp_path / "spool_fed.db",
    )
    assert fed.seal_headers_for("https://api.congress.gov/v3/bill") == {}
    fed._seal(
        EvidenceTarget(
            url="https://api.congress.gov/v3/bill", tier="tier_1_primary", kind="bill"
        ),
        lambda: "S-702",
    )
    assert "x-api-key" not in {k.lower() for k in seen_headers[-1]}
