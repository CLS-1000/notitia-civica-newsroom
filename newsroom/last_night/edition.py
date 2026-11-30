"""Write one [World News Last Night... Ever] edition to the desk.

Order: the gates, then one fsynced line in the edition ledger, then the files.
Nothing here touches the ledger database or any publish path.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final

from newsroom.last_night import gates, render
from newsroom.last_night.drafter import Broadcast
from newsroom.last_night.material import Material

TIER: Final = "satire"
OUT_DIR: Final = Path("generated/last_night")
LEDGER: Final = "editions.jsonl"


class EditionError(RuntimeError):
    """The broadcast failed a gate; nothing was written."""


@dataclass(frozen=True, slots=True)
class Edition:
    edition_id: str
    html_path: Path
    script_path: Path
    json_path: Path
    audio_path: Path | None


def edition_id(now: datetime) -> str:
    return f"WNLNE-{now:%Y-%m-%d-%H%M}"


def _append_ledger(path: Path, line: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line, sort_keys=True, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def write(
    broadcast: Broadcast,
    material: Sequence[Material],
    now: datetime,
    out_dir: Path = OUT_DIR,
    *,
    audio: bool = False,
) -> Edition:
    """Gate the broadcast, log it, then write its page, script and audio."""
    problems = gates.check(broadcast, (item.record_id for item in material))
    if problems:
        raise EditionError("; ".join(problems))
    eid = edition_id(now)
    as_of = f"{now:%a %d %b %Y · %H:%M %Z}".strip()
    page = render.html(broadcast, material, eid, as_of)
    text = render.script(broadcast)
    record = broadcast.model_dump()
    _append_ledger(
        out_dir / LEDGER,
        {
            "edition_id": eid,
            "tier": TIER,
            "created_at": now.isoformat(),
            "record_ids": [s.record_id for s in broadcast.segments],
            "html_sha256": hashlib.sha256(page.encode()).hexdigest(),
            "script_sha256": hashlib.sha256(text.encode()).hexdigest(),
        },
    )
    stem = eid.lower()
    html_path = out_dir / f"{stem}.html"
    script_path = out_dir / f"{stem}.md"
    json_path = out_dir / f"{stem}.json"
    html_path.write_text(page, encoding="utf-8")
    script_path.write_text(text, encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {"edition_id": eid, "tier": TIER, **record}, indent=1, ensure_ascii=False
        ),
        encoding="utf-8",
    )
    audio_path = None
    if audio:
        from newsroom.audio_pipeline.brief_tts import build_briefing

        audio_path = build_briefing(text, out_dir, stem).audio_path
    return Edition(eid, html_path, script_path, json_path, audio_path)
