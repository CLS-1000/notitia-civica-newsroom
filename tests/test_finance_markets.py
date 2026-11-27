from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from spec1_bridge.adapters.finance_markets import (
    FDIC_FAILURES_URL,
    KIND_FDIC_FAILURE,
    KIND_TREASURY_DEBT,
    TREASURY_DEBT_URL,
    FinanceMarketsAdapter,
    analyze_treasury_debt,
    parse_fdic_failures,
)
from spec1_bridge.contracts import SourceArtifact


def test_analyze_treasury_debt_flags_large_jump() -> None:
    rows = [
        {"record_date": f"2026-10-{day:02d}", "tot_pub_debt_out_amt": str(35_000_000_000_000 + day * 1_000_000_000)}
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
    rows = parse_fdic_failures(payload["data"], as_of=datetime(2026, 10, 20, tzinfo=UTC).date())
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
        metadata={"kind": KIND_FDIC_FAILURE, "cert": "99999", "fail_date": "2026-10-10"},
    )
    assert adapter.verify_evidence_bar([artifact]) is True

    bad_host = SourceArtifact(
        source_id="S-501",
        tier="tier_1_primary",
        origin_url="https://example.com/fake.json",
        sha256_hash="a" * 64,
        raw_payload_path=str(blob),
        captured_at=now,
        metadata={"kind": KIND_FDIC_FAILURE, "cert": "99999", "fail_date": "2026-10-10"},
    )
    assert adapter.verify_evidence_bar([bad_host]) is False
    assert TREASURY_DEBT_URL.startswith("https://")
    assert KIND_TREASURY_DEBT == "treasury_debt_to_penny"
