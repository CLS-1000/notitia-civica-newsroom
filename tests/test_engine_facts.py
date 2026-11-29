"""The shared engines' Field Dossier records get exact facts, checked before the model.

Each engine is run on its own offline fixtures (its test module's router), its
packet is locked into a dossier record, and the verifier runs against what the
engine actually sealed. The engines and their receipts are not changed, so the
World State Brief, which reads the engines directly, sees nothing new.
"""

from __future__ import annotations

import copy
import dataclasses
from pathlib import Path
from typing import Any

import pytest
import test_archaeology_lidar as lidar
import test_esoteric_philosophy as eso
import test_living_folklore as lore
from test_field_dossier import context, ollama

from field_dossier.collectors import packet_to_record
from field_dossier.engine_facts import BUILDERS, engine_facts
from field_dossier.records import TangibleRecord
from field_dossier.verifier import OllamaVerifier, verify_all
from spec1_bridge.contracts import Spec1LeadPacket


def folklore(tmp_path: Path) -> Spec1LeadPacket:
    [packet] = lore.harvest(tmp_path, lore.router(*lore.TWO_PAPERS)).packets
    return packet


def esoteric(tmp_path: Path) -> Spec1LeadPacket:
    [packet] = eso.harvest(tmp_path, eso.router()).packets
    return packet


def archaeology(tmp_path: Path) -> Spec1LeadPacket:
    mock = lidar.router(lidar.with_ditch(lidar.hillside()))
    [packet] = lidar.harvest(tmp_path, mock).packets
    return packet


ENGINES = {"folklore": folklore, "esoteric": esoteric, "archaeology": archaeology}
FULLY = {"folklore": False, "esoteric": True, "archaeology": True}


def record(tmp_path: Path, engine: str) -> tuple[Spec1LeadPacket, TangibleRecord]:
    packet = ENGINES[engine](tmp_path / "engine")
    return packet, packet_to_record(packet, context(tmp_path, None))


def verify(rec: TangibleRecord, answer: dict[str, Any]) -> tuple[TangibleRecord, list]:
    seen: list[dict[str, Any]] = []
    verifier = OllamaVerifier({}, transport=ollama(answer, seen))
    [checked] = verify_all([rec], verifier)
    return checked, seen


def test_every_shared_engine_has_a_builder() -> None:
    assert set(BUILDERS) == {"ubik_spectral", "trantor_antiquity", "gnosis_mystic"}


def test_other_producers_get_nothing() -> None:
    assert engine_facts("finance_markets", {"anything": 1}) == {}


def test_folklore_claim_and_facts(tmp_path: Path) -> None:
    _, rec = record(tmp_path, "folklore")
    assert rec.details["verifier_claim"] == (
        "A newspaper passage names Black Diamond Mine beside a fatal fire."
    )
    facts = rec.details["verifier_facts"]
    assert facts[0] == ["site", "@text", "Black Diamond Mine"]
    assert [f[0] for f in facts[1:]] == ["passage", "passage"]  # one per paper


def test_esoteric_claim_and_facts(tmp_path: Path) -> None:
    _, rec = record(tmp_path, "esoteric")
    labels = [f[0] for f in rec.details["verifier_facts"]]
    assert "term" in labels and "registry number" in labels and "EIN" in labels
    claim = rec.details["verifier_claim"]
    assert claim.startswith("The movement's own published page uses the words")
    assert (
        "Hermetic" not in claim
    )  # the tradition is the engine's reading, not a source


def test_archaeology_claim_and_facts(tmp_path: Path) -> None:
    _, rec = record(tmp_path, "archaeology")
    labels = [f[0] for f in rec.details["verifier_facts"]]
    assert labels[:2] == ["lidar raster", "cell size"]
    assert "commodity" in labels
    assert (
        "the USGS MRDS record lists primary commodity gold"
        in rec.details["verifier_claim"]
    )


@pytest.mark.parametrize("engine", list(ENGINES))
def test_true_facts_pass_and_the_model_decides(tmp_path: Path, engine: str) -> None:
    _, rec = record(tmp_path, engine)
    checked, seen = verify(rec, {"supported": True, "reason": "ok"})
    assert checked.analysis_tier == "llm_verified", checked.verifier_note
    assert len(seen) == 1
    assert rec.details["verifier_claim"] in seen[0]["prompt"]


@pytest.mark.parametrize("engine", list(ENGINES))
def test_a_model_refusal_is_code_verified_only_when_fully_checked(
    tmp_path: Path, engine: str
) -> None:
    _, rec = record(tmp_path, engine)
    checked, _ = verify(rec, {"supported": False, "reason": "no"})
    expected = "code_verified" if FULLY[engine] else "llm_rejected"
    assert checked.analysis_tier == expected, checked.verifier_note


def falsify(rec: TangibleRecord, index: int) -> TangibleRecord:
    details = copy.deepcopy(rec.details)
    fact = details["verifier_facts"][index]
    fact[2] = "0" if fact[2].isdigit() else f"{fact[2]} Zzyzx"
    return dataclasses.replace(rec, details=details)


def test_an_excerpt_in_the_second_of_two_json_seals_passes_precheck(
    tmp_path: Path,
) -> None:
    # Two JSON payloads joined are not JSON; each must be checked on its own.
    _, rec = record(tmp_path, "folklore")
    second = rec.details["verifier_facts"][2][2]
    checked, seen = verify(
        dataclasses.replace(rec, excerpt=second), {"supported": True, "reason": "ok"}
    )
    assert checked.analysis_tier == "llm_verified", checked.verifier_note
    assert len(seen) == 1


@pytest.mark.parametrize("engine", list(ENGINES))
def test_every_falsified_fact_is_refused_before_the_model(
    tmp_path: Path, engine: str
) -> None:
    _, rec = record(tmp_path, engine)
    count = len(rec.details["verifier_facts"])
    assert count >= 2
    for index in range(count):
        bad = falsify(rec, index)
        checked, seen = verify(bad, {"supported": True, "reason": "fooled"})
        assert checked.analysis_tier == "rule_based", (index, checked.verifier_note)
        assert checked.verifier_note.startswith("fact check failed:")
        assert seen == []


@pytest.mark.parametrize("engine", list(ENGINES))
def test_the_engine_packet_is_left_as_it_was(tmp_path: Path, engine: str) -> None:
    packet, rec = record(tmp_path, engine)
    for key in ("verifier_claim", "verifier_facts", "claim_fully_checked"):
        assert key not in packet.receipt_details
        assert key in rec.details
