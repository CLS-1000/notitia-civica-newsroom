"""FIELD DOSSIER pipeline, tested offline.

Every HTTP request goes through an httpx.MockTransport that fails the test on
any URL it does not expect, so no test reaches the network or Ollama.
"""

from __future__ import annotations

import dataclasses
import io
import json
import sqlite3
import zipfile
from datetime import UTC, datetime
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from field_dossier import renderer
from field_dossier.beats import (
    ANOMALY_BANNER,
    BEAT_BY_SLUG,
    BEATS,
    CULTURAL_BANNER,
    SYMBOLIC_BANNER,
)
from field_dossier.collectors import (
    REDACTED_LOCATION,
    CollectContext,
    CollectResult,
    GeologyMiningAdapter,
    NotConfigured,
    Producer,
    SacredHeritageAdapter,
    build_nara,
    claim_from,
    covers_link,
    is_restricted,
    mlrs_facts,
    mrds_facts,
    nara_unrestricted,
    nrhp_facts,
    packet_to_record,
    plss_reference,
    present_facts,
    read_xlsx_rows,
    run_adapter,
    scrub,
    verbatim_window,
)
from field_dossier.pipeline import RunOptions, run_beat
from field_dossier.records import (
    EvidencePackage,
    FieldDossier,
    SourceStatus,
    TangibleRecord,
    public_claim,
    record_id_for,
)
from field_dossier.replay import Fixture, RecordingTransport, ReplayTransport
from field_dossier.store import DossierStore, dedupe
from field_dossier.verifier import (
    OllamaVerifier,
    VerifierConfigError,
    choose_model,
    choose_url,
    compact_json,
    fact_check,
    sealed_parts,
    verify_all,
)
from spec1_bridge.adapters.archaeology_lidar import MineralDetail, MineralRecord
from spec1_bridge.contracts import SourceArtifact, Spec1LeadPacket

NOW = datetime(2026, 11, 27, 17, 0, tzinfo=UTC)


def evidence(tmp_path: Path, body: str = "Sumpter Valley placer") -> EvidencePackage:
    blob = tmp_path / "S-900000001.blob"
    blob.write_text(body, encoding="utf-8")
    return EvidencePackage(
        source_id="S-900000001",
        source_name="mrds_record_json",
        origin_url="https://mrdata.usgs.gov/mrds/show-mrds.php?dep_id=1",
        sha256="ab" * 32,
        captured_at=NOW.isoformat(),
        archive_path=str(blob),
        tier="tier_1_primary",
        kind="mrds_record_json",
    )


def make_record(tmp_path: Path, **overrides: Any) -> TangibleRecord:
    fields: dict[str, Any] = {
        "record_id": record_id_for("geology_mining", "test", "k1"),
        "beat": "geology_mining",
        "producer": "test",
        "title": "Sumpter Valley placer",
        "central_finding": "USGS MRDS records Sumpter Valley placer as a gold placer.",
        "reference": "T9S R38E Sec 30, Willamette Meridian · MRDS dep_id 1",
        "record_date": "",
        "score": 72.0,
        "signal": "MINERAL_RECORD",
        "open_question": "Is it under an active claim?",
        "records_to_pull": ("https://mrdata.usgs.gov/mrds/show-mrds.php?dep_id=1",),
        "evidence": (evidence(tmp_path),),
        "excerpt": "Sumpter Valley placer",
        "location": "44.7500, -118.2000",
    }
    fields.update(overrides)
    return TangibleRecord(**fields)


def router(routes: dict[str, Any]) -> httpx.MockTransport:
    """Serve routes by URL prefix; anything else fails the test."""

    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        for prefix, reply in sorted(routes.items(), key=lambda item: -len(item[0])):
            if url.startswith(prefix):
                value = reply(request) if callable(reply) else reply
                if isinstance(value, httpx.Response):
                    return value
                if isinstance(value, bytes):
                    return httpx.Response(200, content=value)
                return httpx.Response(200, json=value)
        pytest.fail(f"unexpected request: {url}")

    return httpx.MockTransport(handle)


def context(
    tmp_path: Path, transport: httpx.BaseTransport | None, **extra: Any
) -> CollectContext:
    store = DossierStore(tmp_path / "out")
    fields: dict[str, Any] = {
        "env": {},
        "archive_dir": store.archive_dir,
        "spool_path": store.root / "spool.db",
        "computed_dir": store.root / "computed",
        "allocate_source_id": store.allocate_source_id,
        "as_of": NOW,
        "beat": "geology_mining",
        "quarantine": "",
        "redact": False,
        "transport": transport,
        "max_attempts": 1,
    }
    fields.update(extra)
    return CollectContext(**fields)


# --- Contract -----------------------------------------------------------------


def test_content_hash_is_stable_and_ignores_the_verdict(tmp_path: Path) -> None:
    record = make_record(tmp_path)
    again = make_record(tmp_path)
    assert record.content_hash == again.content_hash
    verified = record.with_verdict("llm_verified", "llama3.2:triage", "supported")
    assert verified.content_hash == record.content_hash
    changed = make_record(tmp_path, central_finding="something else")
    assert changed.content_hash != record.content_hash


