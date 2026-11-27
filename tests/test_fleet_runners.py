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
