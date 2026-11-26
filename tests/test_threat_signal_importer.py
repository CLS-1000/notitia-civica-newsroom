"""Tests for spec1_bridge/threat_signal_importer.py.

The audit log here is a FIXTURE: invented events written in the layout of
threat-signal-console's store.py (hash-chained JSON lines), and invented pages
served by a mock transport. No CVE here is real, and nothing is fetched.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from spec1_bridge import mycroft_triage
from spec1_bridge.adapters.base_adapter import excerpt_is_verbatim, read_artifact_text
from spec1_bridge.threat_signal_importer import (
    ADAPTER_NAME,
    GENESIS_HASH,
    UNVERIFIED,
    VERIFIED,
    ThreatSignalError,
    import_threat_signals,
    lead_id_for,
)

KEV = "https://www.cisa.gov/fixture/known_exploited.json"
BLOG = "https://blog.example.com/fixture-post"
MISS = "https://other.example.org/nothing"
PAGES = {
    KEV: json.dumps({"vulnerabilities": [{"cveID": "CVE-2099-0001"}]}),
    BLOG: "<html><body><p>Researchers saw CVE-2099-0002 used in attacks.</p></body></html>",
    MISS: "<html><body><p>Unrelated page.</p></body></html>",
}


def _stamp(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _obs(signal: str, n: int, uri: str, cve: str, tier: int = 1) -> dict[str, Any]:
    return {
        "observation_id": f"obs-{signal}-{n}",
        "signal_id": signal,
        "source_id": "fixture",
        "source_name": "FIXTURE feed",
        "source_uri": uri,
        "source_tier": tier,
        "object_key": f"obj-{n}",
        "subject_key": f"cve:{cve}",
        "title": cve,
        "description": "FIXTURE description that no page states.",
        "observed_at": _stamp(3),
        "raw": {"fixture": True},
        "cve_ids": [cve],
        "indicators": [],
        "techniques": [],
        "tactics": [],
        "reference_url": None,
        "attributes": {},
        "content_hash": "0" * 64,
    }


def _eval(signal: str, state: str) -> dict[str, Any]:
    return {
        "signal_id": signal,
        "as_of": _stamp(3),
        "scores": {"volume": 0.5, "velocity": 0.7, "credibility": 1.0, "novelty": 1.0},
        "state": state,
        "reason": f"FIXTURE_{state}",
        "summary": f"Fixture {state.lower()}.",
        "trigger": "observation",
        "subject_key": signal,
    }


def _events() -> list[tuple[str, dict[str, Any]]]:
    return [
        ("OBSERVATION", _obs("sig-kev", 1, KEV, "CVE-2099-0001")),
        ("EVALUATION", _eval("sig-kev", "ESCALATED")),
        ("OBSERVATION", _obs("sig-blog", 1, BLOG, "CVE-2099-0002", tier=3)),
        ("EVALUATION", _eval("sig-blog", "WATCHED")),
        ("OBSERVATION", _obs("sig-drop", 1, KEV, "CVE-2099-0003")),
        ("EVALUATION", _eval("sig-drop", "DROPPED")),
        ("OBSERVATION", _obs("sig-noise", 1, KEV, "CVE-2099-0001")),
        ("EVALUATION", _eval("sig-noise", "ESCALATED")),
        ("VERDICT", {"signal_id": "sig-noise", "call": "NOISE", "verdict_id": "v1"}),
        (
            "OBSERVATION",
            _obs("sig-local", 1, "/data/feeds/local.json", "CVE-2099-0004"),
        ),
        ("EVALUATION", _eval("sig-local", "WATCHED")),
        ("OBSERVATION", _obs("sig-miss", 1, MISS, "CVE-2099-0005")),
        ("EVALUATION", _eval("sig-miss", "WATCHED")),
        ("OBSERVATION", _obs("sig-unevaluated", 1, KEV, "CVE-2099-0006")),
        ("THRESHOLDS", {"settings": {}, "set_by": "fixture"}),
    ]


def write_log(data_dir: Path, events: list[tuple[str, dict[str, Any]]]) -> Path:
    """Hash-chain events exactly as threat-signal-console's store writes them."""
    data_dir.mkdir(parents=True, exist_ok=True)
    previous, lines = GENESIS_HASH, []
    for seq, (kind, payload) in enumerate(events, start=1):
        envelope = {
            "seq": seq,
            "event_type": kind,
            "created_at": _stamp(3),
            "prev_hash": previous,
            "payload": payload,
        }
        line = (
            json.dumps(envelope, separators=(",", ":"), ensure_ascii=False) + "\n"
        ).encode()
        previous = hashlib.sha256(line).hexdigest()
        lines.append(line)
    path = data_dir / "audit_log.jsonl"
    path.write_bytes(b"".join(lines))
    return path


def _transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = PAGES.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        kind = "application/json" if body.startswith("{") else "text/html"
        return httpx.Response(200, text=body, headers={"content-type": kind})

    return httpx.MockTransport(handler)


