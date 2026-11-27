"""What each Field Dossier beat is called and which guardrails it carries.

Standard library only, so the edge gateway can label dossiers without
importing any collector or engine code. field_dossier.beats builds the
producers on top of this table.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

ANOMALY_BANNER: Final = (
    "SOCIOLOGY & ANOMALY TELEMETRY — SEPARATE FROM PHYSICAL-EVENT PROOF"
)
CULTURAL_BANNER: Final = "SOCIOLOGY & CULTURAL TELEMETRY — ARCHIVAL / TESTIMONY RECORD"
SYMBOLIC_BANNER: Final = "SYMBOLIC & SYSTEM REFERENCE — NON-EMPIRICAL TELEMETRY"


@dataclass(frozen=True, slots=True)
class BeatInfo:
    slug: str
    title: str
    banner: str = ""
    redact_sensitive_coords: bool = False


CATALOG: Final = (
    BeatInfo("geology_mining", "Geology, Gold Prospecting & Mines"),
    BeatInfo("ghost_towns_trails", "Ghost Towns, Historical Hikes & Landmarks"),
    BeatInfo(
        "sacred_heritage",
        "Native American Sacred Sites & Cultural Heritage",
        redact_sensitive_coords=True,
    ),
    BeatInfo("uap_ancient", "UFOs, Abductions & Ancient Ruins", ANOMALY_BANNER),
    BeatInfo(
        "folklore_haunted", "Haunted Places, Folklore & Mystical Lore", CULTURAL_BANNER
    ),
    BeatInfo("esoteric_systems", "Astrology, Tarot & Human Design", SYMBOLIC_BANNER),
)

INFO_BY_SLUG: Final = {item.slug: item for item in CATALOG}
