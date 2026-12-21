"""The Claude request, and whether the desk can run it itself.

The desk drafts through one request to Claude: the drafting instructions, the
output schema, the lead and its sealed sources (render_prompt). With a real
ANTHROPIC_API_KEY the desk sends it itself; without one there is no automatic
drafter and the step waits for the editor on [Claude Step — By Hand]
(newsroom.penfield_desk.claude_steps). Both paths face the same checks.

Before the desk kept steps in the ledger, hand mode wrote each request to a
prompt file in data/manual_drafts (MANUAL_DRAFT_DIR) and read the reply from a
file beside it. claude_steps imports those folders once; nothing writes them now.
request_id is still the name those files used, so an imported request is
recognized.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Final

from newsroom.penfield_desk.claude_drafter import (
    EDITORIAL_SYSTEM_PROMPT,
    OUTPUT_SCHEMA,
    SYSTEM_PROMPT,
    ClaudeDrafter,
    DraftSource,
    build_user_message,
)

#: Where hand mode used to write prompt files: read only by the one-time import.
MANUAL_DIR: Final = Path(os.environ.get("MANUAL_DRAFT_DIR", "data/manual_drafts"))

REPORT: Final = "report"
EDITORIAL: Final = "editorial"
SYSTEM_PROMPTS: Final = {REPORT: SYSTEM_PROMPT, EDITORIAL: EDITORIAL_SYSTEM_PROMPT}


def has_api_key() -> bool:
    """A real key, not empty and not a redacted placeholder like sk-ant-..."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    return bool(key) and not key.endswith("...")


def request_id(lead_prompt: str, sources: list[DraftSource], kind: str = REPORT) -> str:
    """Name a request by what it sends. A report keeps the name it always had."""
    material = build_user_message(lead_prompt, sources)
    if kind != REPORT:
        material = f"{kind}\n{material}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def file_stem(lead_prompt: str, sources: list[DraftSource], kind: str = REPORT) -> str:
    """The name the old prompt file had: the request ID, prefixed for editorials."""
    rid = request_id(lead_prompt, sources, kind)
    return rid if kind == REPORT else f"{kind}-{rid}"


def render_prompt(
    lead_prompt: str,
    sources: list[DraftSource],
    system_prompt: str = SYSTEM_PROMPT,
) -> str:
    """The exact request, as one text to give Claude by hand."""
    return (
        f"{system_prompt}\n\n"
        "Reply with only one JSON object matching this schema: no prose before or "
        "after it, and no code fence.\n\n"
        f"{json.dumps(OUTPUT_SCHEMA, indent=2)}\n\n"
        f"{build_user_message(lead_prompt, sources)}\n"
    )


def drafter_for(kind: str) -> ClaudeDrafter | None:
    """The automatic drafter for a report or an editorial, or None with no key."""
    if kind not in SYSTEM_PROMPTS:
        raise ValueError(f"unknown draft kind {kind!r}")
    if has_api_key():
        return ClaudeDrafter(system_prompt=SYSTEM_PROMPTS[kind])
    return None


def default_drafter() -> ClaudeDrafter | None:
    """The automatic report drafter, or None when the step must be done by hand."""
    return drafter_for(REPORT)
