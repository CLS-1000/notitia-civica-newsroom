"""Oregon session candidates from OLIS measure-history rows.

Input is a sealed copy of proc_track's session cache: every
MeasureHistoryActions row OLIS returned for the session, as JSON. Each row is a
record, identified by its MeasureHistoryId. Every number below is counted from
those rows, and every record attached to a candidate is the row exactly as it
appears in the sealed blob.

Definitions (all mechanical, all stated to the editor as caveats):

- A measure's actions are its rows in (ActionDate, MeasureHistoryId) order.
- Left in committee: the measure's last action reads "In committee upon
  adjournment." Its committee is the one named by its last "Referred to ..."
  action. Ways and Means and committees whose name starts "Joint" are joint
  committees and counted once, whichever chamber recorded the referral.
- Became law: some action reads "Chapter N, (YYYY Laws)". Time to law is the
  days from the measure's first action to its "Governor signed" action.
"""

from __future__ import annotations

import json
import re
import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from newsroom.story_builder.models import Candidate, Number, RecordRef
from newsroom.story_builder.triggers import change, comparison

BUILDER: Final = "oregon_session"
ORIGIN_URL: Final = (
    "https://api.oregonlegislature.gov/odata/odataservice.svc/MeasureHistoryActions"
    "?$filter=SessionKey eq '{session}'&$format=json"
)
COMPILED_BY: Final = (
    "proc_track scripts/fetch_session.py (OData pages joined, rows unchanged)"
)
LEFT_IN_COMMITTEE: Final = "In committee upon adjournment."
TOP_N: Final = 10
TIME_TO_LAW_THRESHOLD: Final = 0.10
# Bumped when committee attribution changes, so a rebuild adds a new candidate
# beside the old one instead of colliding with its key.
COMMITTEE_KEY_VERSION: Final = "v2"
_REFERRAL: Final = re.compile(
    r"Referred to (?:the )?(.+?)"
    r"(?: with subsequent referral to .*?| by prior reference"
    r"| by order of (?:the )?(?:President|Speaker))?\.(?:\s|$)"
)
# A sequential referral names the first committee, then the next ones:
# "Natural Resources and Wildfire, then Ways and Means", "Revenue by order of
# Speaker and then Ways and Means by prior reference". The measure sits in the
# first one until OLIS records a later "Referred to ... by prior reference".
_SEQUENTIAL_TAIL: Final = re.compile(
    r"(?:,\s*then\b|\s+(?:and\s+)?then\b|\s+by\s+(?:order\s+of|prior)\b).*$",
    re.IGNORECASE,
)
_CHAPTER: Final = re.compile(r"Chapter \d+, \(?\d{4} Laws")
_CHAMBERS: Final = {"H": "House", "S": "Senate"}


