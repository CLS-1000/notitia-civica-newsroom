"""Field Dossier producers: new adapters for the physical beats, bridges to the engines.

New adapters, for beats no engine covered yet. Each is a BaseAdapter, so it
inherits the newsroom's User-Agent, exponential backoff on 429/5xx, the
SQLite request spool, and SHA-256 sealing through harlan_eternity.custody:

- GeologyMiningAdapter: USGS MRDS (WFS + per-record JSON with PLSS), BLM MLRS
  mining claims (nlsdbpubgis.blm.gov, case serial and data-quality flag), the
  USGS earthquake catalog, and USGS HANS volcano notices (Cascades).
- HistoricPlacesAdapter: USGS GNIS historical populated places and NPS NRHP
  historic districts (ArcGIS), each NRHP row linked to its NARA nomination and
  NPGallery file.
- SacredHeritageAdapter: NPS NRHP listings whose names mark tribal or
  archaeological heritage, fetched without geometry.
- NpsCoversAdapter: the NPS Multiple Property (MPDF) cover-sheet spreadsheet,
  read with the standard library. Rows flagged Restricted Address are skipped.
- NaraCatalogAdapter: NARA catalog v2, Record Group 75, unrestricted
  descriptions only. It needs NARA_API_KEY; without it the source is reported
  as not configured.
- ArchiveSearchAdapter: Chronicling America pages through the loc.gov API,
  reusing the Ubik Spectral engine's search URL, full-text resolver and LCCN
  check, so there is one Chronicling America client in the repo.

Engine bridges. The UAP, folklore, esoteric and archaeology engines are run
as they are, with their own fetchers, schemas and quarantine receipts. Their
lead packets are converted to TangibleRecords here, and nothing else.
"""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, ClassVar, Final
from urllib.parse import urlencode, urljoin
from xml.etree import ElementTree

import httpx

from field_dossier.engine_facts import engine_facts
from field_dossier.records import EvidencePackage, TangibleRecord, record_id_for
from newsroom.harlan_eternity.custody import CustodyError, seal_local_file
from spec1_bridge.adapters.archaeology_lidar import (
    MRDS_HOST,
    MRDS_WFS,
    MineralDetail,
    MineralRecord,
    mineral_detail,
    mineral_phrase,
    parse_mrds_gml,
)
from spec1_bridge.adapters.base_adapter import (
    BaseAdapter,
    EvidenceTarget,
    PollError,
    PollRequest,
    RequestSpool,
    host_of,
    normalize_whitespace,
    render_prompt,
)
from spec1_bridge.adapters.living_folklore import (
    ARCHIVE_KIND,
    ARCHIVE_TIER,
    CHRONAM_SEARCH,
    FULLTEXT_HOST,
    fulltext_url,
    lccn_of,
    page_text,
)
from spec1_bridge.contracts import SourceArtifact, Spec1LeadPacket

logger = logging.getLogger(__name__)

PRIMARY: Final = "tier_1_primary"
INSTITUTIONAL: Final = "tier_2_institutional"
UNVERIFIED: Final = "tier_4_unverified"

USGS_EVENTS: Final = "https://earthquake.usgs.gov/fdsnws/event/1/query"
USGS_EVENT_PAGE: Final = "https://earthquake.usgs.gov/earthquakes/eventpage/"
HANS_ELEVATED: Final = (
    "https://volcanoes.usgs.gov/hans-public/api/volcano/getElevatedVolcanoes"
)
BLM_MLRS: Final = "https://nlsdbpubgis.blm.gov/arcgis/rest/services/Mining_Claims/MiningClaims/MapServer"
BLM_MLRS_ACTIVE_LAYER: Final = 0
GNIS_HISTORICAL: Final = (
    "https://carto.nationalmap.gov/arcgis/rest/services/geonames/MapServer/12/query"
)
NRHP_POINTS: Final = (
    "https://mapservices.nps.gov/arcgis/rest/services/cultural_resources/"
    "nrhp_locations/MapServer/0/query"
)
NPGALLERY_NRIS: Final = "https://npgallery.nps.gov/AssetDetail/NRIS/"
NPS_DOWNLOADS: Final = (
    "https://www.nps.gov/subjects/nationalregister/data-downloads.htm"
)
NARA_SEARCH: Final = "https://catalog.archives.gov/api/v2/records/search"
NARA_RECORD_PAGE: Final = "https://catalog.archives.gov/id/"

OREGON_BBOX: Final = (-124.7, 41.9, -116.4, 46.3)  # west, south, east, north
QUAKE_DAYS: Final = 30
QUAKE_MIN_MAGNITUDE: Final = "2.5"
QUAKE_LIMIT: Final = "15"
MRDS_PER_DISTRICT: Final = 4
MLRS_PER_DISTRICT: Final = 3
MLRS_HALF_WIDTH: Final = 0.02
GNIS_PER_COUNTY: Final = 3
ARCHIVE_PAGES_PER_QUERY: Final = 3
ARCHIVE_CONTEXT_CHARS: Final = 260
NARA_ROWS: Final = 8

# Claim type codes in the BLM MLRS case data (CSE_TYPE_NR).
CLAIM_TYPES: Final = {
    "384101": "lode",
    "384201": "placer",
    "384301": "mill site",
    "384401": "tunnel site",
}
PRECIOUS_CODES: Final = frozenset({"AU", "AG"})


# --- Shared description -----------------------------------------------------


@dataclass(frozen=True, slots=True)
class Description:
    """What a lead says, in the fields the broadsheet prints."""

    title: str
    finding: str
    reference: str
    signal: str
    open_question: str
    records_to_pull: tuple[str, ...]
    location: str = ""
    record_date: str = ""
    verifier_source: str = ""
    # What the verifier checks: only facts the source record states, without the
    # desk's own framing (search areas, districts, "historic"). Empty: the finding.
    verifier_claim: str = ""
    # (label, field key, value) the verifier checks exactly against the sealed
    # record before asking the model. A key matches a field path suffix; "a|b"
    # accepts either field.
    verifier_facts: tuple[tuple[str, str, str], ...] = ()
    # True when verifier_facts check the whole claim, so a pass in code fully
    # establishes it: such a record the model will not confirm is code_verified.
    claim_fully_checked: bool = False

    def as_receipt(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "finding": self.finding,
            "reference": self.reference,
            "signal": self.signal,
            "open_question": self.open_question,
            "records_to_pull": list(self.records_to_pull),
            "location": self.location,
            "record_date": self.record_date,
            "verifier_source": self.verifier_source,
            "verifier_claim": self.verifier_claim,
            "verifier_facts": [list(item) for item in self.verifier_facts],
            "claim_fully_checked": self.claim_fully_checked,
        }


Fact = tuple[str, str, str]


def claim_from(source: str, facts: Sequence[Fact]) -> str:
    """'USGS MRDS record: dep_id 1; development status Past Producer.', or ''."""
    if not facts:
        return ""  # nothing to check exactly: the verifier falls back to the finding
    return (
        f"{source}: " + "; ".join(f"{label} {value}" for label, _, value in facts) + "."
    )


def present_facts(
    source_key: str, pairs: Sequence[tuple[str, str]], row: Mapping[str, Any]
) -> tuple[Fact, ...]:
    """(label, key, value) for each field the row actually holds."""
    prefix = f"{source_key}." if source_key else ""
    return tuple(
        (label, f"{prefix}{key}", text(row.get(key)))
        for label, key in pairs
        if text(row.get(key))
    )


def nrhp_facts(attrs: Mapping[str, Any], *, with_city: bool = True) -> tuple[Fact, ...]:
    """National Register fields a listing's finding rests on. Never coordinates."""
    pairs = [("NRIS reference", "NRIS_Refnum"), ("name", "RESNAME")]
    if with_city:
        pairs.append(("city", "City"))
    pairs += [
        ("county", "County"),
        ("resource type", "ResType"),
        ("certified", "CertDate"),
    ]
    return present_facts("attributes", pairs, attrs)


def mrds_facts(
    mineral: MineralRecord, detail: MineralDetail | None
) -> tuple[Fact, ...]:
    """The MRDS fields a finding rests on, each to be found in the sealed record."""
    facts: list[Fact] = [("dep_id", "deposits.dep_id", mineral.dep_id)]
    if mineral.site_name:
        facts.append(("site name", "name.name", mineral.site_name))
    status = (detail.dev_status if detail is not None else "") or mineral.dev_status
    if status:
        facts.append(("development status", "deposits.dev_st", status))
    if detail is not None:
        if detail.commodity:
            facts.append(("commodity", "commodity.commod", detail.commodity))
        if detail.deposit_type and detail.deposit_type != "unknown":
            facts.append(
                (
                    "deposit or operation type",
                    "deposits.dep_tp|deposits.oper_tp",
                    detail.deposit_type,
                )
            )
        if detail.discovered:
            facts.append(("discovered", "deposits.disc_yr", str(detail.discovered)))
    return tuple(facts)


