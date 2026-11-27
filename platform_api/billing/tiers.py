"""The three tiers. A tier is only ever read from the database, never from a client."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

BRIEF_HEADLINES: Final = "briefs.headlines"
BRIEF_FULL: Final = "briefs.full"
CIVIC_TRACKER: Final = "civic.tracker_basic"
CIVIC_GRAPH: Final = "civic.graph"
DOSSIER_SAMPLES: Final = "dossiers.delayed_samples"
DOSSIER_ALL: Final = "dossiers.all_channels"
FEED_PROMPT: Final = "dossiers.feed_prompt"
BROADSHEET_PDF: Final = "dossiers.pdf"
RECEIPTS_FULL: Final = "receipts.full"
WATCHES: Final = "watches"
DAILY_DELIVERY: Final = "delivery.daily"
API_JSON: Final = "api.json"
API_STIX: Final = "api.stix"


@dataclass(frozen=True, slots=True)
class Tier:
    slug: str
    name: str
    price_usd_month: int
    entitlements: frozenset[str]


_FREE: Final = frozenset({BRIEF_HEADLINES, CIVIC_TRACKER, DOSSIER_SAMPLES})
_PRO: Final = _FREE | {
    BRIEF_FULL,
    CIVIC_GRAPH,
    DOSSIER_ALL,
    FEED_PROMPT,
    BROADSHEET_PDF,
    RECEIPTS_FULL,
}
_TEAM: Final = _PRO | {WATCHES, DAILY_DELIVERY, API_JSON, API_STIX}

TIERS: Final = {
    "free": Tier("free", "Reader", 0, _FREE),
    "pro": Tier("pro", "Pro Researcher", 49, _PRO),
    "team": Tier("team", "Desk / Team", 149, _TEAM),
}


def tier_for(slug: str) -> Tier:
    """The tier for a stored slug; anything unknown is treated as free."""
    return TIERS.get(slug, TIERS["free"])
