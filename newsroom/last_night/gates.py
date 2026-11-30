"""Deterministic checks a broadcast must pass before the desk writes it.

They work from text alone and never call a model. They hold the satire's few
fixed lines: no quoted speech, no allegation vocabulary against anyone, no
personal data, and every segment traced to a lead that came in last night.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

from newsroom.dors_venabili.gatekeeper import adverse_terms, scrub_pii_and_defamation
from newsroom.last_night.drafter import Broadcast

_QUOTED: Final = re.compile(r"[\"“”]([^\"“”]{3,})[\"“”]")
MAX_WORDS: Final = 1400


def lines(broadcast: Broadcast) -> list[str]:
    """Every line of copy the broadcast would print or read aloud."""
    out = [broadcast.title, broadcast.cold_open]
    for segment in broadcast.segments:
        out.append(segment.title)
        out.extend(segment.narrative)
    out.append(broadcast.sign_off)
    return out


def check(broadcast: Broadcast, record_ids: Iterable[str]) -> list[str]:
    """Every reason this broadcast cannot be written. Empty means it passes."""
    problems: list[str] = []
    allowed = set(record_ids)
    seen: set[str] = set()
    for segment in broadcast.segments:
        if segment.record_id not in allowed:
            problems.append(f"segment riffs on an unknown lead: {segment.record_id}")
        elif segment.record_id in seen:
            problems.append(f"two segments riff on one lead: {segment.record_id}")
        seen.add(segment.record_id)
    text = "\n".join(lines(broadcast))
    problems.extend(
        f"quoted speech is not allowed: {match!r}" for match in _QUOTED.findall(text)
    )
    problems.extend(
        f"allegation vocabulary is not allowed in satire: {term!r}"
        for term in adverse_terms(text)
    )
    problems.extend(
        issue
        for issue in scrub_pii_and_defamation(text, False, False)
        if issue.startswith("possible")
    )
    words = len(text.split())
    if words > MAX_WORDS:
        problems.append(f"broadcast runs {words} words; the limit is {MAX_WORDS}")
    return problems