def test_dedupe_keeps_best_score_in_a_fixed_order(tmp_path: Path) -> None:
    low = make_record(tmp_path, score=40.0)
    high = make_record(tmp_path, score=80.0)
    other = make_record(tmp_path, record_id="zzz", score=80.0)
    assert dedupe([low, other, high]) == [high, other]


def test_dossier_ids_and_tiers(tmp_path: Path) -> None:
    verified = make_record(tmp_path).with_verdict("llm_verified", "m", "ok")
    lead = make_record(tmp_path, record_id="b")
    dossier = FieldDossier("geology_mining", "2026-11-27", "x", (verified, lead), ())
    assert dossier.dossier_id == "DOSSIER-2026-11-27-GEOLOGY_MINING"
    assert dossier.verified == (verified,)
    assert dossier.leads == (lead,)
    assert len(dossier.run_id) == 12


# --- Store ----------------------------------------------------------------------


def test_ledger_is_written_and_fsynced_before_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DossierStore(tmp_path)
    dossier = FieldDossier(
        "geology_mining", "2026-11-27", "x", (make_record(tmp_path),), ()
    )

    def boom(_dossier: FieldDossier) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(store, "upsert", boom)
    with pytest.raises(sqlite3.OperationalError):
        store.commit(dossier)
    lines = store.ledger_path.read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["dossier_id"] == "DOSSIER-2026-11-27-GEOLOGY_MINING"
    assert store.count() == 0


def test_store_upserts_and_allocates_custody_ids(tmp_path: Path) -> None:
    store = DossierStore(tmp_path)
    dossier = FieldDossier(
        "geology_mining", "2026-11-27", "x", (make_record(tmp_path),), ()
    )
    assert store.commit(dossier) == 1
    store.commit(dossier)
    assert store.count("geology_mining") == 1
    assert len(store.ledger_path.read_text().splitlines()) == 2
    first, second = store.allocate_source_id(), store.allocate_source_id()
    assert first.startswith("S-9") and int(second[2:]) == int(first[2:]) + 1


# --- Verifier -------------------------------------------------------------------


def test_verifier_refuses_qwen_and_unknown_models() -> None:
    assert choose_model({}) == "llama3.2:triage"
    assert choose_model({"FIELD_DOSSIER_OLLAMA_MODEL": "llama3.2:3b"}) == "llama3.2:3b"
    with pytest.raises(VerifierConfigError, match="Qwen"):
        choose_model({"FIELD_DOSSIER_OLLAMA_MODEL": "qwen2.5:3b"})
    with pytest.raises(VerifierConfigError):
        choose_model({"FIELD_DOSSIER_OLLAMA_MODEL": "mistral:latest"})


def test_verifier_is_loopback_only() -> None:
    assert choose_url({}) == "http://127.0.0.1:11434"
    with pytest.raises(VerifierConfigError):
        choose_url({"FIELD_DOSSIER_OLLAMA_URL": "http://10.0.0.5:11434"})


