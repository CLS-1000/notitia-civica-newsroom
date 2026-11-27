"""Finance and Markets (Engine 5): Treasury debt jumps and FDIC bank failures.

Signals:

- Treasury Debt-to-the-Penny daily change >= $150B (or >= 3.0 sigma above the
  trailing 30-day daily change baseline).
- FDIC BankFind insured-institution failure recorded within the 30-day lookback.

Sources (keyless, official public records):

- U.S. Treasury Fiscal Data API (`api.fiscaldata.treasury.gov`)
- FDIC BankFind API (`banks.data.fdic.gov`)
"""

from __future__ import annotations

import itertools
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import fmean, pstdev
from typing import Any, Final

from spec1_bridge.adapters.base_adapter import (
    BaseAdapter,
    EvidenceTarget,
    PollRequest,
    clamp_score,
    host_of,
    read_artifact_text,
    render_prompt,
)
from spec1_bridge.contracts import SourceArtifact

TREASURY_DEBT_URL: Final = (
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/"
    "v2/accounting/od/debt_to_penny?sort=-record_date&page[size]=30"
)
FDIC_FAILURES_URL: Final = (
    "https://banks.data.fdic.gov/api/failures"
    "?sort_by=FAILDATE&sort_order=DESC&limit=10"
)

TREASURY_HOST: Final = "api.fiscaldata.treasury.gov"
FDIC_HOST: Final = "banks.data.fdic.gov"

KIND_TREASURY_DEBT: Final = "treasury_debt_to_penny"
KIND_FDIC_FAILURE: Final = "fdic_bank_failure"

DEBT_SURGE_DOLLARS: Final = 150_000_000_000.0
SIGMA_THRESHOLD: Final = 3.0
MIN_BASELINE_DAYS: Final = 10
LOOKBACK_DAYS: Final = 30

DEBT_BASE_SCORE: Final = 55.0
FDIC_BASE_SCORE: Final = 75.0


