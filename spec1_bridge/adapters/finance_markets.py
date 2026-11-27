"""Finance and Markets (Engine 5): Treasury debt, FDIC failures, SEC EDGAR, CFTC COT.

Signals:

- Treasury Debt-to-the-Penny daily change >= $150B (or >= 3.0 sigma above the
  trailing 30-day daily change baseline).
- FDIC BankFind insured-institution failure recorded within the 30-day lookback.
- SEC EDGAR (optional, requires SEC_USER_AGENT and FINANCE_WATCHLIST_PATH):
  - Form 8-K filings with material-event items (1.03, 2.06, 4.02, 5.02).
  - Form 4 insider transactions >= $250,000 (and >= 3.0 sigma above the
    company's trailing Form 4 baseline when >= 3 prior filings are available).
    Insider names stay in receipt_details["editor_only"]; public text names only
    the company and role ("an officer", "a director", "a 10% owner").
- CFTC Commitments of Traders (keyless, Legacy Futures Only dataset 6dca-aqww):
  - Weekly net-position change >= 3.0 sigma above the market's trailing baseline.

Sources (official public records):

- U.S. Treasury Fiscal Data API (`api.fiscaldata.treasury.gov`)
- FDIC BankFind API (`banks.data.fdic.gov`)
- SEC EDGAR Submissions & Archives (`data.sec.gov`, `www.sec.gov`)
- CFTC Public Reporting Environment (`publicreporting.cftc.gov`, dataset `6dca-aqww`)
"""

from __future__ import annotations

import itertools
import json
import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import fmean, pstdev
from typing import Any, Final
from urllib.parse import urlencode
from xml.etree import ElementTree