def ollama(answer: dict[str, Any], seen: list[dict[str, Any]]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "127.0.0.1"
        body = json.loads(request.content)
        seen.append(body)
        return httpx.Response(200, json={"response": json.dumps(answer)})

    return httpx.MockTransport(handle)


def test_supported_record_is_promoted(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    verifier = OllamaVerifier(
        {}, transport=ollama({"supported": True, "reason": "ok"}, seen)
    )
    [record] = verify_all([make_record(tmp_path)], verifier)
    assert record.analysis_tier == "llm_verified"
    assert seen[0]["model"] == "llama3.2:triage"
    assert seen[0]["options"]["temperature"] == 0
    assert "Sumpter Valley placer" in seen[0]["prompt"]


def test_unsupported_record_is_rejected(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    verifier = OllamaVerifier(
        {}, transport=ollama({"supported": False, "reason": "no"}, seen)
    )
    [record] = verify_all([make_record(tmp_path)], verifier)
    assert record.analysis_tier == "llm_rejected"


def test_non_verbatim_excerpt_never_reaches_the_model(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    verifier = OllamaVerifier({}, transport=ollama({"supported": True}, seen))
    record = make_record(tmp_path, excerpt="words the payload never had")
    [checked] = verify_all([record], verifier)
    assert checked.analysis_tier == "rule_based"
    assert "not verbatim" in checked.verifier_note
    assert seen == []


def test_no_verifier_leaves_everything_rule_based(tmp_path: Path) -> None:
    [record] = verify_all([make_record(tmp_path)], None)
    assert record.analysis_tier == "rule_based"


BLM_CASE = {
    "displayFieldName": "CSE_NAME",
    "fieldAliases": {"BLM_PROD": "Product", "CSE_NAME": "Case Name"},
    "fields": [{"name": "BLM_PROD", "type": "esriFieldTypeString"}] * 40,
    "spatialReference": {"wkid": 4326},
    "features": [
        {
            "attributes": {
                "BLM_PROD": "Lode Claim",
                "CSE_DISP": "Active",
                "CSE_TYPE_NR": "384101",
                "CSE_NR": "OR101431438",
                "CSE_NAME": "SILVER ROCK",
                "LOC_DT": 1546300800000,
                "MC_PATENTED": None,
            }
        }
    ],
}


def test_compact_json_shows_the_record_not_the_response_schema() -> None:
    shown = compact_json(json.dumps(BLM_CASE))
    assert shown is not None
    lines = shown.splitlines()
    assert "features[0].attributes.BLM_PROD: Lode Claim" in lines
    assert "features[0].attributes.CSE_TYPE_NR: 384101" in lines
    # The original number stays, with a readable date beside it.
    assert (
        "features[0].attributes.LOC_DT: 1546300800000 (2019-01-01 00:00 UTC)" in lines
    )
    assert not any(
        line.startswith(("fields", "fieldAliases", "spatialReference"))
        for line in lines
    )
    assert not any("MC_PATENTED" in line for line in lines)  # empty values are dropped


def test_compact_json_drops_mrds_bookkeeping_and_leaves_text_alone() -> None:
    mrds = {
        "properties": {
            "deposits": {"dev_st": "Past Producer", "inserted_by": "MRDS migration"},
            "name": [
                {"line": "1", "name": "Revenue Pocket", "update_date": "29-OCT-02"}
            ],
        }
    }
    shown = compact_json(json.dumps(mrds))
    assert shown == (
        "properties.deposits.dev_st: Past Producer\nproperties.name[0].name: Revenue Pocket"
    )
    assert compact_json("Sumpter Valley placer") is None
    assert compact_json("42") is None


def test_verifier_checks_the_source_only_claim_against_the_seal_fields(
    tmp_path: Path,
) -> None:
    seen: list[dict[str, Any]] = []
    verifier = OllamaVerifier({}, transport=ollama({"supported": True}, seen))
    sealed_dir = tmp_path / "blm"  # its own folder: evidence() writes a fixed filename
    sealed_dir.mkdir()
    record = make_record(
        tmp_path,
        central_finding=(
            "BLM MLRS lists lode claim SILVER ROCK, case OR101431438, as Active, "
            "in the Granite search area."
        ),
        excerpt="",
        evidence=(evidence(sealed_dir, json.dumps(BLM_CASE)),),
        details={"verifier_claim": "BLM MLRS case OR101431438 is named SILVER ROCK."},
    )
    [checked] = verify_all([record], verifier)
    assert checked.analysis_tier == "llm_verified"
    prompt = seen[0]["prompt"]
    claim = prompt.split("CLAIM:")[1].split("SOURCE:")[0]
    assert "OR101431438 is named SILVER ROCK" in claim
    assert "Granite search area" not in claim
    assert "features[0].attributes.CSE_NAME: SILVER ROCK" in prompt
    assert "fieldAliases" not in prompt


def test_mrds_and_mlrs_facts_name_their_fields_and_leave_out_desk_context() -> None:
    mineral = MineralRecord(
        dep_id="10032391",
        site_name="Revenue Pocket",
        dev_status="Past Producer",
        latitude=42.36,
        longitude=-123.02,
        codes=("AU",),
        url="https://mrdata.usgs.gov/mrds/show-mrds.php?dep_id=10032391",
    )
    detail = MineralDetail(
        commodity="gold",
        deposit_type="unknown",
        dev_status="Past Producer",
        discovered=None,
        produced=(),
    )
    facts = mrds_facts(mineral, detail)
    assert facts == (
        ("dep_id", "deposits.dep_id", "10032391"),
        ("site name", "name.name", "Revenue Pocket"),
        ("development status", "deposits.dev_st", "Past Producer"),
        ("commodity", "commodity.commod", "gold"),
    )
    assert claim_from("USGS MRDS record", facts) == (
        "USGS MRDS record: dep_id 10032391; site name Revenue Pocket; "
        "development status Past Producer; commodity gold."
    )
    blm = claim_from("BLM MLRS case", mlrs_facts(BLM_CASE["features"][0]["attributes"]))
    assert blm == (
        "BLM MLRS case: case OR101431438; name SILVER ROCK; product Lode Claim; "
        "case type code 384101; disposition Active; location date 2019-01-01."
    )
    for claim in (claim_from("x", facts), blm):
        assert (
            "search area" not in claim
            and "historic" not in claim
            and "County" not in claim
        )


BLM_FACTS = [list(item) for item in mlrs_facts(BLM_CASE["features"][0]["attributes"])]


def test_fact_check_passes_the_records_own_values() -> None:
    assert fact_check(BLM_FACTS, [json.dumps(BLM_CASE)]) is None


@pytest.mark.parametrize(
    ("swap", "failed"),
    [
        (("OR101431438", "OR999999999"), "case"),
        (("Active", "Closed"), "disposition"),
        (("Lode Claim", "Placer Claim"), "product"),
        (("2019-01-01", "2020-01-01"), "location date"),
    ],
)
def test_fact_check_refuses_a_falsified_fact(
    swap: tuple[str, str], failed: str
) -> None:
    old, new = swap
    facts = [
        [label, key, new if value == old else value] for label, key, value in BLM_FACTS
    ]
    reason = fact_check(facts, [json.dumps(BLM_CASE)])
    assert reason is not None and reason.startswith(failed)


def test_fact_check_needs_the_right_field_not_just_the_value() -> None:
    # "Active" is in the record, but as the disposition, not the case name.
    reason = fact_check(
        [["name", "attributes.CSE_NAME", "Active"]], [json.dumps(BLM_CASE)]
    )
    assert reason is not None and "not in the sealed record" in reason


def test_fact_check_keeps_facts_from_one_entry_of_a_feed() -> None:
    feed = [
        {
            "volcano_name": "Great Sitkin",
            "alert_level": "WATCH",
            "color_code": "ORANGE",
        },
        {"volcano_name": "Kilauea", "alert_level": "ADVISORY", "color_code": "YELLOW"},
    ]
    good = [
        ["volcano", "volcano_name", "Kilauea"],
        ["alert level", "alert_level", "ADVISORY"],
    ]
    mixed = [
        ["volcano", "volcano_name", "Kilauea"],
        ["alert level", "alert_level", "WATCH"],
    ]
    assert fact_check(good, [json.dumps(feed)]) is None
    reason = fact_check(mixed, [json.dumps(feed)])
    assert reason is not None and "different entry" in reason


def test_quake_time_fact_matches_the_epoch_field() -> None:
    quake = {
        "properties": {
            "mag": 4.3,
            "place": "18 km SE of Joseph, Oregon",
            "time": 1794296572650,
        }
    }
    facts = [
        ["magnitude", "properties.mag", "4.3"],
        ["time", "properties.time", "2026-11-10 07:42"],
    ]
    assert fact_check(facts, [json.dumps(quake)]) is None
    facts[0][2] = "7.9"
    assert (
        fact_check(facts, [json.dumps(quake)])
        == "magnitude '7.9' is not in the sealed record"
    )


def test_falsified_claim_never_reaches_the_model(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    # A model that says yes to everything, as Llama 3.2 3B nearly did.
    verifier = OllamaVerifier({}, transport=ollama({"supported": True}, seen))
    sealed_dir = tmp_path / "blm"
    sealed_dir.mkdir()
    facts = [
        [label, key, "OR999999999" if label == "case" else value]
        for label, key, value in BLM_FACTS
    ]
    record = make_record(
        tmp_path,
        excerpt="",
        evidence=(evidence(sealed_dir, json.dumps(BLM_CASE)),),
        details={
            "verifier_claim": "BLM MLRS case: case OR999999999.",
            "verifier_facts": facts,
        },
    )
    [checked] = verify_all([record], verifier)
    assert checked.analysis_tier == "rule_based"
    assert checked.verifier_note.startswith("fact check failed: case")
    assert seen == []


def test_empty_source_is_never_sent(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    verifier = OllamaVerifier({}, transport=ollama({"supported": True}, seen))
    sealed_dir = tmp_path / "empty"
    sealed_dir.mkdir()
    record = make_record(tmp_path, excerpt="", evidence=(evidence(sealed_dir, "   "),))
    [checked] = verify_all([record], verifier)
    assert checked.analysis_tier == "rule_based"
    assert checked.verifier_note == "not sent: nothing to show the model"
    assert seen == []


# --- Redaction and conversion ---------------------------------------------------------


def test_scrub_drops_editor_only_always_and_coordinates_when_redacting() -> None:
    receipt = {
        "editor_only": {"lat": 1},
        "site": "x",
        "centroid": [1, 2],
        "nested": [{"lat": 3}],
    }
    assert scrub(receipt, redact=False) == {
        "site": "x",
        "centroid": [1, 2],
        "nested": [{"lat": 3}],
    }
    assert scrub(receipt, redact=True) == {"site": "x", "nested": [{}]}


def test_packet_from_an_engine_is_redacted_for_a_sensitive_beat(tmp_path: Path) -> None:
    artifact = SourceArtifact(
        "S-1",
        "tier_1_primary",
        "https://example.org/a",
        "cd" * 32,
        str(tmp_path / "a"),
        NOW,
        {"kind": "page"},
    )
    packet = Spec1LeadPacket(
        lead_id="lead-1",
        timestamp=NOW,
        adapter_name="ubik_spectral",
        anomaly_score=75.0,
        evidence_bar_passed=True,
        source_artifacts=[artifact],
        verbatim_excerpts={"S-1": "a fire at the mill"},
        paste_ready_prompt="",
        public_question="What happened?",
        public_interest_reason="A fire killed four at 44.1234, -122.3456.",
        receipt_details={
            "site": "Old Mill",
            "centroid": [44.1, -122.3],
            "location": "44.1, -122.3",
        },
    )
    record = packet_to_record(
        packet,
        context(tmp_path, None, beat="sacred_heritage", redact=True, quarantine="Q"),
    )
    assert record.title == "Old Mill"
    assert record.central_finding == "A fire killed four at [coordinates withheld]."
    assert "centroid" not in record.details
    assert record.location == REDACTED_LOCATION
    assert record.quarantine == "Q"
    assert record.analysis_tier == "rule_based"


# --- Parsers --------------------------------------------------------------------------


def xlsx(rows: list[list[str]]) -> bytes:
    strings: list[str] = []
    sheet_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row):
            strings.append(value)
            cells.append(f'<c r="{chr(65 + c)}{r}" t="s"><v>{len(strings) - 1}</v></c>')
        sheet_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as book:
        book.writestr(
            "xl/sharedStrings.xml",
            f'<sst xmlns="{ns}">'
            + "".join(f"<si><t>{s}</t></si>" for s in strings)
            + "</sst>",
        )
        book.writestr(
            "xl/worksheets/sheet1.xml",
            f'<worksheet xmlns="{ns}"><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>',
        )
    return buffer.getvalue()


COVERS = [
    [
        "Ref#",
        "Prefix",
        "Property Name",
        "Status",
        "Request Type",
        "Restricted Address",
        "State",
    ],
    [
        "64500512",
        "MC",
        "Native American Archeological Sites of the Oregon Coast MPS",
        "",
        "Multiple Cover Sheet",
        "0",
        " OR",
    ],
    [
        "64599999",
        "MC",
        "Native American Village Sites MPS",
        "",
        "Multiple Cover Sheet",
        "1",
        " OR",
    ],
    [
        "64500497",
        "MC",
        "Barns of Linn County, Oregon MPS",
        "",
        "Multiple Cover Sheet",
        "0",
        " OR",
    ],
]


def test_xlsx_reader_and_restriction_flag() -> None:
    rows = read_xlsx_rows(xlsx(COVERS))
    assert rows[0]["Property Name"].startswith("Native American Archeological")
    assert [is_restricted(row) for row in rows] == [False, True, False]


def test_covers_link_is_found_on_the_downloads_page() -> None:
    html = '<a href="/x/national-register-listed_1.xlsx">a</a><a href="/x/national-register-mps-covers_20260522.xlsx">b</a>'
    assert covers_link(html) == (
        "https://www.nps.gov/x/national-register-mps-covers_20260522.xlsx"
    )


def test_plss_reference_from_mrds() -> None:
    block = {
        "township": "009 S",
        "range": "038 E",
        "section": "30",
        "meridian": "Willamette",
    }
    assert plss_reference(block) == "T9S R38E Sec 30, Willamette Meridian"
    assert plss_reference([block]) == plss_reference(block)
    assert plss_reference(None) == ""


def test_verbatim_window_is_a_span_of_the_page() -> None:
    page = "The   old town of\nGranite is now a ghost town, the paper said."
    span = verbatim_window(page, "ghost town", width=20)
    assert span is not None and "ghost town" in span
    assert span in " ".join(page.split())
    assert verbatim_window(page, "airship") is None


def test_nara_keeps_only_unrestricted_descriptions() -> None:
    assert nara_unrestricted({"accessRestriction": {"status": "Unrestricted"}})
    assert not nara_unrestricted(
        {"accessRestriction": {"status": "Restricted - Partly"}}
    )
    assert not nara_unrestricted({})


def test_nara_needs_a_key(tmp_path: Path) -> None:
    with pytest.raises(NotConfigured):
        build_nara(context(tmp_path, None))


# --- Adapters end to end (mocked) -------------------------------------------------------

MRDS_GML = b"""<?xml version='1.0' encoding="UTF-8" ?>
<wfs:FeatureCollection xmlns:ms="http://mapserver.gis.umn.edu/mapserver"
  xmlns:gml="http://www.opengis.net/gml" xmlns:wfs="http://www.opengis.net/wfs">
<gml:featureMember><ms:mrds gml:id="mrds.1">
  <ms:geometry><gml:Point><gml:pos>44.753750 -118.109640</gml:pos></gml:Point></ms:geometry>
  <ms:dep_id>10000001</ms:dep_id><ms:site_name>Cracker Creek Placer</ms:site_name>
  <ms:dev_stat>Past Producer</ms:dev_stat><ms:code_list>AU AG</ms:code_list>
  <ms:url>https://mrdata.usgs.gov/mrds/show-mrds.php?dep_id=10000001</ms:url>
</ms:mrds></gml:featureMember>
<gml:featureMember><ms:mrds gml:id="mrds.2">
  <ms:geometry><gml:Point><gml:pos>44.75 -118.11</gml:pos></gml:Point></ms:geometry>
  <ms:dep_id>10000002</ms:dep_id><ms:site_name>Moly Occurrence</ms:site_name>
  <ms:dev_stat>Occurrence</ms:dev_stat><ms:code_list>MO</ms:code_list><ms:url></ms:url>
</ms:mrds></gml:featureMember>
</wfs:FeatureCollection>"""

MRDS_JSON = {
    "properties": {
        "name": "Cracker Creek Placer",
        "deposits": {"dep_tp": "Placer", "dev_st": "Past Producer", "disc_yr": "1862"},
        "commodity": [{"commod": "Gold", "import": "Primary"}],
        "plss_coordinates": {
            "township": "009 S",
            "range": "038 E",
            "section": "30",
            "meridian": "Willamette",
        },
        "bib_references": {
            "refs": "Lindgren, W., 1901, The gold belt of the Blue Mountains."
        },
    }
}

QUAKE = {
    "type": "Feature",
    "id": "uw61000001",
    "properties": {
        "mag": 3.1,
        "magType": "ml",
        "place": "12 km NE of Mount Hood, Oregon",
        "time": 1795700000000,
        "net": "uw",
        "title": "M 3.1 - 12 km NE of Mount Hood, Oregon",
        "detail": "https://earthquake.usgs.gov/fdsnws/event/1/query?eventid=uw61000001&format=geojson",
    },
    "geometry": {"type": "Point", "coordinates": [-121.6, 45.4, 5.2]},
}

MLRS = {
    "features": [
        {
            "attributes": {
                "OBJECTID": 77,
                "CSE_NR": "ORMC123456",
                "LEG_CSE_NR": "ORMC 1234",
                "CSE_NAME": "GOLD BUG #3",
                "CSE_DISP": "ACTIVE",
                "CSE_TYPE_NR": "384201",
                "QLTY": "1: MIDPOINT\nTYPICAL QUARTER SECTION",
                "LOC_DT": 1577836800000,
                "MC_PATENTED": "N",
            }
        }
    ]
}


def geology_routes() -> dict[str, Any]:
    def events(request: httpx.Request) -> Any:
        query = parse_qs(urlsplit(str(request.url)).query)
        if "eventid" in query:
            return QUAKE
        return {"type": "FeatureCollection", "features": [QUAKE]}

    def mlrs(request: httpx.Request) -> Any:
        query = parse_qs(urlsplit(str(request.url)).query)
        assert "orderByFields" not in query
        return MLRS

    def mrds(request: httpx.Request) -> Any:
        query = parse_qs(urlsplit(str(request.url)).query)
        return (
            MRDS_GML
            if "-118.2" in query["bbox"][0]
            else MRDS_GML.replace(b"10000001", b"10000009")
        )

    return {
        "https://earthquake.usgs.gov/fdsnws/event/1/query": events,
        "https://nlsdbpubgis.blm.gov/": mlrs,
        "https://mrdata.usgs.gov/services/wfs/mrds": mrds,
        "https://mrdata.usgs.gov/mrds/show-mrds.php": MRDS_JSON,
        "https://volcanoes.usgs.gov/": [
            {
                "obs_abbr": "avo",
                "volcano_name": "Great Sitkin",
                "notice_identifier": "n1",
            }
        ],
    }


def test_geology_adapter_seals_mrds_mlrs_and_quakes(tmp_path: Path) -> None:
    from field_dossier.collectors import District

    ctx = context(tmp_path, router(geology_routes()))
    adapter = GeologyMiningAdapter(
        districts=(District("sumpter", "Sumpter", "Baker", 44.751, -118.203),),
        **ctx.adapter_kwargs(),
    )
    result = run_adapter(adapter, ctx)
    assert result.errors == []
    by_signal = {record.signal: record for record in result.records}
    assert set(by_signal) == {"SEISMIC_EVENT", "MINING_CLAIM", "MINERAL_RECORD"}
    mrds = by_signal["MINERAL_RECORD"]
    assert mrds.reference.startswith("T9S R38E Sec 30, Willamette Meridian")
    assert "gold placer" in mrds.central_finding
    claim = by_signal["MINING_CLAIM"]
    assert "ORMC123456" in claim.reference and "placer" in claim.title
    assert "Data quality flag: 1: MIDPOINT." in claim.central_finding
    for record in result.records:
        for item in record.evidence:
            assert len(item.sha256) == 64
            assert Path(item.archive_path).is_file()


def test_sacred_heritage_never_requests_geometry(tmp_path: Path) -> None:
    seen: list[str] = []

    def nrhp(request: httpx.Request) -> Any:
        seen.append(str(request.url))
        return {
            "features": [
                {
                    "attributes": {
                        "OBJECTID": 5,
                        "RESNAME": "Indian Shaker Church and Gulick Homestead",
                        "NRIS_Refnum": "78003087",
                        "ResType": "building",
                        "City": "The Dalles",
                        "County": "Wasco",
                        "CertDate": "1978-04-",
                        "NARA_URL": "https://catalog.archives.gov/id/77851410",
                    }
                }
            ]
        }

    ctx = context(
        tmp_path,
        router({"https://mapservices.nps.gov/": nrhp}),
        beat="sacred_heritage",
        redact=True,
    )
    result = run_adapter(SacredHeritageAdapter(**ctx.adapter_kwargs()), ctx)
    [record] = result.records
    assert all("returnGeometry=false" in url for url in seen)
    assert "Dead+Indian" in seen[0] or "Dead%20Indian" in seen[0]
    assert record.location == f"Wasco County, Oregon; {REDACTED_LOCATION}"
    assert "The Dalles" not in json.dumps(record.as_ledger_row())


# --- Replay -------------------------------------------------------------------------------


def test_recording_then_replay_returns_the_same_bytes(tmp_path: Path) -> None:
    live = router({"https://example.org/": {"a": 1}})
    recorder = RecordingTransport(live)
    with httpx.Client(transport=recorder) as client:
        first = client.get("https://example.org/x", params={"b": "2", "a": "1"}).content
    path = tmp_path / "f.json.gz"
    assert recorder.save(path) == 1
    replay = ReplayTransport(Fixture.load(path))
    with httpx.Client(transport=replay) as client:
        assert client.get("https://example.org/x?a=1&b=2").content == first
        assert client.get("https://example.org/missing").status_code == 404


def test_offline_beat_falls_back_to_fixture_and_marks_it(tmp_path: Path) -> None:
    calls: list[bool] = []

    def collect(ctx: CollectContext) -> CollectResult:
        calls.append(ctx.fixture)
        if not ctx.fixture:
            return CollectResult(errors=["ConnectError"])
        record = make_record(tmp_path)
        return CollectResult(records=[record])

    from field_dossier.beats import Beat

    beat = Beat(
        "geology_mining", "Geo", "rubric", ("d",), (Producer("p", "Probe", collect),)
    )
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    recorder = RecordingTransport(router({"https://example.org/": {}}))
    with httpx.Client(transport=recorder) as client:
        client.get("https://example.org/")
    recorder.save(fixtures / "geology_mining__p.json.gz")

    store = DossierStore(tmp_path / "out")
    options = RunOptions(env={}, as_of=NOW, fixture_dir=fixtures)
    outcome = run_beat(beat, store, options, None)
    assert calls == [False, True]
    assert outcome.dossier.sources[0].state == "fixture"
    assert len(outcome.dossier.records) == 1
    assert outcome.html_path.read_text().count("FIELD DOSSIER") >= 1


# --- Beats and broadsheet ---------------------------------------------------------------------


def test_six_beats_with_their_guardrails() -> None:
    assert [beat.slug for beat in BEATS] == [
        "geology_mining",
        "ghost_towns_trails",
        "sacred_heritage",
        "uap_ancient",
        "folklore_haunted",
        "esoteric_systems",
    ]
    assert BEAT_BY_SLUG["sacred_heritage"].redact_sensitive_coords
    assert not any(
        b.redact_sensitive_coords for b in BEATS if b.slug != "sacred_heritage"
    )
    assert BEAT_BY_SLUG["uap_ancient"].banner == ANOMALY_BANNER
    assert BEAT_BY_SLUG["folklore_haunted"].banner == CULTURAL_BANNER
    assert BEAT_BY_SLUG["esoteric_systems"].banner == SYMBOLIC_BANNER
    engines = {p.key for b in BEATS for p in b.producers}
    assert {
        "valis_uap",
        "trantor_antiquity",
        "ubik_spectral",
        "gnosis_mystic",
        "eschaton_prophecy",
    } <= engines


def test_broadsheet_has_every_section(tmp_path: Path) -> None:
    beat = BEAT_BY_SLUG["uap_ancient"]
    verified = make_record(tmp_path).with_verdict(
        "llm_verified", "llama3.2:triage", "ok"
    )
    lead = make_record(tmp_path, record_id="lead", title="A <script> title")
    dossier = FieldDossier(
        "uap_ancient",
        "2026-11-27",
        "2026-11-27T17:00Z",
        (verified, lead),
        (SourceStatus("p", "Probe", "live", 2),),
    )
    html = renderer.render(beat, dossier)
    for title in (
        "<h1>[FIELD DOSSIER]</h1>",
        "<h2>[TANGIBLE SUMMARY]</h2>",
        "<h2>[FIELD RECORD]</h2>",
        "<h3>[TANGIBLE DATA]</h3>",
        "<h3>[TANGIBLE LEADS]</h3>",
        "<h3>[FEED PROMPT]</h3>",
        "<h4>[A &lt;script&gt; title]</h4>",
        "<title>[Field Dossier — ",
    ):
        assert title in html, title
    for needle in (
        "NOTITIA CIVICA · FIELD RESEARCH DESK",
        "FIELD DOSSIER",
        "EDITION 2026-11-27 · AS OF 2026-11-27T17:00Z · ID DOSSIER-2026-11-27-UAP_ANCIENT",
        f"run-{dossier.run_id}",
        "TANGIBLE SUMMARY",
        "TANGIBLE DATA",
        "TANGIBLE LEADS",
        "FEED PROMPT",
        "Signal &amp; Confidence",
        "Central finding",
        "Primary records to pull",
        "Open question",
        "Top unresolved question",
        escape(ANOMALY_BANNER),
        "#F7F4EC",
        "#1C1A17",
        "sha256:" + "ab" * 32,
    ):
        assert needle in html, needle
    for selector in (".entry", ".col", ".feed-box"):
        block = html.split(f"{selector} {{", 1)[1].split("}", 1)[0]
        assert "break-inside: avoid" in block, selector
    assert "<script>" not in html
    assert "purple" not in html.lower()


# --- Exact facts on the other beats ---------------------------------------------------


def test_text_fact_must_be_in_the_sealed_page() -> None:
    page = "WEIRD LIGHTS. A mysterious  airship was seen over the valley last night."
    assert fact_check([["phrase", "@text", "mysterious airship"]], [page]) is None
    reason = fact_check([["phrase", "@text", "flying saucer"]], [page])
    assert reason == "phrase 'flying saucer' is not in the sealed text"


def test_facts_in_a_nested_list_come_from_one_entry() -> None:
    sealed = json.dumps(
        {
            "engine": "prophecy_calendar",
            "events": [
                {"on": "2026-03-03", "kind": "eclipse", "name": "Total lunar eclipse"},
                {
                    "on": "2026-04-15",
                    "kind": "station",
                    "name": "Mercury stationary direct",
                },
            ],
        }
    )
    good = [
        ["event", "events.name", "Total lunar eclipse"],
        ["date", "events.on", "2026-03-03"],
    ]
    swapped = [
        ["event", "events.name", "Total lunar eclipse"],
        ["date", "events.on", "2026-04-15"],
    ]
    assert fact_check(good, [sealed]) is None
    reason = fact_check(swapped, [sealed])
    assert reason is not None and "different entry" in reason


def test_heritage_facts_never_carry_a_city_or_coordinates() -> None:
    attrs = {
        "NRIS_Refnum": "89000202",
        "RESNAME": "Tribal Hall",
        "City": "Coos Bay",
        "County": "Coos",
        "ResType": "building",
        "CertDate": "1989-03-",
        "Latitude": 43.36,
        "Longitude": -124.21,
    }
    facts = nrhp_facts(attrs, with_city=False)
    keys = {key for _, key, _ in facts}
    assert "attributes.City" not in keys
    assert not any("Lat" in key or "Long" in key for key in keys)
    assert "Coos Bay" not in claim_from("National Register listing", facts)
    assert ("city", "attributes.City", "Coos Bay") in nrhp_facts(attrs)


def test_cover_facts_are_checked_against_the_sealed_spreadsheet(tmp_path: Path) -> None:
    book = xlsx(COVERS)
    blob = tmp_path / "covers.xlsx"
    blob.write_bytes(book)
    record = make_record(tmp_path, evidence=(evidence(tmp_path),))
    sealed = dataclasses.replace(record.evidence[0], archive_path=str(blob))
    parts = sealed_parts(dataclasses.replace(record, evidence=(sealed,)))
    row = dict(zip(COVERS[0], COVERS[1], strict=True))
    facts = present_facts("", (("reference", "Ref#"), ("name", "Property Name")), row)
    assert fact_check(facts, parts) is None
    wrong = [(label, key, "X" + value) for label, key, value in facts]
    assert fact_check(wrong, parts) is not None


def test_no_facts_writes_no_claim() -> None:
    assert claim_from("NARA catalog description", ()) == ""


# --- code_verified: a whole claim checked in code, not confirmed by the model ---------


def press_record(tmp_path: Path, page: str, *, fully: bool = True) -> TangibleRecord:
    sealed_dir = tmp_path / "page"
    sealed_dir.mkdir(exist_ok=True)
    return make_record(
        tmp_path,
        excerpt="",
        evidence=(evidence(sealed_dir, page),),
        details={
            "verifier_claim": "This newspaper passage uses the phrase “flying saucer”.",
            "verifier_facts": [["phrase", "@text", "flying saucer"]],
            "claim_fully_checked": fully,
        },
    )


PAGE = "SKY MYSTERY. Farmers report a flying saucer over the ridge on Tuesday."


@pytest.mark.parametrize(
    ("answer", "fully", "tier"),
    [
        (
            {"supported": False, "reason": "a phrase, not a genre"},
            True,
            "code_verified",
        ),
        ({"supported": True, "reason": "ok"}, True, "llm_verified"),
        ({"supported": False, "reason": "no"}, False, "llm_rejected"),
        ({"reason": "no yes/no"}, True, "code_verified"),
    ],
)
def test_a_fully_checked_claim_the_model_refuses_is_code_verified(
    tmp_path: Path, answer: dict[str, Any], fully: bool, tier: str
) -> None:
    verifier = OllamaVerifier({}, transport=ollama(answer, []))
    [checked] = verify_all([press_record(tmp_path, PAGE, fully=fully)], verifier)
    assert checked.analysis_tier == tier
    if tier == "code_verified":
        assert checked.verifier_note.startswith("whole claim checked exactly in code")


def test_code_verified_never_covers_a_failed_fact_check(tmp_path: Path) -> None:
    seen: list[dict[str, Any]] = []
    verifier = OllamaVerifier({}, transport=ollama({"supported": False}, seen))
    page = "SKY MYSTERY. Farmers report strange lights over the ridge."
    [checked] = verify_all([press_record(tmp_path, page)], verifier)
    assert checked.analysis_tier == "rule_based"
    assert checked.verifier_note.startswith("fact check failed: phrase")
    assert seen == []


def test_code_verified_records_are_tangible_data_under_their_own_tier(
    tmp_path: Path,
) -> None:
    base = make_record(tmp_path)
    code = dataclasses.replace(base, record_id="b").with_verdict(
        "code_verified", "m", "x"
    )
    llm = dataclasses.replace(base, record_id="a").with_verdict(
        "llm_verified", "m", "ok"
    )
    lead = dataclasses.replace(base, record_id="c").with_verdict(
        "llm_rejected", "m", "no"
    )
    dossier = FieldDossier(
        beat="uap_ancient",
        edition_date="2026-11-29",
        as_of=NOW.isoformat(),
        records=(llm, code, lead),
        sources=(),
    )
    assert dossier.verified == (llm, code)
    assert dossier.llm_verified == (llm,)
    assert dossier.code_verified == (code,)
    assert dossier.leads == (lead,)
    assert code.analysis_tier == "code_verified"


def test_a_code_verified_record_is_published_as_its_checked_claim_only() -> None:
    details = {"verifier_claim": "This newspaper passage uses the phrase “airship”."}
    finding = "An airship was seen over The Dalles."
    assert public_claim("code_verified", finding, details) == details["verifier_claim"]
    assert public_claim("llm_verified", finding, details) == finding
    assert public_claim("code_verified", finding, {}) == finding


def test_the_broadsheet_scopes_a_code_verified_entry_to_what_the_source_says(
    tmp_path: Path,
) -> None:
    claim = "This newspaper passage uses the phrase “airship”."
    record = make_record(
        tmp_path,
        central_finding="An airship was seen over The Dalles.",
        details={"verifier_claim": claim, "claim_fully_checked": True},
    ).with_verdict("code_verified", "m", "whole claim checked exactly in code")
    html = renderer.data_entry(record)
    assert "CODE_VERIFIED" in html
    assert "Verified claim" in html and "phrase “airship”" in html
    assert "Not that what it reports happened" in html
    assert "An airship was seen" not in html