def mlrs_facts(attrs: dict[str, Any]) -> tuple[Fact, ...]:
    """The BLM MLRS fields a finding rests on, each to be found in the sealed record."""
    facts: list[Fact] = [("case", "attributes.CSE_NR", text(attrs.get("CSE_NR")))]
    for label, key in (
        ("name", "CSE_NAME"),
        ("product", "BLM_PROD"),
        ("case type code", "CSE_TYPE_NR"),
        ("disposition", "CSE_DISP"),
    ):
        value = text(attrs.get(key))
        if value:
            facts.append((label, f"attributes.{key}", value))
    located = esri_date(attrs.get("LOC_DT"))
    if located:
        facts.append(("location date", "attributes.LOC_DT", located))
    return tuple(facts)


class DescribedAdapter(BaseAdapter):
    """A BaseAdapter whose receipt and prompt both come from describe()."""

    evidence_kinds: ClassVar[frozenset[str]] = frozenset()
    evidence_hosts: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.collection_errors: list[str] = []

    def describe(self, record: dict[str, Any]) -> Description:
        raise NotImplementedError

    def receipt_details(self, record: dict[str, Any]) -> dict[str, Any]:
        return {"detector": self.adapter_name, **self.describe(record).as_receipt()}

    def verify_evidence_bar(self, artifacts: list[SourceArtifact]) -> bool:
        return any(
            item.metadata.get("kind") in self.evidence_kinds
            and host_of(item.origin_url) in self.evidence_hosts
            for item in artifacts
        )

    def default_public_question(self, record: dict[str, Any]) -> str:
        return self.describe(record).open_question

    def default_public_interest_reason(self, record: dict[str, Any]) -> str:
        return self.describe(record).finding

    def build_paste_ready_prompt(
        self, record: dict[str, Any], artifacts: list[SourceArtifact]
    ) -> str:
        info = self.describe(record)
        return render_prompt(
            f"{self.subject_domain.replace('_', ' ').title()}: {info.title}",
            {
                "Finding": info.finding,
                "Reference": info.reference,
                "Location": info.location or "withheld",
                "Records to pull": "; ".join(info.records_to_pull),
            },
            artifacts,
            info.open_question,
        )

    def record_timestamp(self, raw_record: dict[str, Any]) -> datetime:
        return self._clock()

    def _note_error(self, where: str, error: Exception) -> None:
        message = f"{where}: {error}"
        logger.warning("%s: %s", self.adapter_name, message)
        self.collection_errors.append(message)

    def _get_json(self, url: str, params: dict[str, str] | None = None) -> Any:
        response = self._get(url, params)
        try:
            return response.json()
        except ValueError as error:
            raise PollError(f"invalid JSON: {error}", retryable=True) from error


def arcgis_query(base: str, params: Mapping[str, str]) -> str:
    """A full ArcGIS query URL, with its query in a fixed order."""
    return f"{base}?{urlencode(sorted({'f': 'json', **params}.items()))}"


