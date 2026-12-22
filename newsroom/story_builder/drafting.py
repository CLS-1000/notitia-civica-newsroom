"""Hand a story candidate to the desk's drafter.

claude_drafter.ClaudeDrafter is reused as it is. It receives:

- as the lead, the candidate's numbers (already computed from records), its
  method notes and caveats, marked as unverified input; and
- as sources, each sealed dataset the candidate rests on, holding a sample of
  its records exactly as they appear in the sealed bytes. A World State Brief's
  leads often quote only an ID from their record, so its sources also carry the
  sealed record around that ID; without it the drafter cannot say what happened.

The drafter can cite only those source IDs, and its draft then faces the desk's
gates and the editor's sign-off like any other.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from typing import Any, Final

from newsroom.penfield_desk.claude_drafter import DraftSource
from newsroom.story_builder.models import INPUT_LABEL

RECORDS_PER_NUMBER: Final = 4
MAX_SAMPLE_RECORDS: Final = 160
MAX_LISTED_IDS: Final = 6
#: Builders whose leads quote a span of a record rather than the whole record.
RECORD_TEXT_BUILDERS: Final = frozenset({"world_state_brief"})
MAX_RECORD_CHARS: Final = 8_000
#: Shared by a request's sources, so the by-hand packet stays small enough to paste.
MAX_REQUEST_RECORD_CHARS: Final = 120_000

BUILDER_SECTIONS: Final = {
    "oregon_session": "oregon_legislature",
    "wa_pdc": "washington_civic",
    "world_state_brief": "spec1_osint",
}

INSTRUCTIONS: Final = (
    "Write a neutral, descriptive data story from these numbers and records only. "
    "Report measurements; make no claim of wrongdoing, motive or cause that the "
    "records do not state. Use the figures exactly as computed and compute no new "
    "ones. Cite the dataset source in every paragraph. Put the method notes and "
    "caveats that matter to a reader in uncertainty_disclosures."
)

BRIEF_INSTRUCTIONS: Final = (
    "For each item, say what the record shows: who acted, on what, its status and "
    "the date the record gives. Say so when an event happened before the week. "
    "Several source IDs can hold the same dataset; that is one source, not several."
)


def _ids(record_ids: Iterable[str]) -> str:
    ids = list(record_ids)
    head = ", ".join(ids[:MAX_LISTED_IDS])
    more = len(ids) - MAX_LISTED_IDS
    return f"{head}, … (+{more} more)" if more > 0 else head


def caveat_notes(candidate: dict[str, Any]) -> list[str]:
    caveats = candidate.get("caveats") or {}
    notes = caveats.get("notes", []) if isinstance(caveats, dict) else caveats
    return [str(note) for note in notes]


def public_question(candidate: dict[str, Any]) -> str:
    caveats = candidate.get("caveats") or {}
    question = caveats.get("question", "") if isinstance(caveats, dict) else ""
    return str(question or candidate["title"])


def lead_prompt(candidate: dict[str, Any]) -> str:
    lines = [
        f"STORY CANDIDATE ({INPUT_LABEL.lower()}): {candidate['title']}",
        f"Why it may be news: {candidate['why_news']}",
        f"Trigger: {candidate['trigger_kind']}",
        f"Core question: {public_question(candidate)}",
        "",
        (
            "Numbers computed by the story builder from the attached records. Each lists "
            "the IDs of the records it was counted from:"
        ),
    ]
    for number in candidate["numbers"]:
        method = f" ({number['method']})" if number.get("method") else ""
        lines.append(
            f"- {number['label']}: {number['value']} {number['unit']}{method} "
            f"[{len(number['record_ids'])} records: {_ids(number['record_ids'])}]"
        )
    notes = caveat_notes(candidate)
    if notes:
        lines += ["", "Method notes and caveats:"] + [f"- {note}" for note in notes]
    if candidate["builder"] in RECORD_TEXT_BUILDERS:
        lines += ["", "Which source each lead rests on:"]
        lines += [
            f"- {record['record_id']} ({record['provenance'].get('family', 'unsorted')}): "
            f"{record['source_id']}"
            for record in candidate["records"]
        ]
    lines += [
        "",
        (
            "Each source holds a sample of the records exactly as they appear in the "
            "sealed dataset. The full record list stays attached to the candidate on the desk."
        ),
        "",
        INSTRUCTIONS,
    ]
    if candidate["builder"] in RECORD_TEXT_BUILDERS:
        lines.append(BRIEF_INSTRUCTIONS)
    return "\n".join(lines)


def sample_records(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """A few records behind each number, in candidate order, without repeats."""
    by_id = {record["record_id"]: record for record in candidate["records"]}
    chosen: dict[str, dict[str, Any]] = {}
    for number in candidate["numbers"]:
        for rid in number["record_ids"][:RECORDS_PER_NUMBER]:
            if rid in by_id and by_id[rid].get("excerpt") and rid not in chosen:
                chosen[rid] = by_id[rid]
            if len(chosen) >= MAX_SAMPLE_RECORDS:
                return list(chosen.values())
    return list(chosen.values())


def _find(text: str, excerpt: str) -> int | None:
    """Where the excerpt starts, ignoring differences in whitespace."""
    words = excerpt.split()
    if not words:
        return None
    match = re.search(r"\s+".join(map(re.escape, words)), text)
    return match.start() if match else None


def _enclosing_object(text: str, at: int, limit: int) -> str | None:
    """The largest JSON object around a position that fits the limit."""
    decoder = json.JSONDecoder()
    best = None
    start = text.rfind("{", max(0, at - limit), at + 1)
    while start != -1:
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            pass
        else:
            if end > at and end - start <= limit and isinstance(value, dict):
                best = text[start:end]
        start = text.rfind("{", max(0, at - limit), start)
    return best


def record_passage(text: str, excerpt: str, limit: int) -> str:
    """The sealed record behind an excerpt, cut from the text and never reworded.

    A short document comes whole. From a long one: the JSON record holding the
    excerpt, else the lines around it, else (no excerpt) the opening.
    """
    if len(text) <= limit:
        return text.strip()
    at = _find(text, excerpt)
    if at is None:
        return text[:limit].strip()
    record = _enclosing_object(text, at, limit)
    if record is not None:
        return record
    start = max(0, at - limit // 4)
    return text[start : start + limit].strip()


def draft_sources(
    candidate: dict[str, Any], sources: list[dict[str, Any]]
) -> list[DraftSource]:
    """One DraftSource per sealed dataset, its text the sampled verbatim records.

    A source given with record_text (see RECORD_TEXT_BUILDERS) also carries the
    sealed record behind its excerpt.
    """
    limit = min(MAX_RECORD_CHARS, MAX_REQUEST_RECORD_CHARS // max(1, len(sources)))
    sample = sample_records(candidate)
    result: list[DraftSource] = []
    for source in sources:
        excerpts = [
            r["excerpt"] for r in sample if r["source_id"] == source["source_id"]
        ]
        header = (
            f"Records sampled from sealed dataset {source['source_id']} "
            f"(sha256 {source['raw_sha256']}), one per line, verbatim:"
        )
        parts = [header, *excerpts]
        text = str(source.get("record_text") or "")
        if text.strip():
            passages = dict.fromkeys(
                record_passage(text, excerpt, limit // max(1, len(excerpts)))
                for excerpt in excerpts or [""]
            )
            parts += ["", "The sealed record, verbatim (a long one is cut):", *passages]
        result.append(
            DraftSource(
                source["source_id"],
                source["tier"],
                source["url"],
                "\n".join(parts),
            )
        )
    return result


def presentation_entry(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "series": candidate["series"],
        "stage": candidate["stage"],
        "thread": candidate.get("thread"),
        "jurisdiction": candidate.get("jurisdiction"),
        "topics": list(candidate.get("topics") or []),
    }


def merged_disclosures(candidate: dict[str, Any], drafted: list[str]) -> list[str]:
    """The drafter's disclosures, then any candidate caveat it left out."""
    merged = [item for item in drafted if item.strip()]
    seen = {item.strip() for item in merged}
    merged.extend(note for note in caveat_notes(candidate) if note.strip() not in seen)
    return merged


def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True)