def _allocator() -> Callable[[], str]:
    counter = itertools.count(1)
    return lambda: f"S-{next(counter)}"


def _run(data_dir: Path, tmp_path: Path, **kwargs: Any) -> Any:
    return import_threat_signals(
        data_dir,
        _allocator(),
        archive_dir=tmp_path / "archive",
        transport=_transport(),
        **kwargs,
    )


def test_leads_records_and_skips(tmp_path: Path) -> None:
    data = tmp_path / "tsc"
    write_log(data, _events())
    result = _run(data, tmp_path)
    assert result.chain_problems == []
    by_signal = {
        p.source_artifacts[0].metadata["tsc_signal_id"]: p for p in result.packets
    }
    assert set(by_signal) == {"sig-kev", "sig-blog"}
    assert dict(result.skipped) == {
        "not_evaluated": 1,
        "dropped_by_tsc": 1,
        "analyst_called_noise": 1,
        "no_http_source": 1,
        "no_verbatim_source": 1,
    }
    kev = by_signal["sig-kev"]
    assert kev.adapter_name == ADAPTER_NAME
    assert kev.analysis_tier == "rule_based"
    assert kev.anomaly_score == 70.0
    assert kev.source_artifacts[0].tier == "tier_1_primary"
    assert list(kev.verbatim_excerpts.values()) == ["CVE-2099-0001"]
    assert by_signal["sig-blog"].source_artifacts[0].tier == "tier_3_secondary"
    assert kev.lead_id == lead_id_for("sig-kev")


def test_every_evaluated_signal_is_an_envelope(tmp_path: Path) -> None:
    data = tmp_path / "tsc"
    write_log(data, _events())
    result = _run(data, tmp_path)
    ids = sorted(item.record_id for item in result.records)
    assert ids == [
        "sig-blog",
        "sig-drop",
        "sig-kev",
        "sig-local",
        "sig-miss",
        "sig-noise",
    ]
    assert {item.producer for item in result.records} == {"threat-signal-console"}
    statuses = {item.payload["verification"]["status"] for item in result.records}
    assert statuses == {VERIFIED}
    for item in result.records:
        for obs in item.payload["observations"]:
            assert "raw" not in obs


def test_excerpts_are_verbatim_in_the_sealed_source(tmp_path: Path) -> None:
    data = tmp_path / "tsc"
    write_log(data, _events())
    for packet in _run(data, tmp_path).packets:
        artifact = packet.source_artifacts[0]
        raw = Path(artifact.raw_payload_path).read_bytes()
        text = read_artifact_text(raw, artifact.metadata["content_type"])
        assert text is not None
        for excerpt in packet.verbatim_excerpts.values():
            assert excerpt_is_verbatim(excerpt, text)


@pytest.mark.parametrize("damage", ["edit", "delete", "reorder"])
def test_a_broken_chain_makes_everything_unverified(
    tmp_path: Path, damage: str
) -> None:
    data = tmp_path / "tsc"
    path = write_log(data, _events())
    lines = path.read_bytes().split(b"\n")[:-1]
    if damage == "edit":
        lines[1] = lines[1].replace(b"ESCALATED", b"DROPPED")
    elif damage == "delete":
        del lines[2]
    else:
        lines[1], lines[2] = lines[2], lines[1]
    path.write_bytes(b"\n".join(lines) + b"\n")
    result = _run(data, tmp_path)
    assert result.chain_problems
    assert result.packets == []
    assert result.records
    assert {i.payload["verification"]["status"] for i in result.records} == {UNVERIFIED}


def test_known_signals_are_not_fetched(tmp_path: Path) -> None:
    data = tmp_path / "tsc"
    write_log(data, _events())
    known = {lead_id_for("sig-kev"), lead_id_for("sig-blog")}
    result = _run(data, tmp_path, is_known=known.__contains__)
    assert result.packets == [] and result.skipped["known"] == 2


def test_missing_log_raises(tmp_path: Path) -> None:
    with pytest.raises(ThreatSignalError, match="cannot read"):
        import_threat_signals(tmp_path, _allocator())


def test_run_threat_signals_writes_records_and_uses_the_research_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, Any] = {}

    def fake_triage(
        packets: Any, domain: str, conn: Any, enricher: Any, **kw: Any
    ) -> Any:
        calls.update(domain=domain, **kw)
        return mycroft_triage.TriageReport()

    data = tmp_path / "tsc"
    write_log(data, _events())
    monkeypatch.setattr(mycroft_triage, "allocate_source_id", lambda _c: "S-1")
    monkeypatch.setattr(mycroft_triage, "_known_lead", lambda _c: lambda _i: True)
    monkeypatch.setattr(mycroft_triage, "triage_packets", fake_triage)
    out = tmp_path / "records" / "threat_signals.jsonl"
    mycroft_triage.run_threat_signals(str(data), None, None, records_out=out)  # type: ignore[arg-type]
    assert calls == {"domain": "cyber_threat", "research_lane": True}
    assert len(out.read_text().splitlines()) == 6