def _float(value: Any) -> float | None:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _parse_date(value: Any) -> date | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def analyze_treasury_debt(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return a signal dict if the latest Treasury debt delta is >= $150B or 3 sigma."""
    points: list[tuple[date, float]] = []
    for row in rows:
        rec_date = _parse_date(row.get("record_date"))
        total = _float(row.get("tot_pub_debt_out_amt"))
        if rec_date is not None and total is not None:
            points.append((rec_date, total))

    if len(points) < 2:
        return None
    points.sort(key=lambda item: item[0])
    deltas = [
        (curr_date, curr_val - prev_val, curr_val)
        for (prev_date, prev_val), (curr_date, curr_val) in itertools.pairwise(points)
        if curr_date > prev_date
    ]
    if not deltas:
        return None

    latest_date, latest_delta, latest_total = deltas[-1]
    prior = [abs(delta) for _, delta, _ in deltas[:-1]]
    sigma = 0.0
    if len(prior) >= MIN_BASELINE_DAYS:
        mean = fmean(prior)
        std = pstdev(prior)
        if std > 0:
            sigma = (abs(latest_delta) - mean) / std

    if abs(latest_delta) < DEBT_SURGE_DOLLARS and sigma < SIGMA_THRESHOLD:
        return None

    return {
        "kind": KIND_TREASURY_DEBT,
        "record_date": latest_date.isoformat(),
        "delta_dollars": latest_delta,
        "total_debt_dollars": latest_total,
        "sigma": round(sigma, 2),
        "baseline_days": len(prior),
        "url": TREASURY_DEBT_URL,
    }


def parse_fdic_failures(
    rows: list[dict[str, Any]], as_of: date, lookback_days: int = LOOKBACK_DAYS
) -> list[dict[str, Any]]:
    """Extract FDIC bank failure rows within lookback_days of as_of."""
    cutoff = as_of - timedelta(days=lookback_days)
    signals: list[dict[str, Any]] = []
    for row in rows:
        data = row.get("data") if isinstance(row.get("data"), dict) else row
        if not isinstance(data, dict):
            continue
        fail_date = _parse_date(data.get("FAILDATE"))
        cert = str(data.get("CERT") or "").strip()
        name = str(data.get("NAME") or "").strip()
        if fail_date is None or fail_date < cutoff or not cert or not name:
            continue
        signals.append(
            {
                "kind": KIND_FDIC_FAILURE,
                "cert": cert,
                "name": name,
                "city": str(data.get("CITY") or "").strip(),
                "state": str(data.get("PSTALP") or data.get("ST") or "").strip(),
                "fail_date": fail_date.isoformat(),
                "assets_thousands": _float(data.get("ASSET")),
                "deposits_thousands": _float(data.get("DEP")),
                "url": FDIC_FAILURES_URL,
            }
        )
    return signals


class FinanceMarketsAdapter(BaseAdapter):
    adapter_name = "finance_markets"
    subject_domain = "financial_markets"

    def poll_requests(self) -> list[PollRequest]:
        return [
            PollRequest(KIND_TREASURY_DEBT, TREASURY_DEBT_URL),
            PollRequest(KIND_FDIC_FAILURE, FDIC_FAILURES_URL),
        ]

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        rows = payload.get("data", [])
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def assemble_records(
        self, items: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        debt_signal = analyze_treasury_debt(items.get(KIND_TREASURY_DEBT, []))
        if debt_signal is not None:
            records.append(debt_signal)
        as_of = self._clock().astimezone(UTC).date()
        records.extend(
            parse_fdic_failures(items.get(KIND_FDIC_FAILURE, []), as_of=as_of)
        )
        return records

    def enrich_record(self, raw_record: dict[str, Any]) -> dict[str, Any]:
        return dict(raw_record)

    def record_key(self, raw_record: dict[str, Any]) -> str:
        kind = raw_record.get("kind")
        if kind == KIND_TREASURY_DEBT:
            return f"treasury:debt:{raw_record['record_date']}"
        if kind == KIND_FDIC_FAILURE:
            return f"fdic:failure:{raw_record['cert']}:{raw_record['fail_date']}"
        raise ValueError(f"unknown finance_markets record kind: {kind!r}")

    def record_timestamp(self, raw_record: dict[str, Any]) -> datetime:
        stamp = raw_record.get("record_date") or raw_record.get("fail_date")
        parsed = _parse_date(stamp)
        if parsed is None:
            raise ValueError(f"missing or invalid date in finance record: {stamp!r}")
        return datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)

    def compute_signal_score(self, raw_record: dict[str, Any]) -> float:
        kind = raw_record.get("kind")
        if kind == KIND_TREASURY_DEBT:
            sigma = float(raw_record.get("sigma") or 0.0)
            return clamp_score(DEBT_BASE_SCORE + max(0.0, sigma) * 5.0)
        if kind == KIND_FDIC_FAILURE:
            return FDIC_BASE_SCORE
        return 0.0

    def evidence_targets(self, raw_record: dict[str, Any]) -> list[EvidenceTarget]:
        kind = raw_record.get("kind")
        if kind == KIND_TREASURY_DEBT:
            return [
                EvidenceTarget(
                    url=TREASURY_DEBT_URL,
                    tier="tier_1_primary",
                    kind=KIND_TREASURY_DEBT,
                    metadata={"record_date": str(raw_record["record_date"])},
                )
            ]
        if kind == KIND_FDIC_FAILURE:
            return [
                EvidenceTarget(
                    url=FDIC_FAILURES_URL,
                    tier="tier_1_primary",
                    kind=KIND_FDIC_FAILURE,
                    metadata={
                        "cert": str(raw_record["cert"]),
                        "fail_date": str(raw_record["fail_date"]),
                    },
                )
            ]
        raise ValueError(f"unknown finance_markets record kind: {kind!r}")

    def verify_evidence_bar(self, artifacts: list[SourceArtifact]) -> bool:
        if len(artifacts) != 1:
            return False
        [artifact] = artifacts
        if artifact.tier != "tier_1_primary":
            return False
        try:
            raw = Path(artifact.raw_payload_path).read_bytes()
        except OSError:
            return False
        text = read_artifact_text(raw, "application/json")
        if text is None:
            return False
        try:
            payload = json.loads(text)
        except ValueError:
            return False
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return False

        kind = artifact.metadata.get("kind")
        host = host_of(artifact.origin_url)
        if kind == KIND_TREASURY_DEBT and host == TREASURY_HOST:
            signal = analyze_treasury_debt([r for r in rows if isinstance(r, dict)])
            return (
                signal is not None
                and signal["record_date"] == artifact.metadata.get("record_date")
            )
        if kind == KIND_FDIC_FAILURE and host == FDIC_HOST:
            cert = artifact.metadata.get("cert")
            fail_date = artifact.metadata.get("fail_date")
            for row in rows:
                data = (
                    row.get("data")
                    if isinstance(row, dict) and isinstance(row.get("data"), dict)
                    else row
                )
                if not isinstance(data, dict):
                    continue
                parsed_date = _parse_date(data.get("FAILDATE"))
                if (
                    str(data.get("CERT") or "").strip() == cert
                    and parsed_date is not None
                    and parsed_date.isoformat() == fail_date
                ):
                    return True
        return False

    def public_interest_for(self, record: dict[str, Any]) -> tuple[str, str]:
        return (
            self.default_public_question(record),
            self.default_public_interest_reason(record),
        )

    def default_public_question(self, record: dict[str, Any]) -> str:
        if record.get("kind") == KIND_FDIC_FAILURE:
            return (
                f"What led to the failure of {record['name']}, and what is the "
                "reported impact on depositors and regional credit?"
            )
        return (
            f"What drove the {record['record_date']} change in U.S. public debt "
            "reported by the Treasury?"
        )

    def default_public_interest_reason(self, record: dict[str, Any]) -> str:
        if record.get("kind") == KIND_FDIC_FAILURE:
            location = ", ".join(
                part for part in (record.get("city"), record.get("state")) if part
            )
            place = f" ({location})" if location else ""
            return (
                f"FDIC BankFind records show {record['name']}{place} failed on "
                f"{record['fail_date']} (CERT {record['cert']})."
            )
        delta_b = float(record["delta_dollars"]) / 1_000_000_000.0
        return (
            f"U.S. Treasury Fiscal Data records a {delta_b:+,.1f} billion "
            f"one-day change in total public debt outstanding on {record['record_date']}."
        )

    def receipt_details(self, record: dict[str, Any]) -> dict[str, Any]:
        return {"detector": self.adapter_name, **record}

    def build_paste_ready_prompt(
        self, record: dict[str, Any], artifacts: list[SourceArtifact]
    ) -> str:
        if record.get("kind") == KIND_FDIC_FAILURE:
            facts: dict[str, Any] = {
                "Institution": f"{record['name']} (CERT {record['cert']})",
                "Failure date": record["fail_date"],
                "Location": f"{record.get('city', '')}, {record.get('state', '')}".strip(
                    ", "
                ),
            }
            instruction = (
                "Summarize the documented FDIC failure record strictly from the "
                "sealed source without speculating on causes not in the record."
            )
        else:
            facts = {
                "Record date": record["record_date"],
                "Daily change (USD)": f"{float(record['delta_dollars']):+,.0f}",
                "Total debt (USD)": f"{float(record['total_debt_dollars']):,.0f}",
                "Baseline sigma": record.get("sigma", 0.0),
            }
            instruction = (
                "Summarize the Treasury Debt-to-the-Penny movement strictly from "
                "the sealed fiscal record."
            )
        return render_prompt(
            adapter_name=self.adapter_name,
            subject_domain=self.subject_domain,
            question=self.default_public_question(record),
            facts=facts,
            artifacts=artifacts,
            instruction=instruction,
        )
