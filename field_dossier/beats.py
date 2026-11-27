"""The six Field Dossier beats: what each covers, its guardrails, and its producers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from field_dossier.catalog import (
    ANOMALY_BANNER,
    CULTURAL_BANNER,
    INFO_BY_SLUG,
    SYMBOLIC_BANNER,
)
from field_dossier.collectors import (
    HERITAGE_COVERS,
    TOWN_AND_TRAIL_COVERS,
    AnomalyPressAdapter,
    CollectContext,
    GeologyMiningAdapter,
    HauntedPressAdapter,
    HistoricPlacesAdapter,
    NpsCoversAdapter,
    Producer,
    SacredHeritageAdapter,
    TownPressAdapter,
    adapter_producer,
    build_archaeology,
    build_esoteric,
    build_folklore,
    build_nara,
    collect_ephemeris,
    collect_uap_telemetry,
)


@dataclass(frozen=True, slots=True)
class Gap:
    """A source the beat calls for that this edition does not read, and why."""

    label: str
    reason: str


@dataclass(frozen=True, slots=True)
class Beat:
    slug: str
    title: str
    rubric: str
    domains: tuple[str, ...]
    producers: tuple[Producer, ...]
    banner: str = ""
    redact_sensitive_coords: bool = False
    gaps: tuple[Gap, ...] = ()


def _covers(theme_key: str, *, redact: bool) -> Producer:
    theme = HERITAGE_COVERS if theme_key == "heritage" else TOWN_AND_TRAIL_COVERS

    def build(ctx: CollectContext) -> NpsCoversAdapter:
        adapter = NpsCoversAdapter(theme, redact=redact, **ctx.adapter_kwargs())
        return adapter

    return adapter_producer(
        "field_nps_covers", "NPS National Register MPS covers (bulk .xlsx)", build
    )


BEATS: Final = (
    Beat(
        slug="geology_mining",
        title="Geology, Gold Prospecting & Mines",
        rubric="Mineral records, mining claims and live seismic and volcanic feeds for Oregon.",
        domains=("mineral deposits", "mining claims", "seismicity", "volcanism"),
        producers=(
            adapter_producer(
                "field_geology_mining",
                "USGS MRDS · BLM MLRS · USGS ComCat · USGS HANS",
                lambda ctx: GeologyMiningAdapter(**ctx.adapter_kwargs()),
            ),
        ),
        gaps=(
            Gap(
                "Oregon DOGAMI bulletins",
                "no machine-readable catalogue; listed as a record to pull",
            ),
            Gap(
                "USGS ScienceBase",
                "refuses automated clients (HTTP 403 challenge)",
            ),
        ),
    ),
    Beat(
        slug="ghost_towns_trails",
        title="Ghost Towns, Historical Hikes & Landmarks",
        rubric="Vanished settlements, historic districts and trails, and the press that covered them.",
        domains=("historical places", "historic districts", "trails", "historic press"),
        producers=(
            adapter_producer(
                "field_historic_places",
                "USGS GNIS historical places · NPS NRHP districts",
                lambda ctx: HistoricPlacesAdapter(**ctx.adapter_kwargs()),
            ),
            _covers("towns", redact=False),
            adapter_producer(
                "field_chronam_towns",
                "Chronicling America (loc.gov) · Historic Oregon Newspapers",
                lambda ctx: TownPressAdapter(**ctx.adapter_kwargs()),
            ),
        ),
        gaps=(
            Gap(
                "USFS / BLM trail heritage notices",
                "no keyless feed; trail MPS covers are read instead",
            ),
        ),
    ),
    Beat(
        slug="sacred_heritage",
        title="Native American Sacred Sites & Cultural Heritage",
        rubric="Listed heritage places and archival descriptions, with every location withheld.",
        domains=("tribal heritage", "archaeological listings", "federal archives"),
        producers=(
            adapter_producer(
                "field_sacred_heritage",
                "NPS NRHP heritage listings (no geometry)",
                lambda ctx: SacredHeritageAdapter(**ctx.adapter_kwargs()),
            ),
            _covers("heritage", redact=True),
            adapter_producer(
                "field_nara_rg75", "NARA catalog v2 · RG 75 (unrestricted)", build_nara
            ),
        ),
        redact_sensitive_coords=True,
        gaps=(
            Gap(
                "Smithsonian BAE / tribal museum bulletins",
                "Smithsonian Open Access needs an api.data.gov key; not wired",
            ),
        ),
    ),
    Beat(
        slug="uap_ancient",
        title="UFOs, Abductions & Ancient Ruins",
        rubric="Witness reports checked against the sky, earthworks against the record, and the press.",
        domains=("UAP reports", "earthworks", "historic press"),
        producers=(
            Producer(
                "valis_uap",
                "Valis engine · NUFORC vs CelesTrak / Swiss Ephemeris",
                collect_uap_telemetry,
                replayable=False,
            ),
            adapter_producer(
                "trantor_antiquity",
                "Trantor engine · USGS 3DEP lidar vs MRDS / Open Context",
                build_archaeology,
            ),
            adapter_producer(
                "field_chronam_anomaly",
                "Chronicling America (loc.gov) · airship & saucer press",
                lambda ctx: AnomalyPressAdapter(**ctx.adapter_kwargs()),
            ),
        ),
        banner=ANOMALY_BANNER,
        gaps=(
            Gap("AARO public releases", "no machine-readable feed"),
            Gap(
                "NARA Project Blue Book / RG 615",
                "NARA catalog v2 needs NARA_API_KEY",
            ),
        ),
    ),
    Beat(
        slug="folklore_haunted",
        title="Haunted Places, Folklore & Mystical Lore",
        rubric="Accounts of places set against what the archive records happened there.",
        domains=("living folklore", "historic press", "archival testimony"),
        producers=(
            adapter_producer(
                "ubik_spectral",
                "Ubik Spectral engine · lore reports vs Chronicling America",
                build_folklore,
            ),
            adapter_producer(
                "field_chronam_haunted",
                "Chronicling America (loc.gov) · Oregon press 1880s–1950s",
                lambda ctx: HauntedPressAdapter(**ctx.adapter_kwargs()),
            ),
        ),
        banner=CULTURAL_BANNER,
        gaps=(
            Gap(
                "WPA folklore collections",
                "loc.gov collection search not yet added as a producer",
            ),
        ),
    ),
    Beat(
        slug="esoteric_systems",
        title="Astrology, Tarot & Human Design",
        rubric="Computed transits and the public record of esoteric movements.",
        domains=("ephemeris", "esoteric movements"),
        producers=(
            Producer(
                "eschaton_prophecy",
                "Eschaton engine · Swiss Ephemeris (Moshier) transits",
                collect_ephemeris,
                replayable=False,
            ),
            adapter_producer(
                "gnosis_mystic",
                "Gnosis Mystic engine · movements vs public filings",
                build_esoteric,
            ),
        ),
        banner=SYMBOLIC_BANNER,
        gaps=(
            Gap(
                "Tarot corpora (Marseille, RWS, Thoth) and Human Design gate tables",
                "no sourced reference table in the repo yet",
            ),
        ),
    ),
)

BEAT_BY_SLUG: Final = {beat.slug: beat for beat in BEATS}

# The catalog and the beats must agree, or the edge gateway would mislabel one.
for _beat in BEATS:
    _info = INFO_BY_SLUG[_beat.slug]
    if (_info.title, _info.banner, _info.redact_sensitive_coords) != (
        _beat.title,
        _beat.banner,
        _beat.redact_sensitive_coords,
    ):
        raise RuntimeError(
            f"field_dossier.catalog disagrees with beats for {_beat.slug}"
        )
