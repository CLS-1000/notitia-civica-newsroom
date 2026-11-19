"""Minimal stand-in for CLS-1000/proc_track's replay_harness.py, for tests.

Same interface as the real module (parse_row, replay, apply_corrections) with a
small rule table, so the importer can be tested offline and deterministically.
"""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

RULES: list[tuple[str, str, str, dict[str, Any]]] = [
    ("introduction", r"Introduction and first reading", "introduced", {}),
    ("passed", r"Third reading\. Passed", "passed", {}),
    (
        "governor_signed_line_item",
        r"Governor signed with line-item veto",
        "enacted_line_item_veto",
        {},
    ),
    ("governor_signed", r"Governor signed", "enacted", {}),
    ("governor_vetoed", r"Governor vetoed", "vetoed", {}),
    ("veto_overridden", r"Veto overridden[^.]*", "veto_overridden", {}),
    ("filed_without_signature", r"Filed without Governor.s signature", "enacted", {}),
]
COMPILED = [(rid, re.compile(pat), st, pl) for rid, pat, st, pl in RULES]

FLOW: dict[str | None, set[str]] = {
    None: {"introduced"},
    "introduced": {"passed"},
    "passed": {"enacted", "enacted_line_item_veto", "vetoed"},
    "vetoed": {"veto_overridden"},
}

DATA_CORRECTIONS: dict[str, Any] = {}


@dataclass
class Emit:
    state: str
    payload: dict[str, Any]
    rule_id: str
    span: tuple[int, int]
    text: str


@dataclass
class Item:
    id: str
    chamber: str | None = None
    states: dict[str, str] = field(default_factory=dict)
    payload: dict[str, Any] = field(default_factory=dict)
    history: list[tuple[str, str, str | None, str, str]] = field(default_factory=list)


def apply_corrections(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [dict(r) for r in rows]


def parse_row(action_text: str) -> tuple[list[Emit], list[Any]]:
    hits: list[Emit] = []
    for rid, rx, state, payload in COMPILED:
        m = rx.search(action_text)
        if m:
            hits.append(
                Emit(state, dict(payload), rid, (m.start(), m.end()), m.group(0))
            )
            break
    return hits, []


def replay(
    measure_id: str, rows: Iterable[Mapping[str, str]]
) -> tuple[Item, str | None, list[Any]]:
    item = Item(measure_id)
    for r in rows:
        emits, _ = parse_row(r["ActionText"])
        if not emits:
            return item, f"NO RULE MATCHED: {r['ActionText'][:70]}", []
        for e in emits:
            frm = item.states.get(r["Chamber"])
            if e.state not in FLOW.get(frm, set()):
                return item, f"{r['Chamber']}: {frm} -> {e.state} not allowed", []
            item.states[r["Chamber"]] = e.state
            item.chamber = r["Chamber"]
            item.history.append(
                (r["ActionDate"], r["Chamber"], frm, e.state, e.rule_id)
            )
    return item, None, []