class SessionDataError(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class Session:
    key: str
    source: dict[str, Any]
    rows: list[dict[str, Any]]
    measures: dict[str, list[dict[str, Any]]]


def load_session(session_key: str, source: dict[str, Any], blob: bytes) -> Session:
    """Parse a sealed session cache and check every row is verbatim in it."""
    text = blob.decode("utf-8")
    rows = json.loads(text)
    if not isinstance(rows, list) or not rows:
        raise SessionDataError("the session cache holds no rows")
    # proc_track writes json.dump(rows) with default separators, so if the whole
    # list re-serializes to the blob, each row's json.dumps is a substring of it.
    if json.dumps(rows) != text:
        raise SessionDataError(
            "rows do not re-serialize to the sealed bytes; excerpts would not be verbatim"
        )
    sessions = {row.get("SessionKey") for row in rows}
    if sessions != {session_key}:
        raise SessionDataError(
            f"expected only {session_key}, found {sorted(map(str, sessions))}"
        )
    measures: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        measures[f"{row['MeasurePrefix']} {row['MeasureNumber']}"].append(row)
    for actions in measures.values():
        actions.sort(key=lambda row: (row["ActionDate"], row["MeasureHistoryId"]))
    return Session(session_key, source, rows, dict(measures))


def record_id(row: dict[str, Any]) -> str:
    return f"olis-mha:{row['MeasureHistoryId']}"


def _ref(session: Session, measure: str, row: dict[str, Any]) -> RecordRef:
    return RecordRef(
        record_id=record_id(row),
        source_id=session.source["source_id"],
        tier=session.source["tier"],
        label=(
            f"{measure} · {row['Chamber']} · {row['ActionDate'][:10]} · "
            f"{row['ActionText'][:90]}"
        ),
        excerpt=json.dumps(row),
        provenance={
            "session": session.key,
            "row_key": f"MeasureHistoryId={row['MeasureHistoryId']}",
            "sealed_sha256": session.source["raw_sha256"],
        },
    )


def committee_of(
    actions: Sequence[dict[str, Any]],
) -> tuple[str, dict[str, Any]] | None:
    """The committee named by the last referral, with the row that names it."""
    found: tuple[str, dict[str, Any]] | None = None
    for row in actions:
        for match in _REFERRAL.finditer(row["ActionText"]):
            name = _SEQUENTIAL_TAIL.sub("", match.group(1)).strip()
            if "desk" in name.lower():
                continue
            if name.startswith(("Joint", "Ways and Means")):
                label = name if name.startswith("Joint") else f"Joint {name}"
            else:
                label = f"{_CHAMBERS.get(row['Chamber'], row['Chamber'])} {name}"
            found = (label, row)
    return found


@dataclass(frozen=True, slots=True)
class Stopped:
    measure: str
    committee: str
    referral: dict[str, Any]
    adjournment: dict[str, Any]


def stopped_in_committee(session: Session) -> tuple[list[Stopped], list[str]]:
    """Measures left in committee, and any whose committee could not be named."""
    stopped: list[Stopped] = []
    unnamed: list[str] = []
    for measure, actions in session.measures.items():
        last = actions[-1]
        if last["ActionText"].strip() != LEFT_IN_COMMITTEE:
            continue
        committee = committee_of(actions)
        if committee is None:
            unnamed.append(measure)
            continue
        stopped.append(Stopped(measure, committee[0], committee[1], last))
    return stopped, unnamed


def _pct(value: float) -> str:
    return f"{value * 100:.1f}%"


def _common(session: Session) -> dict[str, Any]:
    return {
        "builder": BUILDER,
        "series": "cib",
        "jurisdiction": "or",
        "topics": ["oregon-legislature", "legislative-process"],
        "thread": f"oregon-{session.key.lower()}-session",
        "source_ids": [session.source["source_id"]],
    }


def _method_caveats(session: Session) -> list[str]:
    return [
        (
            f"Computed from every OLIS MeasureHistoryActions row for {session.key} "
            f"({len(session.rows):,} rows, {len(session.measures):,} measures), sealed as "
            f"{session.source['source_id']} (sha256 {session.source['raw_sha256'][:12]}…). "
            f"Compiled by {COMPILED_BY}."
        ),
        "Counts are of measures of every kind (bills, resolutions and memorials).",
        (
            "A measure's committee is the one named in its last 'Referred to …' action. "
            "Ways and Means and committees named 'Joint …' are joint committees, counted "
            "once whichever chamber recorded the referral. Subcommittee assignments count "
            "under the parent committee. A sequential referral ('X, then Ways and Means') "
            "counts under the first committee named, until a later 'Referred to …' action "
            "moves the measure on."
        ),
        (
            "Where a measure stopped says nothing about why it stopped; these records do "
            "not state reasons."
        ),
    ]


def where_bills_died(session: Session) -> Candidate:
    """Comparison: every committee ranked by measures left in it at adjournment."""
    stopped, unnamed = stopped_in_committee(session)
    if unnamed:
        raise SessionDataError(
            f"no committee named for {len(unnamed)} measures: {unnamed[:5]}"
        )
    firsts = {measure: actions[0] for measure, actions in session.measures.items()}
    by_committee: dict[str, list[Stopped]] = defaultdict(list)
    for item in stopped:
        by_committee[item.committee].append(item)
    ranked, total_stopped = comparison({k: len(v) for k, v in by_committee.items()})

    def ids(items: Sequence[Stopped]) -> tuple[str, ...]:
        return tuple(
            rid
            for item in items
            for rid in (record_id(item.referral), record_id(item.adjournment))
        )

    total_ids = tuple(record_id(row) for row in firsts.values())
    share = total_stopped / len(session.measures)
    numbers = [
        Number(
            "measures_total",
            "Measures with any recorded action",
            len(session.measures),
            "measures",
            total_ids,
            "distinct measures among all rows; first action cited",
        ),
        Number(
            "left_in_committee",
            "Measures left in committee at adjournment",
            int(total_stopped),
            "measures",
            tuple(record_id(i.adjournment) for i in stopped),
            f"last action reads '{LEFT_IN_COMMITTEE}'",
        ),
        Number(
            "left_in_committee_share",
            "Share of all measures left in committee",
            _pct(share),
            "percent",
            tuple(record_id(i.adjournment) for i in stopped) + total_ids,
            "left_in_committee / measures_total",
        ),
        Number(
            "committees_with_stopped",
            "Committees holding at least one such measure",
            len(ranked),
            "committees",
            tuple(record_id(i.referral) for i in stopped),
        ),
    ]
    for chamber in ("House", "Senate", "Joint"):
        items = [i for i in stopped if i.committee.startswith(chamber + " ")]
        if items:
            numbers.append(
                Number(
                    f"chamber:{chamber.lower()}",
                    f"Left in {chamber} committees",
                    len(items),
                    "measures",
                    ids(items),
                )
            )
    for entry in ranked:
        numbers.append(
            Number(
                f"committee:{entry.key}",
                f"#{entry.rank} {entry.key}",
                int(entry.value),
                "measures",
                ids(by_committee[entry.key]),
                f"{_pct(entry.share)} of measures left in committee",
            )
        )
    records = [_ref(session, m, row) for m, row in firsts.items()]
    seen = {r.record_id for r in records}
    for item in stopped:
        for row in (item.referral, item.adjournment):
            if record_id(row) not in seen:
                seen.add(record_id(row))
                records.append(_ref(session, item.measure, row))
    lead = ranked[0]
    return Candidate(
        key=(
            f"{BUILDER}:{COMMITTEE_KEY_VERSION}:{session.key}:"
            f"{session.source['raw_sha256'][:16]}:where-bills-died"
        ),
        trigger_kind="comparison",
        stage="synthesis",
        title=f"Oregon {session.key}: where measures stopped, committee by committee",
        why_news=(
            f"{int(total_stopped):,} of {len(session.measures):,} measures ({_pct(share)}) "
            f"ended the {session.key} session still in a committee, spread across "
            f"{len(ranked)} committees; {lead.key} held the most ({int(lead.value)})."
        ),
        numbers=numbers,
        records=records,
        caveats=_method_caveats(session),
        question=(
            f"Where did measures in Oregon's {session.key} session stop, and in which "
            "committees?"
        ),
        **_common(session),
    )


def top_committees(session: Session, top: int = TOP_N) -> Candidate:
    """Comparison: the committees that held the most measures at adjournment."""
    stopped, _unnamed = stopped_in_committee(session)
    by_committee: dict[str, list[Stopped]] = defaultdict(list)
    for item in stopped:
        by_committee[item.committee].append(item)
    ranked, total_stopped = comparison(
        {k: len(v) for k, v in by_committee.items()}, top=top
    )
    numbers: list[Number] = []
    records: list[RecordRef] = []
    top_ids: list[str] = []
    for entry in ranked:
        items = by_committee[entry.key]
        rids = tuple(
            rid
            for i in items
            for rid in (record_id(i.referral), record_id(i.adjournment))
        )
        top_ids.extend(rids)
        numbers.append(
            Number(
                f"rank:{entry.rank}",
                f"#{entry.rank} {entry.key}",
                int(entry.value),
                "measures",
                rids,
                f"{_pct(entry.share)} of all {int(total_stopped):,} left in committee",
            )
        )
        for i in items:
            records.append(_ref(session, i.measure, i.referral))
            records.append(_ref(session, i.measure, i.adjournment))
    all_adjourn = tuple(record_id(i.adjournment) for i in stopped)
    top_total = sum(int(e.value) for e in ranked)
    numbers.insert(
        0,
        Number(
            "top_combined",
            f"Left in the top {len(ranked)} committees combined",
            top_total,
            "measures",
            tuple(top_ids),
        ),
    )
    numbers.insert(
        1,
        Number(
            "top_combined_share",
            f"Top {len(ranked)} committees' share of all measures left in committee",
            _pct(top_total / total_stopped),
            "percent",
            tuple(top_ids) + all_adjourn,
            "top_combined / left_in_committee",
        ),
    )
    numbers.insert(
        2,
        Number(
            "left_in_committee",
            "All measures left in committee",
            int(total_stopped),
            "measures",
            all_adjourn,
        ),
    )
    attached = {r.record_id for r in records}
    for i in stopped:
        if record_id(i.adjournment) not in attached:
            attached.add(record_id(i.adjournment))
            records.append(_ref(session, i.measure, i.adjournment))
    return Candidate(
        key=(
            f"{BUILDER}:{COMMITTEE_KEY_VERSION}:{session.key}:"
            f"{session.source['raw_sha256'][:16]}:top-{top}-committees"
        ),
        trigger_kind="comparison",
        stage="reference",
        title=f"Oregon {session.key}: the {len(ranked)} committees that held the most measures at adjournment",
        why_news=(
            f"The top {len(ranked)} committees held {top_total:,} of the {int(total_stopped):,} measures left in "
            f"committee when the {session.key} session ended ({_pct(top_total / total_stopped)})."
        ),
        numbers=numbers,
        records=records,
        caveats=_method_caveats(session),
        question=(
            f"Which committees held the most measures when Oregon's {session.key} "
            "session ended?"
        ),
        **_common(session),
    )


@dataclass(frozen=True, slots=True)
class LawTiming:
    measure: str
    first: dict[str, Any]
    signed: dict[str, Any]
    days: int


def law_timings(session: Session) -> tuple[list[LawTiming], list[str]]:
    """Days from first action to Governor signed for each measure that became law.

    Returns the timings and the laws that have no Governor signed action.
    """
    timings: list[LawTiming] = []
    unsigned: list[str] = []
    for measure, actions in session.measures.items():
        if not any(_CHAPTER.search(row["ActionText"]) for row in actions):
            continue
        signed = next(
            (r for r in actions if r["ActionText"].startswith("Governor signed")), None
        )
        if signed is None:
            unsigned.append(measure)
            continue
        days = (
            date.fromisoformat(signed["ActionDate"][:10])
            - date.fromisoformat(actions[0]["ActionDate"][:10])
        ).days
        timings.append(LawTiming(measure, actions[0], signed, days))
    timings.sort(key=lambda t: (t.days, t.measure))
    return timings, unsigned


def _whole(value: float) -> float | int:
    return int(value) if float(value).is_integer() else round(value, 1)


def _quartiles(values: list[int]) -> tuple[float | int, float | int, float | int]:
    q1, q2, q3 = statistics.quantiles(values, n=4, method="inclusive")
    return _whole(q1), _whole(q2), _whole(q3)


def time_to_law(session: Session, baseline: Session) -> Candidate | None:
    """Change: median days to law against the previous session, if it moved enough."""
    current, current_unsigned = law_timings(session)
    prior, prior_unsigned = law_timings(baseline)
    if len(current) < 2 or len(prior) < 2:
        return None
    median_now = _whole(statistics.median(t.days for t in current))
    median_then = _whole(statistics.median(t.days for t in prior))
    moved = change(median_now, median_then, min_relative=TIME_TO_LAW_THRESHOLD)
    if not moved.fired:
        return None

    def ids(items: Sequence[LawTiming]) -> tuple[str, ...]:
        return tuple(
            rid for t in items for rid in (record_id(t.first), record_id(t.signed))
        )

    now_ids, then_ids = ids(current), ids(prior)
    q1, _q2, q3 = _quartiles([t.days for t in current])
    fastest, slowest = current[0], current[-1]
    numbers = [
        Number(
            "laws_timed",
            f"{session.key} measures that became law, timed",
            len(current),
            "measures",
            now_ids,
            "has a 'Chapter N, (YYYY Laws)' action and a 'Governor signed' action",
        ),
        Number(
            "median_days",
            f"{session.key} median days, first action to Governor signed",
            median_now,
            "days",
            now_ids,
        ),
        Number(
            "baseline_median_days",
            f"{baseline.key} median days, same measure",
            median_then,
            "days",
            then_ids,
        ),
        Number(
            "median_change_days",
            "Change in median days",
            _whole(moved.delta),
            "days",
            now_ids + then_ids,
            "median_days - baseline_median_days",
        ),
        Number(
            "median_change_share",
            "Change in median, share of baseline",
            _pct(moved.relative or 0.0),
            "percent",
            now_ids + then_ids,
        ),
        Number("q1_days", f"{session.key} 25th percentile days", q1, "days", now_ids),
        Number("q3_days", f"{session.key} 75th percentile days", q3, "days", now_ids),
        Number(
            "fastest_days",
            f"Fastest: {fastest.measure}",
            fastest.days,
            "days",
            (record_id(fastest.first), record_id(fastest.signed)),
        ),
        Number(
            "slowest_days",
            f"Slowest: {slowest.measure}",
            slowest.days,
            "days",
            (record_id(slowest.first), record_id(slowest.signed)),
        ),
    ]
    records: list[RecordRef] = []
    for source_session, items in ((session, current), (baseline, prior)):
        for t in items:
            records.append(_ref(source_session, t.measure, t.first))
            records.append(_ref(source_session, t.measure, t.signed))
    caveats = _method_caveats(session)[:2] + [
        (
            f"Baseline is {baseline.key}, sealed as {baseline.source['source_id']} "
            f"(sha256 {baseline.source['raw_sha256'][:12]}…), measured the same way."
        ),
        (
            "Time to law runs from a measure's first recorded action to its 'Governor "
            "signed' action. It ignores effective dates and any later filing."
        ),
        f"The change trigger fires at a {TIME_TO_LAW_THRESHOLD:.0%} move in the median.",
    ]
    for key, unsigned in (
        (session.key, current_unsigned),
        (baseline.key, prior_unsigned),
    ):
        if unsigned:
            caveats.append(
                f"{len(unsigned)} {key} law(s) have no 'Governor signed' action and are "
                f"left out of the timing: {', '.join(unsigned)}."
            )
    direction = "faster" if moved.delta < 0 else "slower"
    return Candidate(
        key=(
            f"{BUILDER}:{session.key}:{session.source['raw_sha256'][:16]}:"
            f"time-to-law:vs-{baseline.key}:{baseline.source['raw_sha256'][:16]}"
        ),
        trigger_kind="change",
        stage="synthesis",
        title=f"Oregon {session.key}: how long measures took to become law",
        why_news=(
            f"The median {session.key} law took {median_now:g} days from first action to the "
            f"Governor's signature, {abs(moved.delta):g} days {direction} than in "
            f"{baseline.key} ({median_then:g} days), across {len(current)} laws."
        ),
        numbers=numbers,
        records=records,
        caveats=caveats,
        question=f"How long did measures in Oregon's {session.key} session take to become law?",
        **{
            **_common(session),
            "source_ids": [session.source["source_id"], baseline.source["source_id"]],
        },
    )
