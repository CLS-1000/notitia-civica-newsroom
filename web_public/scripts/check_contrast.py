"""Fail if any text/background token pair in src/styles/tokens.css is below 4.5:1.

Reads the Public tokens (:root) and the Executive overrides
([data-theme="executive"]) and checks each pair below in both themes, so a
theme can no longer leave series badges or filter pills unreadable.

    python3 scripts/check_contrast.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Final

TOKENS: Final = Path(__file__).resolve().parent.parent / "src" / "styles" / "tokens.css"
MINIMUM: Final = 4.5
SERIES: Final = ("wsb", "narr-ops", "cib", "cong-int", "fin", "int")

PAIRS: Final = [
    ("ink-primary", "bg-paper"),
    ("ink-primary", "bg-card"),
    ("ink-muted", "bg-paper"),
    ("ink-muted", "bg-card"),
    ("ink-muted", "record-bg"),
    ("accent-civic", "bg-card"),
    ("accent-orange", "bg-card"),
    ("accent-orange", "bg-paper"),
    ("pill-ink", "pill-bg"),
    ("pill-active-ink", "pill-active-bg"),
    ("ink-masthead", "bg-masthead"),
    ("ink-masthead-muted", "bg-masthead"),
    ("tier-1", "tier-1-bg"),
    ("tier-2", "tier-2-bg"),
    ("tier-3", "tier-3-bg"),
    ("tier-4", "tier-4-bg"),
    ("verified", "verified-bg"),
    ("uncertain", "uncertain-bg"),
    ("retracted", "retracted-bg"),
    ("diff-del", "diff-del-bg"),
    ("diff-ins", "diff-ins-bg"),
    ("on-fill", "sample-bg"),
    *[("on-fill", f"series-{code}") for code in SERIES],
    *[(f"series-{code}-ink", "bg-paper") for code in SERIES],
    *[(f"series-{code}-ink", "bg-card") for code in SERIES],
]

_BLOCK = re.compile(r"(:root|\[data-theme=\"executive\"\])\s*\{(.*?)\n\}", re.DOTALL)
_DECL = re.compile(r"--nc-([a-z0-9-]+):\s*(#[0-9A-Fa-f]{6})\s*;")


def luminance(hex_color: str) -> float:
    channels = [int(hex_color[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def ratio(a: str, b: str) -> float:
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


def themes(css: str) -> dict[str, dict[str, str]]:
    blocks = {name: dict(_DECL.findall(body)) for name, body in _BLOCK.findall(css)}
    public = blocks[":root"]
    return {
        "public": public,
        "executive": {**public, **blocks['[data-theme="executive"]']},
    }


def main() -> int:
    failures: list[str] = []
    checked = 0
    for theme, tokens in themes(TOKENS.read_text(encoding="utf8")).items():
        for fg, bg in PAIRS:
            if fg not in tokens or bg not in tokens:
                failures.append(f"{theme}: --nc-{fg} or --nc-{bg} is missing")
                continue
            value = ratio(tokens[fg], tokens[bg])
            checked += 1
            if value < MINIMUM:
                failures.append(f"{theme}: --nc-{fg} on --nc-{bg} is {value:.2f}:1")
    if failures:
        print("\n".join(failures), file=sys.stderr)
        return 1
    print(f"contrast: {checked} pairs at or above {MINIMUM}:1 in both themes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
