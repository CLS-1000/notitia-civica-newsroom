from __future__ import annotations

import json
from pathlib import Path

from newsroom.penfield_desk.fleet import ENGINE_BY_KEY, _mazer


def test_defense_contracts_runner_without_dockets() -> None:
    assert ENGINE_BY_KEY["mazer_defense"].blocker({}) is None
    adapter = _mazer({})
    assert adapter._dockets == []


def test_defense_contracts_runner_loads_dockets_from_env(tmp_path: Path) -> None:
    dockets_file = tmp_path / "dockets.jsonl"
    dockets_file.write_text(
        json.dumps(
            {
                "kind": "gao_protest",
                "docket": "B-423456.1",
                "url": "https://www.gao.gov/products/b-423456.1",
                "outcome": "sustained",
                "awardee_as_named": "Acme Defense LLC",
                "award_id": "W911NF-26-C-0001",
                "issued": "2026-10-01",
                "finding": "We sustain the protest because the agency failed to evaluate price realism.",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    adapter = _mazer({"DEFENSE_DOCKETS_PATH": str(dockets_file)})
    assert len(adapter._dockets) == 1
    assert adapter._dockets[0].number == "B-423456.1"
    assert adapter._dockets[0].sustained


def test_archaeology_lidar_runner_requires_survey_areas(tmp_path: Path) -> None:
    from newsroom.penfield_desk.fleet import _archaeology_lidar

    assert (
        ENGINE_BY_KEY["trantor_antiquity"].blocker({})
        == "Set ARCHAEOLOGY_SURVEY_AREAS in the desk's environment."
    )

    areas_file = tmp_path / "survey_areas.jsonl"
    areas_file.write_text(
        json.dumps(
            {
                "name": "Malheur Ridge",
                "latitude": 43.25,
                "longitude": -118.85,
                "county": "Harney",
                "state": "OR",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert ENGINE_BY_KEY["trantor_antiquity"].blocker(
        {"ARCHAEOLOGY_SURVEY_AREAS": str(areas_file)}
    ) is None
    adapter = _archaeology_lidar({"ARCHAEOLOGY_SURVEY_AREAS": str(areas_file)})
    assert list(adapter._areas) == ["43.2500,-118.8500"]
