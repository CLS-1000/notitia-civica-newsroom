from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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

    assert (
        ENGINE_BY_KEY["trantor_antiquity"].blocker(
            {"ARCHAEOLOGY_SURVEY_AREAS": str(areas_file)}
        )
        is None
    )
    adapter = _archaeology_lidar({"ARCHAEOLOGY_SURVEY_AREAS": str(areas_file)})
    assert list(adapter._areas) == ["43.2500,-118.8500"]


def test_esoteric_philosophy_runner_requires_movements(tmp_path: Path) -> None:
    from newsroom.penfield_desk.fleet import _esoteric_philosophy

    assert (
        ENGINE_BY_KEY["gnosis_mystic"].blocker({})
        == "Set ESOTERIC_MOVEMENTS_PATH in the desk's environment."
    )

    movements_file = tmp_path / "movements.jsonl"
    movements_file.write_text(
        json.dumps(
            {
                "name": "Cascadia Study Circle",
                "region": "Portland",
                "state": "OR",
                "description_url": "https://example.org/about",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert (
        ENGINE_BY_KEY["gnosis_mystic"].blocker(
            {"ESOTERIC_MOVEMENTS_PATH": str(movements_file)}
        )
        is None
    )
    adapter = _esoteric_philosophy({"ESOTERIC_MOVEMENTS_PATH": str(movements_file)})
    assert list(adapter._movements) == ["OR:cascadia-study-circle"]


def test_uap_telemetry_runner_requires_reports_and_tle(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from spec1_bridge.adapters import aerospace_uap

    assert (
        ENGINE_BY_KEY["valis_uap"].blocker({})
        == "Set UAP_REPORTS_PATH, UAP_TLE_PATH in the desk's environment."
    )

    reports_file = tmp_path / "nuforc.jsonl"
    reports_file.write_text(
        json.dumps(
            {
                "id": "NUFORC-1",
                "occurred": "2026-10-01T05:00:00+00:00",
                "latitude": 45.52,
                "longitude": -122.67,
                "summary": "Silent triangle moving steadily.",
                "witness_name": "Should Not Be Stored",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    def _tle_line(body: str) -> str:
        total = sum(
            int(c) if c.isdigit() else (1 if c == "-" else 0) for c in body[:68]
        )
        return f"{body[:68]}{total % 10}"

    line1 = _tle_line(
        "1 99999U 26001A   26274.20833333  .00000000  00000-0  00000-0 0  999"
    )
    line2 = _tle_line(
        "2 99999   0.0000   0.0000 0001000   0.0000   0.0000 15.50000000    0"
    )
    tle_file = tmp_path / "gp.txt"
    tle_file.write_text(f"EQUATORIAL-SAT\n{line1}\n{line2}\n", encoding="utf-8")

    env = {"UAP_REPORTS_PATH": str(reports_file), "UAP_TLE_PATH": str(tle_file)}
    assert ENGINE_BY_KEY["valis_uap"].blocker(env) is None

    captured: list[str] = []

    def _fake_write(_conn: Any, result: Any) -> str:
        captured.append(result.report.summary)
        return "obs-1"

    monkeypatch.setattr(aerospace_uap, "write_residual", _fake_write)
    runner = ENGINE_BY_KEY["valis_uap"].factory
    assert runner is not None
    outcome = runner(env)(object())  # type: ignore[arg-type]
    assert outcome.written == 1
    assert outcome.rejected == 0
    assert captured == ["Silent triangle moving steadily."]


def test_ct_mapper_runner_requires_manifest_and_domains(
    tmp_path: Path, monkeypatch: Any
) -> None:
    import httpx

    from spec1_bridge.adapters import ct_subdomain_mapper
    from spec1_bridge.sociology_telemetry import DOMAIN_FAKE_NEWS

    assert (
        ENGINE_BY_KEY["deckard_ct_mapper"].blocker({})
        == "Set MOBY_MANIFEST_PATH, CT_WATCHED_DOMAINS in the desk's environment."
    )

    manifest = tmp_path / "harvest_manifest.jsonl"
    manifest.write_text(
        json.dumps(
            {
                "domain": "valleyherald.wpengine.com",
                "retrieved_at_utc": "2026-11-26T10:00:00Z",
                "analysis_tier": "rule_based",
                "sha256": "a" * 64,
                "file": "blobs/valley.json",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    watched = tmp_path / "watched.txt"
    watched.write_text("# watched apexes\nwpengine.com\n", encoding="utf-8")

    env = {
        "MOBY_MANIFEST_PATH": str(manifest),
        "CT_WATCHED_DOMAINS": str(watched),
    }
    assert ENGINE_BY_KEY["deckard_ct_mapper"].blocker(env) is None

    logged: list[tuple[int, str]] = []

    def _fake_write(_conn: Any, **kwargs: Any) -> str:
        logged.append((kwargs["domain"], kwargs["narrative_label"]))
        return "obs-ct-1"

    monkeypatch.setattr(ct_subdomain_mapper, "write_observation", _fake_write)
    monkeypatch.setattr(
        ct_subdomain_mapper,
        "fingerprint_sites",
        lambda hosts, transport=None: [
            ct_subdomain_mapper.SiteFingerprint(h, frozenset(), None, ()) for h in hosts
        ],
    )
    assert isinstance(
        httpx.MockTransport(lambda _r: httpx.Response(404)), httpx.BaseTransport
    )

    runner = ENGINE_BY_KEY["deckard_ct_mapper"].factory
    assert runner is not None
    outcome = runner(env)(object())  # type: ignore[arg-type]
    assert outcome.written == 1
    assert outcome.rejected == 0
    assert logged == [(DOMAIN_FAKE_NEWS, "ct_subdomain:valleyherald.wpengine.com")]


def test_finance_markets_runner_and_domain_family() -> None:
    from newsroom.penfield_desk.fleet import DOMAIN_FAMILIES, _finance_markets

    engine = ENGINE_BY_KEY["finance_markets"]
    assert engine.number == 5
    assert engine.family == "Economy"
    assert engine.blocker({}) is None
    assert DOMAIN_FAMILIES["financial_markets"] == "Economy"
    assert _finance_markets({}).subject_domain == "financial_markets"


def test_ct_mapper_logs_a_shared_adsense_cluster(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """Two media-styled hosts sharing one AdSense ID log one cluster observation."""
    from spec1_bridge.adapters import ct_subdomain_mapper

    manifest = tmp_path / "harvest_manifest.jsonl"
    manifest.write_text(
        "".join(
            json.dumps(
                {
                    "domain": host,
                    "retrieved_at_utc": "2026-11-26T10:00:00Z",
                    "analysis_tier": "rule_based",
                    "sha256": "b" * 64,
                    "file": f"blobs/{host}.json",
                }
            )
            + "\n"
            for host in ("valleyherald.wpengine.com", "ridgegazette.wpengine.com")
        ),
        encoding="utf-8",
    )
    logged: list[str] = []

    def _fake_write(_conn: Any, **kwargs: Any) -> str:
        logged.append(kwargs["narrative_label"])
        return "obs-ct"

    monkeypatch.setattr(ct_subdomain_mapper, "write_observation", _fake_write)
    monkeypatch.setattr(
        ct_subdomain_mapper,
        "fingerprint_sites",
        lambda hosts, transport=None: [
            ct_subdomain_mapper.SiteFingerprint(h, frozenset({"pub-1"}), None, ())
            for h in hosts
        ],
    )
    written, rejected = ct_subdomain_mapper.run_ct_mapper(
        manifest,
        object(),
        watched_apexes=["wpengine.com"],  # type: ignore[arg-type]
    )
    assert (written, rejected) == (3, 0)  # two subdomains + one cluster
    assert "ct_cluster:adsense:pub-1" in logged
