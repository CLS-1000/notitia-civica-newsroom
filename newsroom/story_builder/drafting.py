"""Hand a story candidate to the desk's drafter.

claude_drafter.ClaudeDrafter is reused as it is. It receives:

- as the lead, the candidate's numbers (already computed from records), its
  method notes and caveats, marked as unverified input; and
- as sources, each sealed dataset the candidate rests on, holding a sample of
  its records exactly as they appear in the sealed bytes.

The drafter can cite only those source IDs, and its draft then faces the desk's
gates and the editor's sign-off like any other.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any, Final

from newsroom.penfield_desk.claude_drafter import DraftSource
from newsroom.story_builder.models import INPUT_LABEL

RECORDS_PER_NUMBER: Final = 4
MAX_SAMPLE_RECORDS: Final = 160
MAX_LISTED_IDS: Final = 6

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
    lines += [
        "",
        (
            "Each source holds a sample of the records exactly as they appear in the "
            "sealed dataset. The full record list stays attached to the candidate on the desk."
        ),
        "",
        INSTRUCTIONS,
    ]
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


def draft_sources(
    candidate: dict[str, Any], sources: list[dict[str, Any]]
) -> list[DraftSource]:
    """One DraftSource per sealed dataset, its text the sampled verbatim records."""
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
        result.append(
            DraftSource(
                source["source_id"],
                source["tier"],
                source["url"],
                "\n".join([header, *excerpts]),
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
