"""docs/fleet-inputs.md and .env.example stay true to what Fleet Control reads."""

from __future__ import annotations

import importlib
import re
from pathlib import Path

import pytest

from newsroom.penfield_desk.fleet import ENGINES

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "fleet-inputs.md"
FLEET = ROOT / "newsroom" / "penfield_desk" / "fleet.py"
ENV_EXAMPLE = ROOT / ".env.example"

_EXAMPLE = re.compile(r"<!-- loader: ([\w.]+) -->\n```(\w+)\n(.*?)\n```", re.DOTALL)
EXAMPLES = _EXAMPLE.findall(DOC.read_text(encoding="utf-8"))
SUFFIX = {"jsonl": ".jsonl", "tle": ".txt", "text": ".txt"}


def test_doc_has_an_example_for_every_loader() -> None:
    assert len(EXAMPLES) == 9


@pytest.mark.parametrize(
    ("loader", "kind", "body"), EXAMPLES, ids=[e[0] for e in EXAMPLES]
)
def test_every_example_loads_with_the_engines_own_loader(
    tmp_path: Path, loader: str, kind: str, body: str
) -> None:
    module, name = loader.rsplit(".", 1)
    load = getattr(importlib.import_module(f"spec1_bridge.adapters.{module}"), name)
    path = tmp_path / f"example{SUFFIX[kind]}"
    path.write_text(body + "\n", encoding="utf-8")
    result = load(str(path)) if name == "load_watched_domains" else load(path)
    if name == "load_dockets_jsonl":
        accepted, rejected = result
        assert rejected == []
        assert len(accepted) == 1
    else:
        assert len(result) >= 1


def test_every_setting_fleet_reads_is_in_env_example() -> None:
    source = FLEET.read_text(encoding="utf-8")
    read = set(re.findall(r'env(?:\.get\(|\[)"([A-Z0-9_]+)"', source))
    read |= {name for engine in ENGINES for name in engine.requires}
    documented = set(
        re.findall(r"^#? ?([A-Z0-9_]+)=", ENV_EXAMPLE.read_text(), re.MULTILINE)
    )
    assert read, "found no settings in fleet.py"
    assert sorted(read - documented) == []