def features(payload: Any) -> list[dict[str, Any]]:
    rows = payload.get("features", []) if isinstance(payload, dict) else []
    return (
        [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    )


def attributes_of(feature: dict[str, Any]) -> dict[str, Any]:
    found = feature.get("attributes")
    return found if isinstance(found, dict) else {}


def text(value: Any) -> str:
    return normalize_whitespace(str(value)) if value is not None else ""


def esri_date(value: Any) -> str:
    """An ArcGIS date (epoch milliseconds or a string) as YYYY-MM-DD, or ''."""
    if isinstance(value, int | float) and value > 0:
        return datetime.fromtimestamp(value / 1000, UTC).date().isoformat()
    found = re.match(r"\d{4}-\d{2}(?:-\d{2})?", text(value))
    return found.group() if found else ""


def sql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


# --- geology_mining -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class District:
    """A historic Oregon mining district, as a search box around its town."""

    key: str
    name: str
    county: str
    latitude: float
    longitude: float
    half_width: float = 0.06

    def envelope(self, half_width: float | None = None) -> str:
        w = self.half_width if half_width is None else half_width
        return (
            f"{self.longitude - w:.4f},{self.latitude - w:.4f},"
            f"{self.longitude + w:.4f},{self.latitude + w:.4f}"
        )


# Town centres for the search boxes; the boxes are search areas, not boundaries.
OREGON_GOLD_DISTRICTS: Final = (
    District("sumpter", "Sumpter / Cracker Creek", "Baker", 44.751, -118.203),
    District("granite", "Granite", "Grant", 44.810, -118.418),
    District("cornucopia", "Cornucopia", "Baker", 45.001, -117.197),
    District("jacksonville", "Jacksonville", "Jackson", 42.313, -122.967),
    District("bohemia", "Bohemia", "Lane", 43.580, -122.650),
)


def plss_reference(value: Any) -> str:
    """'T9S R38E Sec 30, Willamette Meridian' from an MRDS plss_coordinates block."""
    rows = value if isinstance(value, list) else [value]
    for row in rows:
        if not isinstance(row, dict) or not row.get("township"):
            continue

        def part(raw: Any) -> str:
            found = re.match(r"0*(\d+)\s*([NSEW])", text(raw))
            return f"{found.group(1)}{found.group(2)}" if found else text(raw)

        township, range_ = part(row.get("township")), part(row.get("range"))
        section = text(row.get("section")).lstrip("0")
        meridian = text(row.get("meridian"))
        reference = f"T{township} R{range_}"
        if section:
            reference += f" Sec {section}"
        return f"{reference}, {meridian} Meridian" if meridian else reference
    return ""


def first_reference(value: Any) -> str:
    rows = value if isinstance(value, list) else [value]
    for row in rows:
        if isinstance(row, dict) and text(row.get("refs")):
            return text(row.get("refs"))
    return ""


class GeologyMiningAdapter(DescribedAdapter):
    adapter_name = "field_geology_mining"
    subject_domain = "geology_mining"
    evidence_kinds = frozenset(
        {"mrds_record_json", "usgs_event_geojson", "blm_mlrs_case", "usgs_hans_notice"}
    )
    evidence_hosts = frozenset(
        {MRDS_HOST, "earthquake.usgs.gov", "nlsdbpubgis.blm.gov", "volcanoes.usgs.gov"}
    )

    def __init__(
        self, districts: Sequence[District] = OREGON_GOLD_DISTRICTS, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._districts = tuple(districts)

    def poll_requests(self) -> list[PollRequest]:
        west, south, east, north = OREGON_BBOX
        start = (self._clock() - timedelta(days=QUAKE_DAYS)).date().isoformat()
        requests = [
            PollRequest(
                "quakes",
                USGS_EVENTS,
                {
                    "format": "geojson",
                    "minlatitude": str(south),
                    "maxlatitude": str(north),
                    "minlongitude": str(west),
                    "maxlongitude": str(east),
                    "minmagnitude": QUAKE_MIN_MAGNITUDE,
                    "starttime": start,
                    "orderby": "magnitude",
                    "limit": QUAKE_LIMIT,
                },
            )
        ]
        requests.extend(
            PollRequest(
                f"mlrs:{district.key}",
                f"{BLM_MLRS}/{BLM_MLRS_ACTIVE_LAYER}/query",
                {
                    # Spatial only: BLM's server stalls on attribute filters and
                    # server-side ordering, so the box is small and sorting is ours.
                    "f": "json",
                    "geometry": district.envelope(MLRS_HALF_WIDTH),
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                    "outFields": (
                        "OBJECTID,CSE_NR,LEG_CSE_NR,CSE_NAME,CSE_DISP,"
                        "CSE_TYPE_NR,BLM_PROD,QLTY,LOC_DT,MC_PATENTED"
                    ),
                    "returnGeometry": "false",
                },
            )
            for district in self._districts
        )
        return requests

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return features(payload)

    def _district(self, key: str) -> District:
        return next(item for item in self._districts if item.key == key)

    def assemble_records(
        self, items: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = [
            {"kind": "quake", "feature": row} for row in items.get("quakes", [])
        ]
        for district in self._districts:
            claims = [
                attributes_of(row) for row in items.get(f"mlrs:{district.key}", [])
            ]
            claims = [item for item in claims if text(item.get("CSE_NR"))]
            # Open cases first, then by case serial, so the pick is deterministic.
            claims.sort(
                key=lambda item: (
                    text(item.get("CSE_DISP")).casefold() == "closed",
                    text(item.get("CSE_NR")),
                )
            )
            records.extend(
                {"kind": "mlrs", "district": district, "attributes": item}
                for item in claims[:MLRS_PER_DISTRICT]
            )
            records.extend(
                {"kind": "mrds", "district": district, "mineral": mineral}
                for mineral in self._mrds(district)
            )
        records.extend({"kind": "volcano", "notice": row} for row in self._hans())
        return records

    def _mrds(self, district: District) -> list[MineralRecord]:
        try:
            response = self._get(
                MRDS_WFS,
                {
                    "service": "WFS",
                    "version": "1.1.0",
                    "request": "GetFeature",
                    "typeName": "mrds",
                    "bbox": district.envelope(),
                    "maxFeatures": "200",
                },
            )
            found = parse_mrds_gml(response.content)
        except (PollError, ValueError) as error:
            self._note_error(f"MRDS {district.name}", error)
            return []
        rank = {"Past Producer": 0, "Producer": 1, "Prospect": 2, "Occurrence": 3}
        precious = [item for item in found if PRECIOUS_CODES.intersection(item.codes)]
        precious.sort(key=lambda item: (rank.get(item.dev_status, 9), item.dep_id))
        return precious[:MRDS_PER_DISTRICT]

    def _hans(self) -> list[dict[str, Any]]:
        try:
            rows = self._get_json(HANS_ELEVATED)
        except PollError as error:
            self._note_error("USGS HANS", error)
            return []
        if not isinstance(rows, list):
            return []
        return [
            row
            for row in rows
            if isinstance(row, dict) and text(row.get("obs_abbr")).lower() == "cvo"
        ]

    def record_key(self, raw_record: dict[str, Any]) -> str:
        kind = raw_record["kind"]
        if kind == "quake":
            return f"quake:{raw_record['feature'].get('id')}"
        if kind == "mlrs":
            return f"mlrs:{raw_record['attributes'].get('CSE_NR')}"
        if kind == "mrds":
            return f"mrds:{raw_record['mineral'].dep_id}"
        return f"hans:{raw_record['notice'].get('notice_identifier')}"

    def record_timestamp(self, raw_record: dict[str, Any]) -> datetime:
        if raw_record["kind"] == "quake":
            millis = raw_record["feature"].get("properties", {}).get("time")
            if isinstance(millis, int | float):
                return datetime.fromtimestamp(millis / 1000, UTC)
        return self._clock()

    def enrich_record(self, raw_record: dict[str, Any]) -> dict[str, Any]:
        if raw_record["kind"] != "mrds":
            return raw_record
        mineral: MineralRecord = raw_record["mineral"]
        payload = self._get_json(mineral.json_url)
        props = payload.get("properties", {}) if isinstance(payload, dict) else {}
        return {
            **raw_record,
            "detail": mineral_detail(payload),
            "plss": plss_reference(props.get("plss_coordinates")),
            "bibliography": first_reference(props.get("bib_references")),
        }

    def compute_signal_score(self, raw_record: dict[str, Any]) -> float:
        kind = raw_record["kind"]
        if kind == "quake":
            magnitude = raw_record["feature"].get("properties", {}).get("mag")
            return min(95.0, 40.0 + 8.0 * float(magnitude or 0.0))
        if kind == "mrds":
            status = raw_record["mineral"].dev_status
            return {"Past Producer": 72.0, "Producer": 70.0}.get(status, 48.0)
        if kind == "mlrs":
            return 50.0
        return 70.0

    def evidence_targets(self, raw_record: dict[str, Any]) -> list[EvidenceTarget]:
        kind = raw_record["kind"]
        if kind == "quake":
            props = raw_record["feature"].get("properties", {})
            return [
                EvidenceTarget(
                    str(props.get("detail")),
                    PRIMARY,
                    "usgs_event_geojson",
                    excerpt=text(props.get("title")) or None,
                )
            ]
        if kind == "mrds":
            mineral: MineralRecord = raw_record["mineral"]
            return [
                EvidenceTarget(
                    mineral.json_url,
                    PRIMARY,
                    "mrds_record_json",
                    excerpt=mineral.site_name or None,
                    metadata={"dep_id": mineral.dep_id},
                )
            ]
        if kind == "mlrs":
            attrs = raw_record["attributes"]
            url = arcgis_query(
                f"{BLM_MLRS}/{BLM_MLRS_ACTIVE_LAYER}/query",
                {
                    "where": f"OBJECTID = {int(attrs['OBJECTID'])}",
                    "outFields": "*",
                    "returnGeometry": "false",
                },
            )
            return [
                EvidenceTarget(
                    url,
                    PRIMARY,
                    "blm_mlrs_case",
                    excerpt=text(attrs.get("CSE_NR")) or None,
                    metadata={"case_serial": text(attrs.get("CSE_NR"))},
                )
            ]
        notice = raw_record["notice"]
        return [
            EvidenceTarget(
                HANS_ELEVATED,
                PRIMARY,
                "usgs_hans_notice",
                excerpt=text(notice.get("volcano_name")) or None,
            )
        ]

    def describe(self, record: dict[str, Any]) -> Description:
        kind = record["kind"]
        if kind == "quake":
            return self._describe_quake(record["feature"])
        if kind == "mrds":
            return self._describe_mrds(record)
        if kind == "mlrs":
            return self._describe_mlrs(record["district"], record["attributes"])
        return self._describe_volcano(record["notice"])

    def _describe_quake(self, feature: dict[str, Any]) -> Description:
        props = feature.get("properties", {})
        coords = feature.get("geometry", {}).get("coordinates") or [None, None, None]
        when = self.record_timestamp({"kind": "quake", "feature": feature})
        event_id = text(feature.get("id"))
        location = ""
        if coords[0] is not None and coords[1] is not None:
            location = f"{coords[1]:.3f}, {coords[0]:.3f}; depth {coords[2]:.1f} km"
        return Description(
            title=text(props.get("title")) or f"USGS event {event_id}",
            finding=(
                f"USGS recorded a magnitude {props.get('mag')} "
                f"({props.get('magType')}) earthquake {text(props.get('place'))} "
                f"at {when.strftime('%Y-%m-%d %H:%M UTC')}."
            ),
            reference=f"USGS ComCat event {event_id} · network {props.get('net')}",
            signal="SEISMIC_EVENT",
            open_question=(
                "Which mapped fault or volcanic system does this event sit on, and "
                "has DOGAMI assessed its hazard?"
            ),
            records_to_pull=(
                f"{USGS_EVENT_PAGE}{event_id}",
                "DOGAMI seismic hazard and fault maps for the epicentral county",
            ),
            location=location,
            record_date=when.date().isoformat(),
            verifier_facts=tuple(
                item
                for item in (
                    ("magnitude", "properties.mag", text(props.get("mag"))),
                    ("place", "properties.place", text(props.get("place"))),
                    ("time", "properties.time", when.strftime("%Y-%m-%d %H:%M")),
                )
                if item[2]
            ),
        )

    def _describe_mrds(self, record: dict[str, Any]) -> Description:
        mineral: MineralRecord = record["mineral"]
        district: District = record["district"]
        detail = record.get("detail")
        phrase = mineral_phrase(detail) if detail is not None else "a mineral site"
        named = mineral.site_name or f"MRDS site {mineral.dep_id}"
        plss = record.get("plss", "")
        reference = f"MRDS dep_id {mineral.dep_id}"
        if plss:
            reference = f"{plss} · {reference}"
        bibliography = record.get("bibliography", "")
        pulls = [
            f"{mineral.json_url}",
            f"BLM MLRS claims covering {plss or district.name}",
            f"DOGAMI bulletins on the {district.name} district, {district.county} County",
        ]
        if bibliography:
            pulls.insert(1, f"MRDS cites: {bibliography}")
        facts = mrds_facts(mineral, detail)
        return Description(
            title=named,
            finding=(
                f"USGS MRDS records {named} as {phrase} "
                f"({mineral.dev_status or 'status not given'}) in the "
                f"{district.name} area of {district.county} County."
            ),
            reference=reference,
            signal="MINERAL_RECORD",
            open_question=(
                f"Is {named} under an active BLM claim today, and what did the "
                "district's mines actually produce?"
            ),
            records_to_pull=tuple(pulls),
            location=f"{mineral.latitude:.4f}, {mineral.longitude:.4f}",
            verifier_claim=claim_from("USGS MRDS record", facts),
            verifier_facts=facts,
        )

    def _describe_mlrs(self, district: District, attrs: dict[str, Any]) -> Description:
        serial = text(attrs.get("CSE_NR"))
        claim_type = text(attrs.get("BLM_PROD")).lower().removesuffix(" claim") or (
            CLAIM_TYPES.get(text(attrs.get("CSE_TYPE_NR")), "mining")
        )
        name = text(attrs.get("CSE_NAME")) or "unnamed claim"
        located = esri_date(attrs.get("LOC_DT"))
        # QLTY is BLM's multi-line geocoding note; its first line is the flag.
        quality = str(attrs.get("QLTY") or "").strip().splitlines()
        quality_flag = quality[0].strip() if quality else "not given"
        legacy = text(attrs.get("LEG_CSE_NR"))
        reference = f"BLM case {serial}"
        if legacy:
            reference += f" (legacy {legacy})"
        facts = mlrs_facts(attrs)
        return Description(
            title=f"{name} ({claim_type} claim)",
            finding=(
                f"BLM MLRS lists {claim_type} claim {name}, case {serial}, as "
                f"{text(attrs.get('CSE_DISP')) or 'status not given'}"
                + (f", located {located}" if located else "")
                + f", in the {district.name} search area. Data quality flag: {quality_flag}."
            ),
            reference=reference,
            signal="MINING_CLAIM",
            open_question=(
                f"Who holds case {serial}, and does the claim overlap an MRDS "
                "past producer?"
            ),
            records_to_pull=(
                f"BLM MLRS case file {serial} (mlrs.blm.gov)",
                f"County recorder's location notice for {name}",
            ),
            record_date=located,
            verifier_claim=claim_from("BLM MLRS case", facts),
            verifier_facts=facts,
        )

    def _describe_volcano(self, notice: dict[str, Any]) -> Description:
        name = text(notice.get("volcano_name"))
        return Description(
            title=f"{name}: elevated alert",
            finding=(
                f"USGS {text(notice.get('obs_fullname'))} lists {name} at alert "
                f"{text(notice.get('alert_level'))} / aviation "
                f"{text(notice.get('color_code'))}."
            ),
            reference=f"USGS HANS notice {text(notice.get('notice_identifier'))}",
            verifier_facts=tuple(
                (label, key, text(notice.get(key)))
                for label, key in (
                    ("volcano", "volcano_name"),
                    ("alert level", "alert_level"),
                    ("aviation color code", "color_code"),
                )
                if text(notice.get(key))
            ),
            signal="VOLCANO_NOTICE",
            open_question=f"What changed in {name}'s monitoring data to raise the alert?",
            records_to_pull=(text(notice.get("notice_url")) or HANS_ELEVATED,),
            record_date=text(notice.get("sent_utc"))[:10],
        )


# --- ghost_towns_trails ---------------------------------------------------------

GOLD_RUSH_COUNTIES: Final = (
    "Baker",
    "Grant",
    "Jackson",
    "Josephine",
    "Wheeler",
    "Malheur",
)


class HistoricPlacesAdapter(DescribedAdapter):
    adapter_name = "field_historic_places"
    subject_domain = "ghost_towns_trails"
    evidence_kinds = frozenset({"gnis_feature", "nrhp_listing"})
    evidence_hosts = frozenset({"carto.nationalmap.gov", "mapservices.nps.gov"})

    def __init__(
        self, counties: Sequence[str] = GOLD_RUSH_COUNTIES, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._counties = tuple(counties)

    def poll_requests(self) -> list[PollRequest]:
        requests = [
            PollRequest(
                f"gnis:{county}",
                GNIS_HISTORICAL,
                {
                    "f": "json",
                    "where": (
                        f"state_alpha = 'OR' AND county_name = {sql_quote(county)} "
                        "AND gaz_featureclass = 'Populated Place'"
                    ),
                    "outFields": "OBJECTID,gaz_id,gaz_name,county_name,gaz_featureclass",
                    "outSR": "4326",
                    "orderByFields": "gaz_id",
                    "resultRecordCount": str(GNIS_PER_COUNTY),
                },
            )
            for county in self._counties
        ]
        counties = ", ".join(sql_quote(county) for county in self._counties)
        requests.append(
            PollRequest(
                "nrhp:districts",
                NRHP_POINTS,
                {
                    "f": "json",
                    "where": (
                        f"State = 'OREGON' AND ResType = 'district' "
                        f"AND County IN ({counties})"
                    ),
                    "outFields": (
                        "OBJECTID,RESNAME,NRIS_Refnum,ResType,City,County,"
                        "CertDate,NARA_URL,IS_EXTANT"
                    ),
                    "outSR": "4326",
                    "orderByFields": "NRIS_Refnum",
                },
            )
        )
        return requests

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return features(payload)

    def assemble_records(
        self, items: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        records = [
            {"kind": "gnis", "feature": row}
            for county in self._counties
            for row in items.get(f"gnis:{county}", [])
        ]
        records.extend(
            {"kind": "nrhp", "feature": row} for row in items.get("nrhp:districts", [])
        )
        return records

    def record_key(self, raw_record: dict[str, Any]) -> str:
        attrs = attributes_of(raw_record["feature"])
        if raw_record["kind"] == "gnis":
            return f"gnis:{attrs.get('gaz_id')}"
        return f"nrhp:{attrs.get('NRIS_Refnum')}"

    def compute_signal_score(self, raw_record: dict[str, Any]) -> float:
        return 52.0 if raw_record["kind"] == "gnis" else 60.0

    def evidence_targets(self, raw_record: dict[str, Any]) -> list[EvidenceTarget]:
        attrs = attributes_of(raw_record["feature"])
        if raw_record["kind"] == "gnis":
            url = arcgis_query(
                GNIS_HISTORICAL,
                {
                    "where": f"gaz_id = {int(attrs['gaz_id'])}",
                    "outFields": "*",
                    "outSR": "4326",
                },
            )
            return [
                EvidenceTarget(
                    url,
                    PRIMARY,
                    "gnis_feature",
                    excerpt=text(attrs.get("gaz_name")) or None,
                )
            ]
        url = arcgis_query(
            NRHP_POINTS,
            {
                "where": f"OBJECTID = {int(attrs['OBJECTID'])}",
                "outFields": "*",
                "outSR": "4326",
            },
        )
        return [
            EvidenceTarget(
                url, PRIMARY, "nrhp_listing", excerpt=text(attrs.get("RESNAME")) or None
            )
        ]

    def describe(self, record: dict[str, Any]) -> Description:
        feature = record["feature"]
        attrs = attributes_of(feature)
        if record["kind"] == "gnis":
            name = text(attrs.get("gaz_name"))
            bare = name.replace("(historical)", "").strip()
            points = (feature.get("geometry") or {}).get("points") or []
            location = f"{points[0][1]:.4f}, {points[0][0]:.4f}" if points else ""
            gnis = present_facts(
                "attributes",
                (
                    ("feature ID", "gaz_id"),
                    ("name", "gaz_name"),
                    ("county", "county_name"),
                ),
                attrs,
            )
            return Description(
                title=name,
                finding=(
                    f"USGS GNIS lists {name} in {text(attrs.get('county_name'))} County "
                    "as a historical populated place: a named settlement that no "
                    "longer exists as one."
                ),
                reference=f"GNIS feature ID {attrs.get('gaz_id')}",
                verifier_claim=claim_from("USGS GNIS feature", gnis),
                verifier_facts=gnis,
                signal="HISTORICAL_PLACE",
                open_question=f"When did {bare} empty out, and what still stands there?",
                records_to_pull=(
                    f"USGS historical topographic quadrangles covering {bare} (TopoView)",
                    f"Chronicling America pages naming {bare}",
                    f"Oregon Geographic Names entry for {bare}",
                ),
                location=location,
            )
        refnum = text(attrs.get("NRIS_Refnum"))
        name = text(attrs.get("RESNAME"))
        geometry = feature.get("geometry") or {}
        location = ""
        if "x" in geometry and "y" in geometry:
            location = f"{float(geometry['y']):.4f}, {float(geometry['x']):.4f}"
        pulls = [f"{NPGALLERY_NRIS}{refnum}"]
        if text(attrs.get("NARA_URL")):
            pulls.insert(0, f"NRHP nomination at NARA: {text(attrs.get('NARA_URL'))}")
        nrhp = nrhp_facts(attrs)
        return Description(
            title=name,
            finding=(
                f"{name}, {text(attrs.get('City'))} ({text(attrs.get('County'))} County), "
                f"is on the National Register of Historic Places as a historic "
                f"{text(attrs.get('ResType'))}, certified {text(attrs.get('CertDate')).rstrip('-')}."
            ),
            reference=f"NRIS {refnum}",
            verifier_claim=claim_from("National Register listing", nrhp),
            verifier_facts=nrhp,
            signal="NRHP_DISTRICT",
            open_question=(
                f"What does the {name} nomination say about the town's boom, its "
                "decline, and what was lost?"
            ),
            records_to_pull=tuple(pulls),
            location=location,
            record_date=text(attrs.get("CertDate")).rstrip("-"),
        )


# --- sacred_heritage ------------------------------------------------------------

HERITAGE_NAME_TERMS: Final = (
    "Tribal",
    "Tribes",
    "Longhouse",
    "Petroglyph",
    "Pictograph",
    "Indian Shaker",
    "Archaeological",
    "Archeological",
    "Celilo",
)
# A historic place name is not a heritage site; this one is a slur kept as a name.
HERITAGE_NAME_EXCLUSIONS: Final = ("Dead Indian",)
# NRIS numbers an editor has confirmed are open public interpretive sites. Only
# these may print a town; no sacred_heritage record ever prints coordinates.
OPEN_INTERPRETIVE_SITES: Final[frozenset[str]] = frozenset()
REDACTED_LOCATION: Final = "exact location withheld (redact_sensitive_coords)"


def heritage_where() -> str:
    terms = " OR ".join(
        f"RESNAME LIKE {sql_quote('%' + term + '%')}" for term in HERITAGE_NAME_TERMS
    )
    exclusions = " AND ".join(
        f"RESNAME NOT LIKE {sql_quote('%' + term + '%')}"
        for term in HERITAGE_NAME_EXCLUSIONS
    )
    return f"State = 'OREGON' AND ({terms}) AND {exclusions}"


class SacredHeritageAdapter(DescribedAdapter):
    """NRHP heritage listings, fetched and sealed without any geometry.

    The NPS public layer already leaves out restricted-address properties; this
    adapter also never asks for coordinates, so none reach the archive.
    """

    adapter_name = "field_sacred_heritage"
    subject_domain = "sacred_heritage"
    evidence_kinds = frozenset({"nrhp_listing"})
    evidence_hosts = frozenset({"mapservices.nps.gov"})

    def poll_requests(self) -> list[PollRequest]:
        return [
            PollRequest(
                "nrhp:heritage",
                NRHP_POINTS,
                {
                    "f": "json",
                    "where": heritage_where(),
                    "outFields": "OBJECTID,RESNAME,NRIS_Refnum,ResType,City,County,CertDate,NARA_URL",
                    "returnGeometry": "false",
                    "orderByFields": "NRIS_Refnum",
                },
            )
        ]

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return features(payload)

    def assemble_records(
        self, items: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        return [
            {"kind": "nrhp", "feature": row} for row in items.get("nrhp:heritage", [])
        ]

    def record_key(self, raw_record: dict[str, Any]) -> str:
        return f"nrhp:{attributes_of(raw_record['feature']).get('NRIS_Refnum')}"

    def compute_signal_score(self, raw_record: dict[str, Any]) -> float:
        return 58.0

    def evidence_targets(self, raw_record: dict[str, Any]) -> list[EvidenceTarget]:
        attrs = attributes_of(raw_record["feature"])
        url = arcgis_query(
            NRHP_POINTS,
            {
                "where": f"OBJECTID = {int(attrs['OBJECTID'])}",
                "outFields": "RESNAME,NRIS_Refnum,ResType,County,CertDate,NARA_URL",
                "returnGeometry": "false",
            },
        )
        return [
            EvidenceTarget(
                url, PRIMARY, "nrhp_listing", excerpt=text(attrs.get("RESNAME")) or None
            )
        ]

    def describe(self, record: dict[str, Any]) -> Description:
        attrs = attributes_of(record["feature"])
        refnum = text(attrs.get("NRIS_Refnum"))
        name = text(attrs.get("RESNAME"))
        county = text(attrs.get("County"))
        place = f"{county} County, Oregon"
        if refnum in OPEN_INTERPRETIVE_SITES and text(attrs.get("City")):
            place = f"{text(attrs.get('City'))}, {place}"
        pulls = [f"{NPGALLERY_NRIS}{refnum}"]
        if text(attrs.get("NARA_URL")):
            pulls.insert(0, f"NRHP nomination at NARA: {text(attrs.get('NARA_URL'))}")
        pulls.append("Oregon SHPO Historic Sites Database entry")
        pulls.append(
            "The relevant Tribal Historic Preservation Office, before any publication"
        )
        heritage = nrhp_facts(attrs, with_city=False)
        return Description(
            title=name,
            finding=(
                f"{name} ({place}) is on the National Register as a "
                f"{text(attrs.get('ResType'))}, certified "
                f"{text(attrs.get('CertDate')).rstrip('-')}."
            ),
            reference=f"NRIS {refnum}",
            verifier_claim=claim_from("National Register listing", heritage),
            verifier_facts=heritage,
            signal="HERITAGE_LISTING",
            open_question=(
                "Has the relevant Tribal Historic Preservation Office reviewed how "
                "this place is described in public records?"
            ),
            records_to_pull=tuple(pulls),
            location=f"{place}; {REDACTED_LOCATION}",
            record_date=text(attrs.get("CertDate")).rstrip("-"),
        )


# --- NPS Multiple Property cover sheets (MPDF) ----------------------------------

_SHEET_NS: Final = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_CELL_COLUMN: Final = re.compile(r"[A-Z]+")


def read_xlsx_rows(raw: bytes) -> list[dict[str, str]]:
    """The first sheet of an .xlsx, as rows keyed by the header row.

    Standard library only: a workbook is a zip of XML parts, and only shared
    strings and inline values are read.
    """
    with zipfile.ZipFile(io.BytesIO(raw)) as book:
        strings: list[str] = []
        if "xl/sharedStrings.xml" in book.namelist():
            root = ElementTree.fromstring(book.read("xl/sharedStrings.xml"))
            strings = [
                "".join(node.text or "" for node in item.iter(f"{{{_SHEET_NS['m']}}}t"))
                for item in root.findall("m:si", _SHEET_NS)
            ]
        sheet = ElementTree.fromstring(book.read("xl/worksheets/sheet1.xml"))
    grid: list[dict[str, str]] = []
    for row in sheet.iter(f"{{{_SHEET_NS['m']}}}row"):
        cells: dict[str, str] = {}
        for cell in row.findall("m:c", _SHEET_NS):
            found = _CELL_COLUMN.match(cell.get("r", ""))
            if found is None:
                continue
            value = cell.findtext("m:v", default="", namespaces=_SHEET_NS)
            if cell.get("t") == "s" and value.isdigit():
                value = strings[int(value)]
            elif cell.get("t") == "inlineStr":
                value = cell.findtext("m:is/m:t", default="", namespaces=_SHEET_NS)
            cells[found.group()] = value.strip()
        grid.append(cells)
    if not grid:
        return []
    header = grid[0]
    return [
        {header.get(col, col): value for col, value in row.items()} for row in grid[1:]
    ]


class _LinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.links: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


def covers_link(html: str, page_url: str = NPS_DOWNLOADS) -> str | None:
    """The current MPS covers spreadsheet linked from the NPS downloads page."""
    parser = _LinkParser()
    parser.feed(html)
    for href in parser.links:
        if re.search(r"mps-covers[^/]*\.xlsx$", href, re.IGNORECASE):
            return urljoin(page_url, href)
    return None


def is_restricted(row: Mapping[str, str]) -> bool:
    """Restricted Address set to anything but 0 or blank means skip the row."""
    return row.get("Restricted Address", "").strip() not in {"", "0"}


@dataclass(frozen=True, slots=True)
class CoverTheme:
    """Which cover sheets a beat wants: a name pattern and the states to read."""

    pattern: re.Pattern[str]
    states: frozenset[str] = frozenset({"OR", "WA", "ID"})


HERITAGE_COVERS: Final = CoverTheme(
    re.compile(
        r"Native American|Archeolog|Archaeolog|Tribal|Indian|Spiritually Significant",
        re.IGNORECASE,
    )
)
TOWN_AND_TRAIL_COVERS: Final = CoverTheme(
    re.compile(r"Mining|Trail|Wagon Road|Townsite|Settlement", re.IGNORECASE)
)


class NpsCoversAdapter(DescribedAdapter):
    """NPS Multiple Property Documentation cover sheets, from the bulk download."""

    adapter_name = "field_nps_covers"
    subject_domain = "national_register"
    evidence_kinds = frozenset({"nps_mps_covers_xlsx"})
    evidence_hosts = frozenset({"www.nps.gov", "nps.gov"})

    def __init__(
        self, theme: CoverTheme, *, redact: bool = False, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self._theme = theme
        self._redact = redact
        self.skipped_restricted = 0

    def poll_requests(self) -> list[PollRequest]:
        return []

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return []

    def assemble_records(
        self, items: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        try:
            page = self._get(NPS_DOWNLOADS)
            link = covers_link(page.text)
            if link is None:
                raise PollError(
                    "no MPS covers link on the downloads page", retryable=False
                )
            rows = read_xlsx_rows(self._get(link).content)
        except (
            PollError,
            zipfile.BadZipFile,
            ElementTree.ParseError,
            KeyError,
        ) as error:
            self._note_error("NPS MPS covers", error)
            return []
        records = []
        for row in rows:
            state = row.get("State", "").strip()
            name = row.get("Property Name", "")
            if state not in self._theme.states or not self._theme.pattern.search(name):
                continue
            if is_restricted(row):
                self.skipped_restricted += 1
                continue
            records.append({"kind": "cover", "row": row, "url": link})
        return records

    def record_key(self, raw_record: dict[str, Any]) -> str:
        return f"mps:{raw_record['row'].get('Ref#')}"

    def compute_signal_score(self, raw_record: dict[str, Any]) -> float:
        return 56.0

    def evidence_targets(self, raw_record: dict[str, Any]) -> list[EvidenceTarget]:
        return [
            EvidenceTarget(
                raw_record["url"],
                PRIMARY,
                "nps_mps_covers_xlsx",
                metadata={"ref": raw_record["row"].get("Ref#", "")},
            )
        ]

    def describe(self, record: dict[str, Any]) -> Description:
        row: dict[str, str] = record["row"]
        ref = row.get("Ref#", "")
        name = row.get("Property Name", "")
        status = row.get("Status", "") or "status not given"
        cover = present_facts(
            "",
            (("reference", "Ref#"), ("name", "Property Name"), ("status", "Status")),
            row,
        )
        return Description(
            title=name,
            finding=(
                f"The National Register holds a Multiple Property cover document, "
                f"“{name}” ({row.get('State', '').strip()}), "
                f"reference {ref}, {status.lower()}."
            ),
            reference=f"NPS MPS cover {ref} ({row.get('Prefix', '')})",
            verifier_claim=claim_from("NPS Multiple Property cover", cover),
            verifier_facts=cover,
            signal="MPS_COVER",
            open_question=(
                f"Which individual listings were nominated under “{name}”, "
                "and what historic context does the cover document set out?"
            ),
            records_to_pull=(
                f"{NPGALLERY_NRIS}{ref}",
                f"NPS MPS cover document {ref} (National Register, NPS)",
            ),
            location=REDACTED_LOCATION
            if self._redact
            else row.get("State", "").strip(),
            verifier_source=json.dumps(row, sort_keys=True),
        )


# --- NARA catalog, Record Group 75 ----------------------------------------------

NARA_KEY_ENV: Final = "NARA_API_KEY"


def nara_hits(payload: Any) -> list[dict[str, Any]]:
    """Description records in a NARA catalog v2 search response."""
    body = payload.get("body", payload) if isinstance(payload, dict) else {}
    hits = body.get("hits", {}) if isinstance(body, dict) else {}
    rows = hits.get("hits", []) if isinstance(hits, dict) else []
    found = []
    for row in rows if isinstance(rows, list) else []:
        source = row.get("_source", {}) if isinstance(row, dict) else {}
        record = source.get("record", source) if isinstance(source, dict) else {}
        if isinstance(record, dict) and record.get("naId"):
            found.append(record)
    return found


def nara_unrestricted(record: Mapping[str, Any]) -> bool:
    """Only descriptions NARA marks Unrestricted for both access and use."""

    def status(key: str) -> str:
        value = record.get(key)
        if isinstance(value, dict):
            value = value.get("status")
        return text(value).casefold()

    return status("accessRestriction") == "unrestricted" and status(
        "useRestriction"
    ) in {"unrestricted", ""}


class NaraCatalogAdapter(DescribedAdapter):
    """NARA catalog v2, Record Group 75 (Bureau of Indian Affairs), Oregon."""

    adapter_name = "field_nara_rg75"
    subject_domain = "sacred_heritage"
    evidence_kinds = frozenset({"nara_description"})
    evidence_hosts = frozenset({"catalog.archives.gov"})

    def __init__(self, api_key: str, query: str = "Oregon", **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._key = api_key
        self._query = query
        self.skipped_restricted = 0

    def auth_headers(self) -> dict[str, str]:
        return {"x-api-key": self._key}

    def seal_headers_for(self, url: str) -> dict[str, str]:
        return self.auth_headers()

    def poll_requests(self) -> list[PollRequest]:
        return [
            PollRequest(
                "nara:rg75",
                NARA_SEARCH,
                {"q": self._query, "recordGroupNumber": "75", "limit": str(NARA_ROWS)},
            )
        ]

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        return nara_hits(payload)

    def assemble_records(
        self, items: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        records = []
        for row in items.get("nara:rg75", []):
            if not nara_unrestricted(row):
                self.skipped_restricted += 1
                continue
            records.append({"kind": "nara", "record": row})
        return records

    def record_key(self, raw_record: dict[str, Any]) -> str:
        return f"nara:{raw_record['record'].get('naId')}"

    def compute_signal_score(self, raw_record: dict[str, Any]) -> float:
        return 54.0

    def evidence_targets(self, raw_record: dict[str, Any]) -> list[EvidenceTarget]:
        record = raw_record["record"]
        url = f"{NARA_SEARCH}?{urlencode({'naId': str(record.get('naId'))})}"
        return [
            EvidenceTarget(
                url,
                INSTITUTIONAL,
                "nara_description",
                excerpt=text(record.get("title")) or None,
            )
        ]

    def describe(self, record: dict[str, Any]) -> Description:
        row = record["record"]
        na_id = text(row.get("naId"))
        title = text(row.get("title"))
        nara = present_facts("", (("naId", "naId"), ("title", "title")), row)
        return Description(
            title=title,
            finding=f"NARA describes “{title}” in Record Group 75 (Bureau of Indian Affairs).",
            reference=f"NARA naId {na_id} · RG 75",
            verifier_claim=claim_from("NARA catalog description", nara),
            verifier_facts=nara,
            signal="ARCHIVAL_DESCRIPTION",
            open_question="What does the file document, and which nation's records are these?",
            records_to_pull=(f"{NARA_RECORD_PAGE}{na_id}",),
            location=REDACTED_LOCATION,
        )


# --- Chronicling America (loc.gov) ----------------------------------------------


@dataclass(frozen=True, slots=True)
class ArchiveQuery:
    phrase: str
    state: str | None
    open_question: str


def verbatim_window(
    full_text: str, phrase: str, width: int = ARCHIVE_CONTEXT_CHARS
) -> str | None:
    """A whitespace-normalized span around phrase, or None if OCR lost it."""
    flat = normalize_whitespace(full_text)
    at = flat.casefold().find(phrase.casefold())
    if at < 0:
        return None
    start = max(0, at - width // 2)
    end = min(len(flat), at + len(phrase) + width // 2)
    return flat[start:end].strip()


def _first(value: Any) -> str:
    if isinstance(value, list):
        return str(value[0]) if value else ""
    return str(value or "")


class ArchiveSearchAdapter(DescribedAdapter):
    """Newspaper pages that use a phrase, sealed as full OCR text from loc.gov."""

    adapter_name = "field_chronam"
    subject_domain = "historic_press"
    evidence_kinds = frozenset({ARCHIVE_KIND})
    evidence_hosts = frozenset({FULLTEXT_HOST})
    queries: ClassVar[tuple[ArchiveQuery, ...]] = ()

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._queries = self.queries

    def poll_requests(self) -> list[PollRequest]:
        requests = []
        for index, query in enumerate(self._queries):
            params = {
                "dl": "page",
                "ops": "PHRASE",
                "qs": query.phrase,
                "searchType": "advanced",
                "c": "20",
                "fo": "json",
            }
            if query.state:
                params["location_state"] = query.state.casefold()
            requests.append(PollRequest(f"archive:{index}", CHRONAM_SEARCH, params))
        return requests

    def extract_items(
        self, request: PollRequest, payload: dict[str, Any]
    ) -> list[dict[str, Any]]:
        rows = payload.get("results", [])
        return (
            [row for row in rows if isinstance(row, dict)]
            if isinstance(rows, list)
            else []
        )

    def assemble_records(
        self, items: dict[str, list[dict[str, Any]]]
    ) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for index, query in enumerate(self._queries):
            usable = [
                row
                for row in items.get(f"archive:{index}", [])
                if fulltext_url(row) and str(row.get("date", ""))[:4].isdigit()
            ]
            usable.sort(key=lambda row: (str(row.get("date")), str(row.get("id"))))
            records.extend(
                {"kind": "page", "query": query, "row": row}
                for row in usable[:ARCHIVE_PAGES_PER_QUERY]
            )
        return records

    def record_key(self, raw_record: dict[str, Any]) -> str:
        return f"page:{raw_record['row'].get('id')}"

    def record_timestamp(self, raw_record: dict[str, Any]) -> datetime:
        day = date.fromisoformat(str(raw_record["row"].get("date"))[:10])
        return datetime(day.year, day.month, day.day, tzinfo=UTC)

    def enrich_record(self, raw_record: dict[str, Any]) -> dict[str, Any]:
        link = fulltext_url(raw_record["row"])
        if link is None:
            return raw_record
        body = page_text(self._get_json(link)) or ""
        query: ArchiveQuery = raw_record["query"]
        return {
            **raw_record,
            "fulltext": link,
            "excerpt": verbatim_window(body, query.phrase),
        }

    def compute_signal_score(self, raw_record: dict[str, Any]) -> float:
        return 55.0 if raw_record.get("excerpt") else 0.0

    def evidence_targets(self, raw_record: dict[str, Any]) -> list[EvidenceTarget]:
        row = raw_record["row"]
        link: str = raw_record["fulltext"]
        return [
            EvidenceTarget(
                link,
                ARCHIVE_TIER,
                ARCHIVE_KIND,
                excerpt=raw_record["excerpt"],
                metadata={
                    "lccn": lccn_of(link) or "",
                    "newspaper": _first(row.get("partof_title")),
                    "published": str(row.get("date")),
                },
            )
        ]

    def verify_evidence_bar(self, artifacts: list[SourceArtifact]) -> bool:
        return any(
            item.metadata.get("kind") == ARCHIVE_KIND
            and host_of(item.origin_url) == FULLTEXT_HOST
            and lccn_of(item.origin_url) == item.metadata.get("lccn")
            for item in artifacts
        )

    def describe(self, record: dict[str, Any]) -> Description:
        row = record["row"]
        query: ArchiveQuery = record["query"]
        newspaper = _first(row.get("partof_title")) or "Unknown newspaper"
        published = str(row.get("date"))[:10]
        page_url = str(row.get("id", "")).replace("http://", "https://", 1)
        lccn = lccn_of(str(record.get("fulltext", ""))) or ""
        place = re.search(r"\(([^)]+)\)", newspaper)
        return Description(
            title=f"{newspaper.title()}, {published}",
            finding=(
                f"A page of {newspaper.title()} printed {published} uses the phrase "
                f"“{query.phrase}”."
            ),
            reference=f"LCCN {lccn} · {published}",
            # The page text is what is sealed; the paper and date come from the
            # catalogue and are checked by verify_evidence_bar (the LCCN must match).
            # Worded as what the model is shown: the passage, not "the sealed page".
            verifier_claim=f"This newspaper passage uses the phrase “{query.phrase}”.",
            verifier_facts=(("phrase", "@text", query.phrase),),
            claim_fully_checked=True,
            signal="ARCHIVAL_PRESS",
            open_question=query.open_question,
            records_to_pull=(
                page_url,
                f"Neighbouring issues of {newspaper.title()} for follow-up coverage",
            ),
            location=place.group(1).title() if place else "",
            record_date=published,
        )


class TownPressAdapter(ArchiveSearchAdapter):
    adapter_name = "field_chronam_towns"
    subject_domain = "ghost_towns_trails"
    queries = (
        ArchiveQuery(
            "ghost town",
            "Oregon",
            "Which town did the paper mean, and what do the census and post-office "
            "records say about when it emptied?",
        ),
        ArchiveQuery(
            "deserted mining camp",
            None,
            "Which camp was this, and does it appear in GNIS as a historical place?",
        ),
    )


class HauntedPressAdapter(ArchiveSearchAdapter):
    adapter_name = "field_chronam_haunted"
    subject_domain = "folklore_haunted"
    queries = (
        ArchiveQuery(
            "haunted house",
            "Oregon",
            "Which house was it, who owned it then, and what event does local "
            "memory tie to it?",
        ),
        ArchiveQuery(
            "ghost story",
            "Oregon",
            "Where did the story come from, and was it reprinted from another paper?",
        ),
    )


class AnomalyPressAdapter(ArchiveSearchAdapter):
    adapter_name = "field_chronam_anomaly"
    subject_domain = "uap_ancient"
    queries = (
        ArchiveQuery(
            "mysterious airship",
            None,
            "Which wire story did this page carry, and what did later issues report "
            "once the sighting was explained or dropped?",
        ),
        ArchiveQuery(
            "flying saucer",
            None,
            "What did the witnesses describe, and what did the Air Force or the "
            "paper later say it was?",
        ),
    )


# --- Producers ----------------------------------------------------------------------


class NotConfigured(Exception):
    """A producer's inputs are not set, so it was not run."""


@dataclass(frozen=True, slots=True)
class CollectContext:
    env: Mapping[str, str]
    archive_dir: Path
    spool_path: Path
    computed_dir: Path
    allocate_source_id: Callable[[], str]
    as_of: datetime
    beat: str
    quarantine: str
    redact: bool
    transport: httpx.BaseTransport | None = None
    fixture: bool = False
    timeout: float = 60.0
    max_attempts: int = 3

    def adapter_kwargs(self) -> dict[str, Any]:
        return {
            "transport": self.transport,
            "archive_dir": self.archive_dir,
            "spool_path": self.spool_path,
            "timeout": self.timeout,
            "max_attempts": self.max_attempts,
            "clock": lambda: self.as_of,
        }


@dataclass(slots=True)
class CollectResult:
    records: list[TangibleRecord] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def unreachable(self) -> bool:
        """Nothing came back and something failed: the case for a fixture."""
        return not self.records and bool(self.errors)


@dataclass(frozen=True, slots=True)
class Producer:
    key: str
    label: str
    collect: Callable[[CollectContext], CollectResult]
    replayable: bool = True


_COORDINATE_KEYS: Final = frozenset(
    {
        "latitude",
        "longitude",
        "lat",
        "lon",
        "lng",
        "centroid",
        "coordinates",
        "geometry",
        "points",
        "x",
        "y",
    }
)


_COORDINATE_PAIR: Final = re.compile(r"-?\d{1,3}\.\d{2,}\s*[,;/ ]\s*-?\d{1,3}\.\d{2,}")


def redact_text(value: str) -> str:
    return _COORDINATE_PAIR.sub("[coordinates withheld]", value)


def scrub(value: Any, *, redact: bool) -> Any:
    """Drop editor-only blocks always; when redacting, every coordinate key and pair."""
    if redact and isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {
            key: scrub(item, redact=redact)
            for key, item in value.items()
            if key != "editor_only" and not (redact and key in _COORDINATE_KEYS)
        }
    if isinstance(value, list):
        return [scrub(item, redact=redact) for item in value]
    return value


def evidence_from(artifact: SourceArtifact, *, fixture: bool) -> EvidencePackage:
    return EvidencePackage(
        source_id=artifact.source_id,
        source_name=str(artifact.metadata.get("kind", "")),
        origin_url=artifact.origin_url,
        sha256=artifact.sha256_hash,
        captured_at=artifact.captured_at.isoformat(),
        archive_path=artifact.raw_payload_path,
        tier=artifact.tier,
        kind=str(artifact.metadata.get("kind", "")),
        fixture=fixture,
    )


def packet_to_record(packet: Spec1LeadPacket, ctx: CollectContext) -> TangibleRecord:
    """Lock one lead packet, from any engine, into a TangibleRecord."""
    receipt = scrub(dict(packet.receipt_details), redact=ctx.redact)
    artifacts = packet.source_artifacts

    def pick(*keys: str) -> str:
        for key in keys:
            value = receipt.get(key)
            if isinstance(value, str) and value.strip():
                return normalize_whitespace(value)
        return ""

    pulls = receipt.get("records_to_pull")
    records_to_pull = (
        tuple(str(item) for item in pulls)
        if isinstance(pulls, list) and pulls
        else tuple(item.origin_url for item in artifacts)
    )
    location = pick("location")
    if ctx.redact and not location.endswith(REDACTED_LOCATION):
        # Only a redaction-aware adapter may name a place; anything else is dropped.
        location = REDACTED_LOCATION
    title = pick("title", "site", "movement", "name") or packet.public_question[:90]
    excerpt = next(iter(packet.verbatim_excerpts.values()), "")
    finding = pick("finding") or packet.public_interest_reason
    if ctx.redact:
        title, excerpt, finding = (
            redact_text(title),
            redact_text(excerpt),
            redact_text(finding),
        )
    return TangibleRecord(
        record_id=record_id_for(ctx.beat, packet.adapter_name, packet.lead_id),
        beat=ctx.beat,
        producer=packet.adapter_name,
        title=title,
        central_finding=finding,
        reference=pick("reference")
        or "; ".join(
            f"{item.source_id} {host_of(item.origin_url)}" for item in artifacts
        ),
        record_date=pick("record_date") or packet.timestamp.date().isoformat(),
        score=round(packet.anomaly_score, 1),
        signal=pick("signal", "detector") or packet.adapter_name,
        open_question=pick("open_question") or packet.public_question,
        records_to_pull=records_to_pull,
        evidence=tuple(evidence_from(item, fixture=ctx.fixture) for item in artifacts),
        excerpt=excerpt,
        location=location,
        quarantine=ctx.quarantine,
        # Engine packets arrive rule_based; only the Field Dossier verifier promotes.
        analysis_tier="rule_based",
        # The shared engines' own receipts are left as they are; the claim and
        # exact facts the verifier checks are added to the dossier record only.
        details={**receipt, **engine_facts(packet.adapter_name, receipt)},
    )


def run_adapter(adapter: BaseAdapter, ctx: CollectContext) -> CollectResult:
    """Harvest an adapter and lock its packets. Spooled requests count as errors."""
    harvest = adapter.harvest(ctx.allocate_source_id)
    result = CollectResult(
        records=[packet_to_record(packet, ctx) for packet in harvest.packets],
        errors=[*harvest.errors, *getattr(adapter, "collection_errors", [])],
    )
    pending = RequestSpool(ctx.spool_path).pending(adapter.adapter_name)
    result.errors.extend(
        f"spooled for retry: {item.name} {item.url}" for item in pending
    )
    if harvest.evidence_rejections:
        result.notes.append(
            f"{len(harvest.evidence_rejections)} failed the evidence bar"
        )
    skipped = getattr(adapter, "skipped_restricted", 0)
    if skipped:
        result.notes.append(f"{skipped} restricted records skipped")
    return result


def adapter_producer(
    key: str, label: str, build: Callable[[CollectContext], BaseAdapter]
) -> Producer:
    return Producer(key, label, lambda ctx: run_adapter(build(ctx), ctx))


def env_path(ctx: CollectContext, name: str, default: Path | None = None) -> Path:
    """An input file named by an env var, or NotConfigured if it is unset or empty."""
    raw = ctx.env.get(name)
    path = Path(raw) if raw else default
    if path is None or not path.is_file() or path.stat().st_size == 0:
        raise NotConfigured(f"{name} is not set to a non-empty file")
    return path


# --- Bridges to existing engines --------------------------------------------------


def build_folklore(ctx: CollectContext) -> BaseAdapter:
    from spec1_bridge.adapters.living_folklore import (
        LivingFolkloreAdapter,
        load_reports_jsonl,
    )

    default = (
        Path(__file__).resolve().parents[1] / "data" / "ubik_spectral_reports.jsonl"
    )
    path = env_path(ctx, "UBIK_SPECTRAL_REPORTS", default)
    return LivingFolkloreAdapter(load_reports_jsonl(path), **ctx.adapter_kwargs())


def build_archaeology(ctx: CollectContext) -> BaseAdapter:
    from spec1_bridge.adapters.archaeology_lidar import (
        ArchaeologyLidarAdapter,
        load_survey_areas_jsonl,
    )

    path = env_path(ctx, "ARCHAEOLOGY_SURVEY_AREAS")
    return ArchaeologyLidarAdapter(
        load_survey_areas_jsonl(path), **ctx.adapter_kwargs()
    )


def build_esoteric(ctx: CollectContext) -> BaseAdapter:
    from spec1_bridge.adapters.esoteric_philosophy import (
        EsotericPhilosophyAdapter,
        load_movements_jsonl,
    )

    path = env_path(ctx, "ESOTERIC_MOVEMENTS_PATH")
    return EsotericPhilosophyAdapter(load_movements_jsonl(path), **ctx.adapter_kwargs())


def build_nara(ctx: CollectContext) -> BaseAdapter:
    key = ctx.env.get(NARA_KEY_ENV, "").strip()
    if not key:
        raise NotConfigured(f"{NARA_KEY_ENV} is not set (NARA catalog v2 needs a key)")
    return NaraCatalogAdapter(key, **ctx.adapter_kwargs())


def _seal_snapshot(
    ctx: CollectContext, name: str, payload: Any, origin_url: str, tier: str
) -> SourceArtifact:
    """Write a computed or editor-supplied dataset to disk and seal it."""
    ctx.computed_dir.mkdir(parents=True, exist_ok=True)
    path = ctx.computed_dir / f"{name}.json"
    path.write_text(
        json.dumps(payload, sort_keys=True, indent=1, default=str), encoding="utf-8"
    )
    receipt = seal_local_file(
        path, ctx.allocate_source_id(), tier, origin_url, archive_dir=ctx.archive_dir
    )
    return SourceArtifact(
        source_id=receipt["source_id"],
        tier=receipt["tier"],
        origin_url=receipt["url"],
        sha256_hash=receipt["raw_sha256"],
        raw_payload_path=receipt["archive_path"],
        captured_at=datetime.fromisoformat(receipt["retrieved_at"]),
        metadata={"kind": name.split("-")[0]},
    )


def collect_uap_telemetry(ctx: CollectContext) -> CollectResult:
    """Valis: classify editor-supplied NUFORC reports, keep what nothing explains.

    Uses the engine's own parsers and classifier. Witness text and exact
    positions are not carried into the dossier, only the engine's receipt.
    """
    from spec1_bridge.adapters.aerospace_uap import (
        IDENTIFIED_CELESTIAL_BODY,
        IDENTIFIED_ORBITAL_PASS,
        classify_report,
        load_notams_jsonl,
        load_reports_jsonl,
        load_satellites,
    )

    reports = load_reports_jsonl(env_path(ctx, "UAP_REPORTS_PATH"))
    satellites = load_satellites(env_path(ctx, "UAP_TLE_PATH"))
    notams_raw = ctx.env.get("UAP_NOTAMS_PATH")
    notams = load_notams_jsonl(Path(notams_raw)) if notams_raw else []
    results = [classify_report(report, satellites, notams) for report in reports]
    open_cases = [
        item
        for item in results
        if item.tag not in {IDENTIFIED_ORBITAL_PASS, IDENTIFIED_CELESTIAL_BODY}
        and item.source_conduct == "witness_account"
    ]
    out = CollectResult(
        notes=[f"{len(results) - len(open_cases)} explained or promotional"]
    )
    if not open_cases:
        return out
    snapshot = [
        {
            "report_id": item.report.report_id,
            "tag": item.tag,
            "receipt": item.receipt.as_dict(),
        }
        for item in open_cases
    ]
    artifact = _seal_snapshot(
        ctx,
        f"valis_uap-{ctx.as_of.date()}",
        snapshot,
        "https://nuforc.org/databank/",
        UNVERIFIED,
    )
    for item in open_cases:
        when = item.report.occurred_at
        out.records.append(
            TangibleRecord(
                record_id=record_id_for(ctx.beat, "valis_uap", item.report.report_id),
                beat=ctx.beat,
                producer="valis_uap",
                title=f"NUFORC report {item.report.report_id}: {item.tag}",
                central_finding=item.receipt.finding,
                reference=f"NUFORC {item.report.report_id} · {item.tag}",
                record_date=when.date().isoformat() if when else "",
                score=50.0,
                signal=item.tag,
                open_question=(
                    "What else was in the sky at that time and place that the "
                    "catalogue does not list?"
                ),
                records_to_pull=(
                    "FAA NOTAMs and ADS-B tracks for the time window",
                    "AARO public case resolutions for the region",
                ),
                evidence=(evidence_from(artifact, fixture=False),),
                excerpt=item.report.report_id,
                location=(
                    f"{item.report.lat:.1f}, {item.report.lon:.1f} (rounded to 0.1°)"
                    if item.report.lat is not None and item.report.lon is not None
                    else ""
                ),
                quarantine=ctx.quarantine,
                details={
                    "receipt": item.receipt.as_dict(),
                    "verifier_source": item.receipt.plain_english(),
                    # Checks the record against the engine's own sealed snapshot:
                    # consistency with what Valis classified, not proof of the sky.
                    "verifier_facts": [
                        ["report", "report_id", item.report.report_id],
                        ["classification", "tag", item.tag],
                        ["finding", "receipt.finding", item.receipt.finding],
                    ],
                },
            )
        )
    return out


def collect_ephemeris(ctx: CollectContext) -> CollectResult:
    """Eschaton: eclipses and planetary stations from the Moshier ephemeris."""
    from spec1_bridge.adapters.prophecy_calendar import CALENDAR_DAYS, build_calendar

    calendar = build_calendar(ctx.as_of.date(), CALENDAR_DAYS)
    events = [item for item in calendar.events if item.kind in {"eclipse", "station"}]
    out = CollectResult()
    if not events:
        return out
    rows = [
        {
            "on": item.on.isoformat(),
            "kind": item.kind,
            "name": item.name,
            "points": item.points,
        }
        for item in events
    ]
    artifact = _seal_snapshot(
        ctx,
        f"eschaton_ephemeris-{ctx.as_of.date()}",
        {
            "engine": "spec1_bridge.adapters.prophecy_calendar",
            "ephemeris": "Swiss Ephemeris, built-in Moshier",
            "starts_on": calendar.starts_on.isoformat(),
            "ends_on": calendar.ends_on.isoformat(),
            "events": rows,
        },
        "https://www.astro.com/swisseph/",
        INSTITUTIONAL,
    )
    for item, row in zip(events, rows, strict=True):
        pulls = ["JPL Horizons ephemeris for the same date, as a cross-check"]
        if item.kind == "eclipse":
            pulls.append("NASA GSFC eclipse catalogue (Espenak) entry for the date")
        out.records.append(
            TangibleRecord(
                record_id=record_id_for(
                    ctx.beat, "eschaton_prophecy", f"{item.kind}:{item.on}:{item.name}"
                ),
                beat=ctx.beat,
                producer="eschaton_prophecy",
                title=item.name,
                central_finding=f"{item.name} on {item.on.isoformat()}, computed from the Moshier ephemeris.",
                reference=f"Swiss Ephemeris (Moshier) · window {calendar.starts_on} to {calendar.ends_on}",
                record_date=item.on.isoformat(),
                score=float(min(90, 45 + item.points)),
                signal=f"EPHEMERIS_{item.kind.upper()}",
                open_question=(
                    "Which published horoscopes or forecasts attach claims to this "
                    "transit, and what exactly do they predict?"
                ),
                records_to_pull=tuple(pulls),
                evidence=(evidence_from(artifact, fixture=False),),
                excerpt=item.name,
                location="geocentric",
                quarantine=ctx.quarantine,
                details={
                    "event": row,
                    "verifier_source": json.dumps(row, sort_keys=True),
                    # Only what the row the model sees says; provenance stays in the finding.
                    "verifier_claim": (
                        f"The ephemeris lists {item.name} ({item.kind}) on {item.on.isoformat()}."
                    ),
                    # Checks the record against the sealed computation, entry by entry.
                    "verifier_facts": [
                        ["event", "events.name", item.name],
                        ["date", "events.on", item.on.isoformat()],
                        ["kind", "events.kind", item.kind],
                    ],
                },
            )
        )
    return out


def seal_failure(error: Exception) -> bool:
    """Errors a producer reports rather than raises."""
    return isinstance(
        error, PollError | CustodyError | httpx.HTTPError | ValueError | OSError
    )


def all_sources(*groups: Iterable[Producer]) -> tuple[Producer, ...]:
    return tuple(item for group in groups for item in group)
