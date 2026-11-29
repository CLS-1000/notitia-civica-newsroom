"""Exact facts for the shared engines, so their records get the code check too.

Living Folklore, Archaeology LiDAR and Esoteric Philosophy are shared with the
World State Brief, so this module does not change them. It reads each engine's
receipt as the Field Dossier stores it and returns the source-only claim the
verifier asks the model about, plus the exact values code must find in the
sealed sources first.

Each claim says only what the sealed sources show. The engine's interpretation
(a proposed mechanism, a tradition's date) stays in the record's finding but is
never put to the verifier as if a source said it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final

TEXT: Final = "@text"
Fact = tuple[str, str, str]


def _num(value: Any) -> str:
    """A number as the sealed JSON shows it: 125000, not 125000.0."""
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _text(value: Any) -> str:
    return " ".join(str(value).split()) if value not in (None, "") else ""


def _out(claim: str, facts: list[Fact], *, fully: bool) -> dict[str, Any]:
    if not facts:
        return {}
    return {
        "verifier_claim": claim,
        "verifier_facts": [list(item) for item in facts],
        "claim_fully_checked": fully,
    }


def _site_name(location: str, excerpt: str) -> str:
    """The site as printed: the engine stores 'Site in Town, State' or 'Site, State'."""
    folded = excerpt.casefold()
    candidates = (location.split(" in ", 1)[0], location.rsplit(", ", 1)[0])
    found = [item.strip() for item in candidates if item.strip().casefold() in folded]
    return max(found, key=len) if found else ""


def folklore_facts(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """The site and each passage must be in the sealed pages.

    Whether a passage reports a fatal disaster is a reading of the text, so the
    model still decides it; the claim is never fully checked in code.
    """
    pages = [p for p in receipt.get("archival_pages") or [] if isinstance(p, dict)]
    if not pages:
        return {}
    first = pages[0]
    excerpt = _text(first.get("excerpt"))
    site = _site_name(_text(receipt.get("site")), excerpt)
    event = _text(first.get("event")) or "disaster"
    facts: list[Fact] = []
    if site:
        facts.append(("site", TEXT, site))
    facts.extend(
        ("passage", TEXT, _text(page.get("excerpt")))
        for page in pages
        if _text(page.get("excerpt"))
    )
    named = site or "the site"
    claim = f"A newspaper passage names {named} beside a fatal {event}."
    return _out(claim, facts, fully=False)


def archaeology_facts(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """The lidar catalog entry, and the nearest MRDS record's fields, exactly."""
    raster = _text(receipt.get("lidar_raster"))
    cell = _num(receipt.get("lidar_cell_m"))
    facts: list[Fact] = []
    parts: list[str] = []
    if raster and raster != "None":
        facts.append(("lidar raster", "Name", raster))
        if cell:
            facts.append(("cell size", "LowPS", cell))
            parts.append(
                f"The USGS 3DEP catalog lists lidar raster {raster} at {cell} m cells"
            )
        else:
            parts.append(f"The USGS 3DEP catalog lists lidar raster {raster}")
    mineral = receipt.get("nearest_mineral_record")
    if isinstance(mineral, dict):
        commodity = _text(mineral.get("primary_commodity"))
        status = _text(mineral.get("development_status"))
        district = _text(mineral.get("mining_district"))
        said: list[str] = []
        if commodity:
            facts.append(("commodity", "commod", commodity))
            said.append(f"primary commodity {commodity}")
        if status:
            facts.append(("development status", "dev_st", status))
            said.append(f"development status {status}")
        if district:
            facts.append(("district", "district", district))
            said.append(f"the {district} district")
        if said:
            parts.append("the USGS MRDS record lists " + ", ".join(said))
    claim = "; ".join(parts) + "." if parts else ""
    return _out(claim, facts, fully=True)


def esoteric_facts(receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Words on the movement's own page, its registry entry and IRS filing, exactly."""
    facts: list[Fact] = []
    parts: list[str] = []
    terms: list[str] = []
    for lineage in receipt.get("lineages") or []:
        if isinstance(lineage, dict):
            for term in lineage.get("terms_in_self_description") or []:
                if _text(term) and _text(term) not in terms:
                    terms.append(_text(term))
    if terms:
        facts.extend(("term", TEXT, term) for term in terms)
        quoted = ", ".join(f"“{term}”" for term in terms)
        parts.append(f"The movement's own published page uses the words {quoted}")
    registered = receipt.get("state_registration")
    if isinstance(registered, dict) and _text(registered.get("registry_number")):
        number = _text(registered["registry_number"])
        facts.append(("registry number", "registry_number", number))
        said = f"the state business registry lists registry number {number}"
        if _text(registered.get("entity_type")):
            kind = _text(registered["entity_type"])
            facts.append(("entity type", "entity_type", kind))
            said += f" as {kind}"
        if _text(registered.get("registered")):
            day = _text(registered["registered"])
            facts.append(("registered", "registry_date", day))
            said += f", registered {day}"
        parts.append(said)
    irs = receipt.get("irs")
    if isinstance(irs, dict) and irs.get("ein"):
        ein = _num(irs["ein"])
        facts.append(("EIN", "ein", ein))
        said = f"its IRS record has EIN {ein}"
        year = _num(irs.get("latest_990_year"))
        revenue = _num(irs.get("revenue"))
        if year:
            facts.append(("tax year", "tax_prd_yr", year))
            said += f", with a {year} filing"
            if revenue:
                facts.append(("revenue", "totrevenue", revenue))
                said += f" reporting revenue of {revenue}"
        parts.append(said)
    claim = "; ".join(parts) + "." if parts else ""
    return _out(claim, facts, fully=True)


BUILDERS: Final[Mapping[str, Callable[[Mapping[str, Any]], dict[str, Any]]]] = {
    "ubik_spectral": folklore_facts,
    "trantor_antiquity": archaeology_facts,
    "gnosis_mystic": esoteric_facts,
}


def engine_facts(adapter_name: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
    """Verifier claim and facts for a shared engine's receipt, or {} for others."""
    build = BUILDERS.get(adapter_name)
    return build(receipt) if build else {}