from spec1_bridge.adapters.base_adapter import (
    BaseAdapter,
    EvidenceTarget,
    PollError,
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
SEC_SUBMISSIONS_BASE: Final = "https://data.sec.gov/submissions"
SEC_ARCHIVES_BASE: Final = "https://www.sec.gov/Archives/edgar/data"
CFTC_COT_URL: Final = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"

TREASURY_HOST: Final = "api.fiscaldata.treasury.gov"
FDIC_HOST: Final = "banks.data.fdic.gov"
SEC_SUBMISSIONS_HOST: Final = "data.sec.gov"
SEC_ARCHIVES_HOST: Final = "www.sec.gov"
CFTC_HOST: Final = "publicreporting.cftc.gov"

KIND_TREASURY_DEBT: Final = "treasury_debt_to_penny"
KIND_FDIC_FAILURE: Final = "fdic_bank_failure"
KIND_SEC_8K: Final = "sec_8k_material_event"
KIND_SEC_FORM4: Final = "sec_form4_insider"
KIND_CFTC_COT: Final = "cftc_cot_positioning"

DEBT_SURGE_DOLLARS: Final = 150_000_000_000.0
SIGMA_THRESHOLD: Final = 3.0
MIN_BASELINE_DAYS: Final = 10
MIN_BASELINE_WEEKS: Final = 10
MIN_BASELINE_FORM4: Final = 3
LOOKBACK_DAYS: Final = 30

FORM4_MIN_DOLLARS: Final = 250_000.0
SEC_MIN_INTERVAL_SECONDS: Final = 0.2
SEC_8K_MATERIAL_ITEMS: Final = frozenset({"1.03", "2.06", "4.02", "5.02"})

DEFAULT_COT_MARKETS: Final[tuple[str, ...]] = (
    "UST 10Y NOTE - CHICAGO BOARD OF TRADE",
    "WTI-PHYSICAL - NEW YORK MERCANTILE EXCHANGE",
    "GOLD - COMMODITY EXCHANGE INC.",
    "E-MINI S&P 500 - CHICAGO MERCANTILE EXCHANGE",
)

DEBT_BASE_SCORE: Final = 55.0
FDIC_BASE_SCORE: Final = 75.0
SEC_8K_BASE_SCORE: Final = 70.0
SEC_FORM4_BASE_SCORE: Final = 60.0
COT_BASE_SCORE: Final = 55.0


@dataclass(frozen=True, slots=True)
class WatchlistEntry:
    """One company on the optional SEC EDGAR watchlist."""

    cik: str
    name: str
    why_watched: str


def normalize_cik(raw: str | int) -> str:
    """Return a 10-digit zero-padded CIK string."""
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    if not digits:
        raise ValueError(f"invalid CIK: {raw!r}")
    return digits.zfill(10)


def load_watchlist_jsonl(path: Path) -> list[WatchlistEntry]:
    """Load SEC watchlist entries (cik, name, why_watched) from a JSONL file."""
    entries: list[WatchlistEntry] = []
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError as error:
            raise ValueError(f"{path}:{lineno}: invalid JSON: {error}") from error
        if not isinstance(row, dict):
            raise TypeError(f"{path}:{lineno}: expected JSON object")
        cik_raw = row.get("cik")
        name = str(row.get("name") or "").strip()
        why_watched = str(row.get("why_watched") or "").strip()
        if not cik_raw or not name:
            raise ValueError(f"{path}:{lineno}: cik and name are required")
        entries.append(
            WatchlistEntry(
                cik=normalize_cik(cik_raw),
                name=name,
                why_watched=why_watched,
            )
        )
    return entries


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
    if "T" in text:
        text = text.split("T", 1)[0]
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


def sec_submissions_url(cik: str) -> str:
    return f"{SEC_SUBMISSIONS_BASE}/CIK{normalize_cik(cik)}.json"


def sec_filing_url(cik: str, accession_number: str, primary_document: str) -> str:
    archive_cik = str(int(normalize_cik(cik)))
    acc_no_dashes = accession_number.replace("-", "")
    doc = primary_document.lstrip("/")
    if doc.startswith("xsl") and "/" in doc:
        doc = doc.split("/", 1)[1]
    return f"{SEC_ARCHIVES_BASE}/{archive_cik}/{acc_no_dashes}/{doc}"


def _parse_items(raw_items: Any) -> list[str]:
    if isinstance(raw_items, list):
        return [str(item).strip() for item in raw_items if str(item).strip()]
    if isinstance(raw_items, str):
        return [part.strip() for part in raw_items.split(",") if part.strip()]
    return []


def extract_sec_8k_signals(
    payload: dict[str, Any],
    entry: WatchlistEntry,
    *,
    as_of: date,
    lookback_days: int = LOOKBACK_DAYS,
) -> list[dict[str, Any]]:
    """Return 8-K signals containing material-event items within lookback_days."""
    recent = payload.get("filings", {}).get("recent", {})
    if not isinstance(recent, dict):
        return []
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accessions = recent.get("accessionNumber") or []
    items_col = recent.get("items") or []
    docs = recent.get("primaryDocument") or []

    cutoff = as_of - timedelta(days=lookback_days)
    company_name = str(payload.get("name") or entry.name).strip()
    sub_url = sec_submissions_url(entry.cik)
    signals: list[dict[str, Any]] = []

    for form, filing_date_raw, acc, raw_items, doc in zip(
        forms, dates, accessions, items_col, docs, strict=False
    ):
        if form not in ("8-K", "8-K/A"):
            continue
        filing_date = _parse_date(filing_date_raw)
        if filing_date is None or filing_date < cutoff:
            continue
        parsed_items = _parse_items(raw_items)
        matched = [item for item in parsed_items if item in SEC_8K_MATERIAL_ITEMS]
        if not matched:
            continue
        signals.append(
            {
                "kind": KIND_SEC_8K,
                "cik": entry.cik,
                "company_name": company_name,
                "why_watched": entry.why_watched,
                "form": str(form),
                "accession_number": str(acc),
                "filing_date": filing_date.isoformat(),
                "items": matched,
                "primary_document": str(doc),
                "url": sub_url,
            }
        )
    return signals


def _xml_text(element: ElementTree.Element | None, path: str) -> str:
    if element is None:
        return ""
    found = element.find(path)
    return (found.text or "").strip() if found is not None else ""


def _role_phrase(is_officer: bool, is_director: bool, is_ten_pct: bool) -> str:
    if is_officer:
        return "an officer"
    if is_director:
        return "a director"
    if is_ten_pct:
        return "a 10% owner"
    return "an insider"


def parse_form4_xml(xml_text: str) -> dict[str, Any] | None:
    """Parse key insider role and largest non-derivative transaction from Form 4 XML."""
    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return None

    owner = root.find("reportingOwner")
    insider_name = _xml_text(owner, "reportingOwnerId/rptOwnerName")
    rel = owner.find("reportingOwnerRelationship") if owner is not None else None
    is_officer = _xml_text(rel, "isOfficer").lower() in ("1", "true")
    is_director = _xml_text(rel, "isDirector").lower() in ("1", "true")
    is_ten_pct = _xml_text(rel, "isTenPercentOwner").lower() in ("1", "true")
    officer_title = _xml_text(rel, "officerTitle")

    total_dollars = 0.0
    total_shares = 0.0
    tx_codes: list[str] = []
    for tx in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = _xml_text(tx, "transactionCoding/transactionCode").upper()
        shares = _float(_xml_text(tx, "transactionAmounts/transactionShares/value")) or 0.0
        price = _float(
            _xml_text(tx, "transactionAmounts/transactionPricePerShare/value")
        )
        if shares <= 0 or price is None or price <= 0:
            continue
        total_shares += shares
        total_dollars += shares * price
        if code and code not in tx_codes:
            tx_codes.append(code)

    if total_dollars <= 0:
        return None

    return {
        "insider_name": insider_name,
        "insider_role": _role_phrase(is_officer, is_director, is_ten_pct),
        "officer_title": officer_title,
        "transaction_codes": tx_codes,
        "shares": total_shares,
        "total_dollars": total_dollars,
    }


def analyze_form4_filings(
    filings: list[dict[str, Any]],
    entry: WatchlistEntry,
    *,
    as_of: date,
    lookback_days: int = LOOKBACK_DAYS,
) -> list[dict[str, Any]]:
    """Flag Form 4 filings exceeding FORM4_MIN_DOLLARS and the company's baseline."""
    if not filings:
        return []
    ordered = sorted(filings, key=lambda item: item["filing_date"])
    cutoff = as_of - timedelta(days=lookback_days)
    signals: list[dict[str, Any]] = []

    for idx, item in enumerate(ordered):
        filing_date = _parse_date(item.get("filing_date"))
        if filing_date is None or filing_date < cutoff:
            continue
        total_dollars = float(item.get("total_dollars") or 0.0)
        if total_dollars < FORM4_MIN_DOLLARS:
            continue
        prior = [float(prev["total_dollars"]) for prev in ordered[:idx]]
        sigma = 0.0
        if len(prior) >= MIN_BASELINE_FORM4:
            mean = fmean(prior)
            std = pstdev(prior)
            if std > 0:
                sigma = (total_dollars - mean) / std
            if sigma < SIGMA_THRESHOLD:
                continue
        signals.append(
            {
                "kind": KIND_SEC_FORM4,
                "cik": entry.cik,
                "company_name": entry.name,
                "why_watched": entry.why_watched,
                "accession_number": item["accession_number"],
                "filing_date": filing_date.isoformat(),
                "insider_role": item["insider_role"],
                "insider_name": item.get("insider_name", ""),
                "officer_title": item.get("officer_title", ""),
                "transaction_codes": item.get("transaction_codes", []),
                "shares": item["shares"],
                "total_dollars": total_dollars,
                "sigma": round(sigma, 2),
                "baseline_filings": len(prior),
                "url": item["url"],
            }
        )
    return signals


def analyze_cftc_cot(
    rows: list[dict[str, Any]], market_name: str
) -> dict[str, Any] | None:
    """Return a signal dict if latest weekly COT net-position change >= 3 sigma."""
    points: list[tuple[date, float, float]] = []
    for row in rows:
        rec_date = _parse_date(row.get("report_date_as_yyyy_mm_dd"))
        nc_long = _float(row.get("noncomm_positions_long_all"))
        nc_short = _float(row.get("noncomm_positions_short_all"))
        c_long = _float(row.get("comm_positions_long_all"))
        c_short = _float(row.get("comm_positions_short_all"))
        if (
            rec_date is None
            or nc_long is None
            or nc_short is None
            or c_long is None
            or c_short is None
        ):
            continue
        points.append((rec_date, nc_long - nc_short, c_long - c_short))

    if len(points) < 2:
        return None
    points.sort(key=lambda item: item[0])

    best: dict[str, Any] | None = None
    for category, idx in (("noncommercial", 1), ("commercial", 2)):
        deltas = [
            (curr[0], curr[idx] - prev[idx], curr[idx])
            for prev, curr in itertools.pairwise(points)
            if curr[0] > prev[0]
        ]
        if not deltas:
            continue
        latest_date, latest_delta, latest_net = deltas[-1]
        prior = [abs(delta) for _, delta, _ in deltas[:-1]]
        if len(prior) < MIN_BASELINE_WEEKS:
            continue
        mean = fmean(prior)
        std = pstdev(prior)
        sigma = (abs(latest_delta) - mean) / std if std > 0 else 0.0
        if sigma < SIGMA_THRESHOLD:
            continue
        if best is None or sigma > best["sigma"]:
            best = {
                "kind": KIND_CFTC_COT,
                "market": market_name,
                "trader_category": category,
                "report_date": latest_date.isoformat(),
                "net_position": latest_net,
                "weekly_change": latest_delta,
                "sigma": round(sigma, 2),
                "baseline_weeks": len(prior),
                "url": cftc_market_url(market_name),
            }
    return best


def cftc_market_url(market_name: str) -> str:
    escaped = market_name.replace("'", "''")
    query = urlencode(
        {
            "$where": f"market_and_exchange_names='{escaped}'",
            "$order": "report_date_as_yyyy_mm_dd DESC",
            "$limit": "60",
        }
    )
    return f"{CFTC_COT_URL}?{query}"


class FinanceMarketsAdapter(BaseAdapter):
    adapter_name = "finance_markets"
    subject_domain = "financial_markets"

    def __init__(
        self,
        *,
        sec_user_agent: str | None = None,
        watchlist: list[WatchlistEntry] | None = None,
        cot_markets: tuple[str, ...] | list[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._sec_user_agent = (sec_user_agent or "").strip() or None
        self._watchlist = list(watchlist or [])
        self._cot_markets = (
            tuple(cot_markets) if cot_markets is not None else DEFAULT_COT_MARKETS
        )
        self._last_sec_request_at: datetime | None = None
        self._form4_by_cik: dict[str, list[dict[str, Any]]] = {}
        self._empty_cot_markets: list[str] = []

    def skip_notes(self) -> list[str]:
        """Return honest notes for optional or empty sources."""
        notes: list[str] = []
        if not self._sec_user_agent:
            notes.append("SEC skipped: SEC_USER_AGENT not set")
        elif not self._watchlist:
            notes.append("SEC skipped: no FINANCE_WATCHLIST_PATH")
        for market in self._empty_cot_markets:
            notes.append(f"COT: no rows for {market}")
        return notes

    def headers_for(self, url: str) -> dict[str, str]:
        if self._sec_user_agent and host_of(url) in (
            SEC_SUBMISSIONS_HOST,
            SEC_ARCHIVES_HOST,
        ):
            return {"User-Agent": self._sec_user_agent}
        return {}

    def seal_headers_for(self, url: str) -> dict[str, str]:
        return self.headers_for(url)

    def _throttle_sec(self, url: str) -> None:
        if host_of(url) not in (SEC_SUBMISSIONS_HOST, SEC_ARCHIVES_HOST):
            return
        now = self._clock()
        if self._last_sec_request_at is not None:
            elapsed = (now - self._last_sec_request_at).total_seconds()
            if elapsed < SEC_MIN_INTERVAL_SECONDS:
                self._sleep(SEC_MIN_INTERVAL_SECONDS - elapsed)
        self._last_sec_request_at = self._clock()

    def _get(self, url: str, params: dict[str, str] | None = None) -> Any:
        self._throttle_sec(url)
        return super()._get(url, params)

    def _fetch_all_pages(self, request: PollRequest) -> list[dict[str, Any]]:
        if request.name.startswith("cot:"):
            response = self._get(request.url, request.params)
            try:
                payload = response.json()
            except ValueError as error:
                raise PollError(f"invalid JSON: {error}", retryable=True) from error
            if isinstance(payload, list):
                return self.extract_items(request, {"data": payload})
            if isinstance(payload, dict):
                return self.extract_items(request, payload)
            raise PollError("response is not a JSON list or object", retryable=False)
        return super()._fetch_all_pages(request)

    def poll_requests(self) -> list[PollRequest]:
        requests = [
            PollRequest(KIND_TREASURY_DEBT, TREASURY_DEBT_URL),
            PollRequest(KIND_FDIC_FAILURE, FDIC_FAILURES_URL),
        ]
        for market in self._cot_markets:
            requests.append(PollRequest(f"cot:{market}", cftc_market_url(market)))
        if self._sec_user_agent and self._watchlist:
            for entry in self._watchlist:
                requests.append(
                    PollRequest(
                        f"sec:sub:{entry.cik}", sec_submissions_url(entry.cik)
                    )
                )
        return requests

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        if request.name.startswith("sec:sub:"):
            return [payload]
        rows = payload.get("data", [])
        if not isinstance(rows, list):
            return []
        return [row for row in rows if isinstance(row, dict)]

    def poll_sources(self) -> list[dict[str, Any]]:
        self._form4_by_cik = {}
        self._empty_cot_markets = []
        return super().poll_sources()

    def _fetch_form4_filings(
        self, payload: dict[str, Any], entry: WatchlistEntry
    ) -> list[dict[str, Any]]:
        recent = payload.get("filings", {}).get("recent", {})
        if not isinstance(recent, dict):
            return []
        forms = recent.get("form") or []
        dates = recent.get("filingDate") or []
        accessions = recent.get("accessionNumber") or []
        docs = recent.get("primaryDocument") or []

        parsed: list[dict[str, Any]] = []
        with self._session():
            for form, filing_date_raw, acc, doc in zip(
                forms, dates, accessions, docs, strict=False
            ):
                if form not in ("4", "4/A") or not acc or not doc:
                    continue
                url = sec_filing_url(entry.cik, str(acc), str(doc))
                try:
                    xml_text = self._get(url).text
                except PollError:
                    continue
                tx = parse_form4_xml(xml_text)
                if tx is None:
                    continue
                parsed.append(
                    {
                        **tx,
                        "accession_number": str(acc),
                        "filing_date": str(filing_date_raw),
                        "url": url,
                    }
                )
        return parsed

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

        self._empty_cot_markets = []
        for market in self._cot_markets:
            cot_rows = items.get(f"cot:{market}", [])
            if not cot_rows:
                self._empty_cot_markets.append(market)
                continue
            cot_signal = analyze_cftc_cot(cot_rows, market)
            if cot_signal is not None:
                records.append(cot_signal)

        if self._sec_user_agent and self._watchlist:
            for entry in self._watchlist:
                sub_rows = items.get(f"sec:sub:{entry.cik}", [])
                if not sub_rows:
                    continue
                payload = sub_rows[0]
                records.extend(
                    extract_sec_8k_signals(payload, entry, as_of=as_of)
                )
                form4_rows = self._form4_by_cik.get(entry.cik)
                if form4_rows is None:
                    form4_rows = self._fetch_form4_filings(payload, entry)
                    self._form4_by_cik[entry.cik] = form4_rows
                records.extend(
                    analyze_form4_filings(form4_rows, entry, as_of=as_of)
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
        if kind == KIND_SEC_8K:
            return f"sec:8k:{raw_record['cik']}:{raw_record['accession_number']}"
        if kind == KIND_SEC_FORM4:
            return f"sec:form4:{raw_record['cik']}:{raw_record['accession_number']}"
        if kind == KIND_CFTC_COT:
            return (
                f"cftc:cot:{raw_record['market']}:"
                f"{raw_record['trader_category']}:{raw_record['report_date']}"
            )
        raise ValueError(f"unknown finance_markets record kind: {kind!r}")

    def record_timestamp(self, raw_record: dict[str, Any]) -> datetime:
        stamp = (
            raw_record.get("record_date")
            or raw_record.get("fail_date")
            or raw_record.get("filing_date")
            or raw_record.get("report_date")
        )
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
        if kind == KIND_SEC_8K:
            return SEC_8K_BASE_SCORE
        if kind == KIND_SEC_FORM4:
            sigma = float(raw_record.get("sigma") or 0.0)
            return clamp_score(SEC_FORM4_BASE_SCORE + max(0.0, sigma) * 5.0)
        if kind == KIND_CFTC_COT:
            sigma = float(raw_record.get("sigma") or 0.0)
            return clamp_score(COT_BASE_SCORE + max(0.0, sigma) * 5.0)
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
        if kind == KIND_SEC_8K:
            return [
                EvidenceTarget(
                    url=str(raw_record["url"]),
                    tier="tier_1_primary",
                    kind=KIND_SEC_8K,
                    metadata={
                        "cik": str(raw_record["cik"]),
                        "accession_number": str(raw_record["accession_number"]),
                        "items": list(raw_record["items"]),
                    },
                )
            ]
        if kind == KIND_SEC_FORM4:
            return [
                EvidenceTarget(
                    url=str(raw_record["url"]),
                    tier="tier_1_primary",
                    kind=KIND_SEC_FORM4,
                    metadata={
                        "cik": str(raw_record["cik"]),
                        "accession_number": str(raw_record["accession_number"]),
                    },
                )
            ]
        if kind == KIND_CFTC_COT:
            return [
                EvidenceTarget(
                    url=str(raw_record["url"]),
                    tier="tier_1_primary",
                    kind=KIND_CFTC_COT,
                    metadata={
                        "market": str(raw_record["market"]),
                        "report_date": str(raw_record["report_date"]),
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

        kind = artifact.metadata.get("kind")
        host = host_of(artifact.origin_url)

        if kind == KIND_SEC_FORM4 and host == SEC_ARCHIVES_HOST:
            text = read_artifact_text(raw, "application/xml")
            return text is not None and parse_form4_xml(text) is not None

        text = read_artifact_text(raw, "application/json")
        if text is None:
            return False
        try:
            payload = json.loads(text)
        except ValueError:
            return False

        if kind == KIND_CFTC_COT and host == CFTC_HOST:
            rows = payload if isinstance(payload, list) else payload.get("data")
            if not isinstance(rows, list):
                return False
            signal = analyze_cftc_cot(
                [r for r in rows if isinstance(r, dict)],
                str(artifact.metadata.get("market") or ""),
            )
            return (
                signal is not None
                and signal["report_date"] == artifact.metadata.get("report_date")
            )

        if not isinstance(payload, dict):
            return False

        if kind == KIND_SEC_8K and host == SEC_SUBMISSIONS_HOST:
            recent = payload.get("filings", {}).get("recent", {})
            if not isinstance(recent, dict):
                return False
            acc = artifact.metadata.get("accession_number")
            for form, row_acc, raw_items in zip(
                recent.get("form") or [],
                recent.get("accessionNumber") or [],
                recent.get("items") or [],
                strict=False,
            ):
                if form in ("8-K", "8-K/A") and row_acc == acc:
                    return any(
                        item in SEC_8K_MATERIAL_ITEMS for item in _parse_items(raw_items)
                    )
            return False

        rows = payload.get("data")
        if not isinstance(rows, list):
            return False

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
        kind = record.get("kind")
        if kind == KIND_FDIC_FAILURE:
            return (
                f"What led to the failure of {record['name']}, and what is the "
                "reported impact on depositors and regional credit?"
            )
        if kind == KIND_SEC_8K:
            items = ", ".join(record["items"])
            return (
                f"What do {record['company_name']}'s {record['form']} disclosures "
                f"(Item {items}) on {record['filing_date']} state?"
            )
        if kind == KIND_SEC_FORM4:
            return (
                f"What does the Form 4 filing by {record['insider_role']} at "
                f"{record['company_name']} on {record['filing_date']} record?"
            )
        if kind == KIND_CFTC_COT:
            return (
                f"What does the CFTC Commitments of Traders report show for the "
                f"{record['report_date']} {record['trader_category']} position shift "
                f"in {record['market']}?"
            )
        return (
            f"What drove the {record['record_date']} change in U.S. public debt "
            "reported by the Treasury?"
        )

    def default_public_interest_reason(self, record: dict[str, Any]) -> str:
        kind = record.get("kind")
        if kind == KIND_FDIC_FAILURE:
            location = ", ".join(
                part for part in (record.get("city"), record.get("state")) if part
            )
            place = f" ({location})" if location else ""
            return (
                f"FDIC BankFind records show {record['name']}{place} failed on "
                f"{record['fail_date']} (CERT {record['cert']})."
            )
        if kind == KIND_SEC_8K:
            items = ", ".join(record["items"])
            return (
                f"SEC EDGAR records a {record['form']} filing for "
                f"{record['company_name']} (CIK {record['cik']}) on "
                f"{record['filing_date']} reporting Item {items}."
            )
        if kind == KIND_SEC_FORM4:
            dollars = float(record["total_dollars"])
            return (
                f"SEC EDGAR Form 4 records a ${dollars:,.0f} transaction reported by "
                f"{record['insider_role']} of {record['company_name']} on "
                f"{record['filing_date']}."
            )
        if kind == KIND_CFTC_COT:
            change = float(record["weekly_change"])
            return (
                f"CFTC Commitments of Traders records a {change:+,.0f} contract "
                f"weekly {record['trader_category']} net-position change in "
                f"{record['market']} on {record['report_date']} "
                f"({record['sigma']} sigma)."
            )
        delta_b = float(record["delta_dollars"]) / 1_000_000_000.0
        return (
            f"U.S. Treasury Fiscal Data records a {delta_b:+,.1f} billion "
            f"one-day change in total public debt outstanding on {record['record_date']}."
        )

    def receipt_details(self, record: dict[str, Any]) -> dict[str, Any]:
        clean = {
            key: value
            for key, value in record.items()
            if key not in ("insider_name", "officer_title")
        }
        details: dict[str, Any] = {"detector": self.adapter_name, **clean}
        if record.get("kind") == KIND_SEC_FORM4:
            details["editor_only"] = {
                "insider_name": record.get("insider_name", ""),
                "officer_title": record.get("officer_title", ""),
            }
        return details

    def build_paste_ready_prompt(
        self, record: dict[str, Any], artifacts: list[SourceArtifact]
    ) -> str:
        kind = record.get("kind")
        if kind == KIND_FDIC_FAILURE:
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
        elif kind == KIND_SEC_8K:
            facts = {
                "Company": f"{record['company_name']} (CIK {record['cik']})",
                "Filing": f"{record['form']} ({record['accession_number']})",
                "Filing date": record["filing_date"],
                "Items": ", ".join(record["items"]),
            }
            instruction = (
                "Summarize the SEC 8-K disclosure strictly from the sealed record "
                "without speculating beyond the filing."
            )
        elif kind == KIND_SEC_FORM4:
            facts = {
                "Company": f"{record['company_name']} (CIK {record['cik']})",
                "Role": record["insider_role"],
                "Filing date": record["filing_date"],
                "Transaction codes": ", ".join(record.get("transaction_codes") or []),
                "Reported value (USD)": f"{float(record['total_dollars']):,.0f}",
                "Baseline sigma": record.get("sigma", 0.0),
            }
            instruction = (
                "Summarize the Form 4 filing strictly from the sealed record without "
                "naming the insider or inferring motive."
            )
        elif kind == KIND_CFTC_COT:
            facts = {
                "Market": record["market"],
                "Report date": record["report_date"],
                "Trader category": record["trader_category"],
                "Weekly net change": f"{float(record['weekly_change']):+,.0f}",
                "Net position": f"{float(record['net_position']):+,.0f}",
                "Baseline sigma": record.get("sigma", 0.0),
            }
            instruction = (
                "Summarize the CFTC Commitments of Traders positioning change "
                "strictly from the sealed record."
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
            self.default_public_question(record),
            facts,
            artifacts,
            instruction,
        )
