"""Print and read-aloud forms of a [World News Last Night... Ever] broadcast.

The page is the house broadsheet (pearl paper, double rule, ruled columns) with
a satire banner on it; the script is plain Markdown for brief_tts. Titles are
bracketed by house rule; the broadcast's text is never changed by layout.
"""

from __future__ import annotations

from collections.abc import Sequence
from html import escape
from typing import Final

from field_dossier.titles import bracket
from newsroom.last_night.drafter import Broadcast
from newsroom.last_night.material import Material

SHOW: Final = "World News Last Night... Ever"
BANNER: Final = "SATIRE · DESK ONLY · NOT NEWS · NOTHING HERE IS A FACT"

CSS: Final = """
:root{color-scheme:light}*{box-sizing:border-box}
body{margin:0;background:#F7F4EC;color:#1C1A17;font:17px/1.6 "Libre Caslon Text",Charter,Georgia,serif}
.page{max-width:1180px;margin:0 auto;padding:clamp(18px,3vw,44px) max(5vw,16px)}
.mast{text-align:center}.org,.ed,.src{font:13px/1.5 "IBM Plex Mono",ui-monospace,monospace}
.org{letter-spacing:.22em}.ed,.src{color:#5C564C}
h1{font:900 clamp(30px,5.4vw,58px)/1.02 "Playfair Display",Georgia,serif;margin:10px 0 8px}
.dbl{border-top:3px double #1C1A17;border-bottom:1px solid #1C1A17;height:6px;margin:14px 0 8px}
.banner{background:#1C1A17;color:#F7F4EC;text-align:center;font:600 12px/1 "IBM Plex Mono",monospace;
 letter-spacing:.16em;padding:8px}
.hed{font:700 clamp(24px,3.2vw,36px)/1.12 "Playfair Display",Georgia,serif;text-align:center;margin:22px auto 10px;max-width:30ch}
.open{font-size:19px;font-style:italic;text-align:center;max-width:62ch;margin:0 auto 20px}
.cols{columns:3 300px;column-gap:36px;column-rule:1px solid #1C1A17;border-top:1px solid #1C1A17;padding-top:14px}
section{break-inside:avoid;margin-bottom:18px}
h2{font:700 20px/1.2 "Playfair Display",Georgia,serif;margin:0 0 4px}
p{margin:0 0 .7em;text-align:justify;hyphens:auto}
.off{border-top:3px double #1C1A17;margin-top:10px;padding-top:12px;text-align:center;font-style:italic}
"""


def html(
    broadcast: Broadcast, material: Sequence[Material], edition_id: str, as_of: str
) -> str:
    by_id = {item.record_id: item for item in material}
    segments = []
    for segment in broadcast.segments:
        lead = by_id.get(segment.record_id)
        where = f"{lead.family} · {lead.adapter}" if lead else "unknown lead"
        body = "".join(f"<p>{escape(text)}</p>" for text in segment.narrative)
        segments.append(
            f"<section><h2>{escape(bracket(segment.title))}</h2>{body}"
            f'<div class="src">Riffing on {escape(segment.record_id)} · {escape(where)}</div>'
            "</section>"
        )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(bracket(SHOW))} · {escape(edition_id)}</title>
<link href="https://fonts.googleapis.com/css2?family=Libre+Caslon+Text:ital,wght@0,400;0,700;1,400&family=Playfair+Display:wght@700;900&family=IBM+Plex+Mono:wght@400;600&display=swap" rel="stylesheet">
<style>{CSS}</style></head><body><div class="page">
<header class="mast">
 <div class="org">NOTITIA CIVICA NEWSROOM</div>
 <h1>{escape(bracket(SHOW))}</h1>
 <div class="ed">As of {escape(as_of)} · Edition ID {escape(edition_id)}</div>
 <div class="dbl"></div>
 <div class="banner">{BANNER}</div>
</header>
<div class="hed">{escape(bracket(broadcast.title))}</div>
<p class="open">{escape(broadcast.cold_open)}</p>
<div class="cols">{"".join(segments)}</div>
<p class="off">{escape(broadcast.sign_off)}</p>
</div></body></html>
"""


def script(broadcast: Broadcast) -> str:
    """The broadcast as Markdown, in reading order, for brief_tts."""
    parts = [f"# {bracket(SHOW)}", broadcast.title + ".", broadcast.cold_open]
    for segment in broadcast.segments:
        parts.append(f"## {bracket(segment.title)}")
        parts.extend(segment.narrative)
    parts.append(broadcast.sign_off)
    return "\n\n".join(parts) + "\n"
