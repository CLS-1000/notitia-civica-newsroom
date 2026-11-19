"""Washington PDC late-contribution candidates.

Input is one sealed data.wa.gov query against the PDC "Contributions to
Candidates and Political Committees" dataset (kv7h-kjye), covering the window
before an election. The query selects no address columns, so no home address
enters custody. Each returned row is a record, identified by its PDC row id,
and its excerpt is cut byte for byte from the sealed response.

These candidates report measurements: totals, counts and rankings. They say
nothing about why anyone gave, and they make no claim of wrongdoing.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Final
from urllib.parse import urlencode

from newsroom.story_builder.models import Candidate, Number, RecordRef
from newsroom.story_builder.triggers import comparison

BUILDER: Final = "wa_pdc"
# Part of each candidate key: a rebuild after a builder fix adds new candidates
# beside the old ones instead of overwriting anything an editor may have seen.
VERSION: Final = 2
DATASET_URL: Final = "https://data.wa.gov/resource/kv7h-kjye.json"
COLUMNS: Final = (
    "id", "report_number", "origin", "committee_id", "filer_id", "type",
    "filer_name", "office", "legislative_district", "position", "party",
    "jurisdiction", "jurisdiction_type", "election_year", "amount",
    "cash_or_in_kind", "receipt_date", "primary_general", "contributor_category",
    "contributor_name", "url",
)  # fmt: skip
GENERAL_ELECTION_TYPES: Final = frozenset({"General", "Full Election"})
# Filer-reported lump lines, not contributors: they count toward race totals
# but never toward the contributor ranking.
AGGREGATE_NAMES: Final = frozenset(
    {
        "SMALL CONTRIBUTIONS",
        "MISCELLANEOUS RECEIPTS",
        "ANONYMOUS",
        "ANONYMOUS CONTRIBUTIONS",
    }
)
TOP_RACES: Final = 15
TOP_CONTRIBUTORS: Final = 15
EXCERPTS_PER_GROUP: Final = 40
LIMIT: Final = 50_000


def window(election_day: date, days: int = 30) -> tuple[date, date]:
    """The `days` calendar days before election day, both ends included."""
    return election_day - timedelta(days=days), election_day - timedelta(days=1)


def query_url(election_day: date, days: int = 30) -> str:
    start, end = window(election_day, days)
    params = {
        "$select": ",".join(COLUMNS),
        "$where": (
            f"receipt_date between '{start.isoformat()}T00:00:00' and "
            f"'{end.isoformat()}T23:59:59' and election_year={election_day.year}"
        ),
        "$order": "id",
        "$limit": str(LIMIT),
    }
    return f"{DATASET_URL}?{urlencode(params)}"


class PdcDataError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Row:
    data: dict[str, Any]
    excerpt: str

    @property
    def record_id(self) -> str:
        return f"pdc:{self.data['id']}"

    @property
    def amount(self) -> Decimal:
        try:
            return Decimal(str(self.data.get("amount", "0")))
        except InvalidOperation:
            return Decimal(0)

    @property
    def race(self) -> str:
        office = (self.data.get("office") or "").strip()
        place = (self.data.get("jurisdiction") or "").strip()
        position = (self.data.get("position") or "").strip()
        label = f"{office.title()} — {place}" if place else office.title()
        # PDC's position field already reads "State Representative Pos. 1".
        return f"{label}, {position}" if position else label


def parse_rows(blob: bytes) -> list[Row]:
    """Each object in the sealed JSON array, with its exact bytes as the excerpt."""
    text = blob.decode("utf-8")
    decoder = json.JSONDecoder()
    index = text.index("[") + 1
    rows: list[Row] = []
    while True:
        while index < len(text) and text[index] in " \t\r\n,":
            index += 1
        if index >= len(text) or text[index] == "]":
            break
        data, end = decoder.raw_decode(text, index)
        if not isinstance(data, dict) or "id" not in data:
            raise PdcDataError(f"unexpected item at offset {index}")
        rows.append(Row(data, text[index:end]))
        index = end
    if len(rows) >= LIMIT:
        raise PdcDataError(f"the query returned {LIMIT} rows; it may be truncated")
    return rows


def candidate_rows(rows: Sequence[Row]) -> list[Row]:
    """Contributions to candidates for the general election (not to committees)."""
    return [
        row
        for row in rows
        if row.data.get("type") == "Candidate"
        and row.data.get("primary_general") in GENERAL_ELECTION_TYPES
    ]


def _money(value: Decimal) -> str:
    return f"${value:,.2f}"


def _common(source: dict[str, Any], election_day: date) -> dict[str, Any]:
    return {
        "builder": BUILDER,
        "series": "fin",
        "stage": "developing",
        "jurisdiction": "wa",
        "topics": ["campaign-finance", "washington-elections"],
        "thread": f"wa-{election_day.year}-general",
        "source_ids": [source["source_id"]],
    }


def _caveats(
    source: dict[str, Any], election_day: date, rows: Sequence[Row], kept: Sequence[Row]
) -> list[str]:
    start, end = window(election_day)
    return [
        (
            f"Computed from one data.wa.gov query of PDC contributions received "
            f"{start:%b %-d}–{end:%b %-d, %Y} (the 30 days before the {election_day:%b %-d} "
            f"general election), sealed as {source['source_id']} (sha256 "
            f"{source['raw_sha256'][:12]}…), {len(rows):,} rows."
        ),
        (
            f"Counted: {len(kept):,} contributions to candidates whose PDC election type is "
            "'General' or 'Full Election'. Contributions to political committees are left out."
        ),
        (
            "Amounts are as reported by the receiving campaign. Reports can be amended after "
            "the query date, so totals may change."
        ),
        (
            "A race is the office and jurisdiction (and position, where one is given) as the "
            "campaign reported it."
        ),
        (
            "These are measurements of reported contributions. They do not show why anyone "
            "gave, and they do not suggest any contribution was improper."
        ),
    ]


def _ref(source: dict[str, Any], row: Row, with_excerpt: bool) -> RecordRef:
    data = row.data
    return RecordRef(
        record_id=row.record_id,
        source_id=source["source_id"],
        tier=source["tier"],
        label=(
            f"{data.get('receipt_date', '')[:10]} · {_money(row.amount)} · "
            f"{data.get('contributor_name', '')} → {data.get('filer_name', '')}"
        ),
        excerpt=row.excerpt if with_excerpt else "",
        provenance={
            "row_key": f"id={data['id']}",
            "report_number": data.get("report_number"),
            "sealed_sha256": source["raw_sha256"],
        },
    )


def _records(
    source: dict[str, Any], kept: Sequence[Row], excerpted: set[str]
) -> list[RecordRef]:
    return [_ref(source, row, row.record_id in excerpted) for row in kept]


def late_money_by_race(
    source: dict[str, Any], blob: bytes, election_day: date
) -> Candidate:
    rows = parse_rows(blob)
    kept = candidate_rows(rows)
    if len(kept) < 2:
        raise PdcDataError("fewer than two contributions to candidates in the window")
    races: dict[str, list[Row]] = defaultdict(list)
    for row in kept:
        races[row.race].append(row)
    totals = {
        race: float(sum(r.amount for r in items)) for race, items in races.items()
    }
    ranked, _ = comparison(totals, top=TOP_RACES)
    total = sum((r.amount for r in kept), Decimal(0))
    all_ids = tuple(r.record_id for r in kept)
    excerpted: set[str] = set()
    numbers = [
        Number(
            "total",
            "Reported to general-election candidates in the window",
            _money(total),
            "dollars",
            all_ids,
        ),
        Number(
            "contributions",
            "Contributions counted",
            len(kept),
            "contributions",
            all_ids,
        ),
        Number(
            "races",
            "Races with at least one contribution",
            len(races),
            "races",
            all_ids,
        ),
    ]
    top_ids: list[str] = []
    for entry in ranked:
        items = races[entry.key]
        ids = tuple(r.record_id for r in items)
        top_ids.extend(ids)
        excerpted.update(ids[:EXCERPTS_PER_GROUP])
        filers = len({r.data.get("filer_name") for r in items})
        numbers.append(
            Number(
                f"race:{entry.key}",
                f"#{entry.rank} {entry.key}",
                _money(Decimal(str(sum(r.amount for r in items)))),
                "dollars",
                ids,
                f"{len(items):,} contributions to {filers} candidate(s); "
                f"{entry.share * 100:.1f}% of the window's total",
            )
        )
    top_total = sum(
        (r.amount for race in (e.key for e in ranked) for r in races[race]), Decimal(0)
    )
    numbers.insert(
        3,
        Number(
            "top_races_share",
            f"Share received in the top {len(ranked)} races",
            f"{float(top_total / total) * 100:.1f}%" if total else "0.0%",
            "percent",
            tuple(top_ids) + all_ids,
        ),
    )
    lead = ranked[0]
    return Candidate(
        key=f"{BUILDER}:v{VERSION}:{election_day.isoformat()}:{source['raw_sha256'][:16]}:late-money-by-race",
        trigger_kind="comparison",
        title=f"Washington {election_day.year} general: where late contributions went, race by race",
        why_news=(
            f"In the 30 days before the {election_day:%b %-d} general election, candidates "
            f"reported {_money(total)} in {len(kept):,} contributions across {len(races):,} "
            f"races; {lead.key} drew the most ({_money(Decimal(str(lead.value)))})."
        ),
        question=f"Which Washington races drew the most money in the last 30 days before the {election_day.year} general election?",
        numbers=numbers,
        records=_records(source, kept, excerpted),
        caveats=_caveats(source, election_day, rows, kept),
        **_common(source, election_day),
    )


def top_contributors(
    source: dict[str, Any], blob: bytes, election_day: date
) -> Candidate:
    rows = parse_rows(blob)
    kept = candidate_rows(rows)
    named = [
        r
        for r in kept
        if (r.data.get("contributor_name") or "").strip().upper() not in AGGREGATE_NAMES
    ]
    givers: dict[str, list[Row]] = defaultdict(list)
    for row in named:
        givers[(row.data.get("contributor_name") or "").strip()].append(row)
    totals = {
        name: float(sum(r.amount for r in items)) for name, items in givers.items()
    }
    ranked, _ = comparison(totals, top=TOP_CONTRIBUTORS)
    total = sum((r.amount for r in named), Decimal(0))
    named_ids = tuple(r.record_id for r in named)
    excerpted: set[str] = set()
    numbers = [
        Number(
            "named_total",
            "Reported from named contributors in the window",
            _money(total),
            "dollars",
            named_ids,
            "lump lines such as SMALL CONTRIBUTIONS left out",
        ),
        Number(
            "contributors",
            "Distinct contributor names",
            len(givers),
            "names",
            named_ids,
            "names as filed; not merged across spellings",
        ),
    ]
    top_ids: list[str] = []
    for entry in ranked:
        items = givers[entry.key]
        ids = tuple(r.record_id for r in items)
        top_ids.extend(ids)
        excerpted.update(ids[:EXCERPTS_PER_GROUP])
        category = sorted(
            {str(r.data.get("contributor_category") or "not stated") for r in items}
        )
        recipients = len({r.data.get("filer_name") for r in items})
        numbers.append(
            Number(
                f"contributor:{entry.key}",
                f"#{entry.rank} {entry.key}",
                _money(Decimal(str(sum(r.amount for r in items)))),
                "dollars",
                ids,
                f"{len(items):,} contributions to {recipients} candidate(s); "
                f"category {', '.join(category)}",
            )
        )
    top_total = sum(
        (r.amount for name in (e.key for e in ranked) for r in givers[name]), Decimal(0)
    )
    numbers.insert(
        2,
        Number(
            "top_share",
            f"Share from the top {len(ranked)} contributors",
            f"{float(top_total / total) * 100:.1f}%" if total else "0.0%",
            "percent",
            tuple(top_ids) + named_ids,
        ),
    )
    lumps = sorted(
        {(r.data.get("contributor_name") or "").strip() for r in kept} & AGGREGATE_NAMES
    )
    caveats = _caveats(source, election_day, rows, kept) + [
        (
            "Contributor names are shown exactly as filed and are not merged, so one giver "
            "filed under two spellings appears twice."
        ),
        f"Lump lines left out of the ranking: {', '.join(lumps) or 'none found'}.",
    ]
    lead = ranked[0]
    return Candidate(
        key=f"{BUILDER}:v{VERSION}:{election_day.isoformat()}:{source['raw_sha256'][:16]}:top-contributors",
        trigger_kind="comparison",
        title=f"Washington {election_day.year} general: the largest contributors in the final 30 days",
        why_news=(
            f"The {len(ranked)} largest named contributors gave {_money(top_total)} of the "
            f"{_money(total)} candidates reported from named contributors in the 30 days "
            f"before the general election; {lead.key} gave the most."
        ),
        question=f"Who gave the most to Washington candidates in the last 30 days before the {election_day.year} general election?",
        numbers=numbers,
        records=_records(source, named, excerpted),
        caveats=caveats,
        **_common(source, election_day),
    )
