"""Tests for spec1_bridge/lead_hunter_importer.py.

The ledger here is a FIXTURE: invented lead_hunter events in the layout of
lead_hunter's pipeline/store.py, and invented pages served by a mock transport.
Nothing is fetched from the network.
"""

from __future__ import annotations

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
from spec1_bridge.exchange import ExchangeEnvelope
from spec1_bridge.lead_hunter_importer import (
    ADAPTER_NAME,
    LeadHunterError,
    import_lead_hunter,
    lead_id_for,
    pick_excerpt,
    source_tier_for,
)

GOV = "https://www.fixture-agency.gov/report/1"
NEWS = "https://news.example.com/story/2"
EMPTY = "https://blank.example.org/3"
MISS = "https://other.example.net/4"
SNIPPET = "The agency reported 42 fixture contracts in the third quarter"
PAGES = {
    GOV: f"<html><body><main><p>{SNIPPET}, the fixture report said.</p></main></body></html>",
    NEWS: "<html><body><p>Fixture outlet: Contracts rose, reporters found.</p></body></html>",
    EMPTY: "",
    MISS: "<html><body><p>Nothing about the lead at all here.</p></body></html>",
}


def _stamp(days_ago: float) -> str:
    return (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()


def _lead(lead_id: str, url: str, **extra: Any) -> dict[str, Any]:
    return {
        "lead_id": lead_id,
        "normalized_url": url,
        "domain": httpx.URL(url).host if url.startswith("http") else "",
        "title": extra.pop("title", "FIXTURE title that the page never states"),
        "snippet": extra.pop("snippet", SNIPPET),
        "published_at": _stamp(5),
        "fetched_at": _stamp(4),
        "topic_id": "fixture_topic",
        "source_meta": extra.pop("source_meta", {}),
        **extra,
    }


def _event(kind: str, payload: dict[str, Any], n: int) -> str:
    return json.dumps(
        {
            "event_id": f"run_fixture:{n:06d}",
            "event_type": kind,
            "run_id": "run_fixture",
            "ts": _stamp(4),
            "payload": payload,
        }
    )


def _score(lead_id: str, tier: str = "tier_2_unverified", score: float = 62.0) -> dict:
    return {
        "lead_id": lead_id,
        "score": score,
        "tier": tier,
        "reasons": ["fixture"],
        "breakdown": {},
        "verified_by": None,
        "scored_at": _stamp(4),
    }


def _ledger(tmp_path: Path) -> Path:
    events: list[tuple[str, dict[str, Any]]] = [
        ("run_started", {"mode": "investigate"}),
        ("lead_observed", {"lead": _lead("lh_gov", GOV)}),
        ("lead_scored", _score("lh_gov", "tier_1_verified", 81.0)),
        (
            "lead_observed",
            {
                "lead": _lead(
                    "lh_news", NEWS, snippet="Contracts rose, reporters found."
                )
            },
        ),
        ("lead_scored", _score("lh_news")),
        ("lead_observed", {"lead": _lead("lh_discarded", NEWS)}),
        ("lead_scored", _score("lh_discarded", "tier_3_discarded", 12.0)),
        (
            "lead_observed",
            {"lead": _lead("lh_tsc", GOV, source_meta={"origin": "threat_signal"})},
        ),
        ("lead_scored", _score("lh_tsc")),
        ("lead_observed", {"lead": _lead("lh_unscored", GOV)}),
        ("lead_observed", {"lead": _lead("lh_empty", EMPTY)}),
        ("lead_scored", _score("lh_empty")),
        ("lead_observed", {"lead": _lead("lh_miss", MISS)}),
        ("lead_scored", _score("lh_miss")),
    ]
    path = tmp_path / "ledger.jsonl"
    lines = [_event(kind, payload, n) for n, (kind, payload) in enumerate(events)]
    path.write_text("\n".join([*lines, "{not json"]) + "\n", encoding="utf-8")
    return path


def _transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        body = PAGES.get(str(request.url))
        if body is None:
            return httpx.Response(404)
        return httpx.Response(200, text=body, headers={"content-type": "text/html"})

    return httpx.MockTransport(handler)


def _allocator() -> Callable[[], str]:
    counter = itertools.count(1)
    return lambda: f"S-{next(counter)}"


def _run(tmp_path: Path, **kwargs: Any) -> Any:
    return import_lead_hunter(
        _ledger(tmp_path),
        _allocator(),
        archive_dir=tmp_path / "archive",
        transport=_transport(),
        **kwargs,
    )


def test_leads_records_and_skips(tmp_path: Path) -> None:
    result = _run(tmp_path)
    by_lh = {
        p.source_artifacts[0].metadata["lead_hunter_lead_id"]: p for p in result.packets
    }
    assert set(by_lh) == {"lh_gov", "lh_news"}
    assert dict(result.skipped) == {
        "bad_ledger_line": 1,
        "from_threat_signal_console": 1,
        "not_scored": 1,
        "discarded_by_lead_hunter": 1,
        "no_source_text": 1,
        "no_verbatim_excerpt": 1,
    }
    for packet in result.packets:
        assert packet.adapter_name == ADAPTER_NAME
        assert packet.analysis_tier == "rule_based"
    assert by_lh["lh_gov"].source_artifacts[0].tier == "tier_1_primary"
    assert by_lh["lh_news"].source_artifacts[0].tier == "tier_3_secondary"
    assert by_lh["lh_gov"].anomaly_score == 81.0
    assert by_lh["lh_gov"].lead_id == lead_id_for("lh_gov")


def test_every_scored_lead_is_kept_as_an_envelope_except_tsc_copies(
    tmp_path: Path,
) -> None:
    result = _run(tmp_path)
    ids = sorted(item.record_id for item in result.records)
    assert ids == ["lh_discarded", "lh_empty", "lh_gov", "lh_miss", "lh_news"]
    assert all(isinstance(item, ExchangeEnvelope) for item in result.records)
    assert {item.producer for item in result.records} == {"lead_hunter"}


def test_excerpt_is_verbatim_in_the_sealed_source(tmp_path: Path) -> None:
    for packet in _run(tmp_path).packets:
        artifact = packet.source_artifacts[0]
        raw = Path(artifact.raw_payload_path).read_bytes()
        text = read_artifact_text(raw, artifact.metadata["content_type"])
        assert text is not None
        for excerpt in packet.verbatim_excerpts.values():
            assert excerpt_is_verbatim(excerpt, text)


def test_pick_excerpt_uses_the_longest_piece_between_ellipses() -> None:
    lead = {"snippet": f"Older text … {SNIPPET} ... trailing", "title": "x"}
    assert pick_excerpt(lead, f"<p>{SNIPPET}</p>") == SNIPPET
    assert (
        pick_excerpt(
            {"snippet": "", "title": "A title of enough length"},
            "A title of enough length",
        )
        == "A title of enough length"
    )
    assert (
        pick_excerpt({"snippet": "absent text here, quite long", "title": ""}, "none")
        is None
    )


def test_source_tier_is_the_newsrooms_own_call() -> None:
    assert source_tier_for("https://data.cdc.gov/x") == "tier_1_primary"
    assert source_tier_for("https://www.army.mil/x") == "tier_1_primary"
    assert source_tier_for("https://olis.oregonlegislature.gov/x") == "tier_1_primary"
    assert source_tier_for("https://govtech.example.com/x") == "tier_3_secondary"


def test_known_leads_are_not_fetched_again(tmp_path: Path) -> None:
    known = {lead_id_for("lh_gov"), lead_id_for("lh_news")}
    result = _run(tmp_path, is_known=known.__contains__)
    assert result.packets == []
    assert result.skipped["known"] == 2


def test_failed_fetch_is_counted(tmp_path: Path) -> None:
    def down(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("fixture network down")

    result = import_lead_hunter(
        _ledger(tmp_path),
        _allocator(),
        archive_dir=tmp_path / "archive",
        transport=httpx.MockTransport(down),
    )
    assert result.packets == []
    assert result.skipped["seal_failed"] == 4


def test_missing_ledger_raises(tmp_path: Path) -> None:
    with pytest.raises(LeadHunterError, match="cannot read"):
        import_lead_hunter(tmp_path / "missing.jsonl", _allocator())


def test_run_lead_hunter_writes_records_and_uses_the_research_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: dict[str, Any] = {}

    def fake_triage(
        packets: Any, domain: str, conn: Any, enricher: Any, **kw: Any
    ) -> Any:
        calls.update(domain=domain, n=len(packets), **kw)
        return mycroft_triage.TriageReport()

    ledger = _ledger(tmp_path)
    monkeypatch.setattr(mycroft_triage, "allocate_source_id", lambda _c: "S-1")
    monkeypatch.setattr(mycroft_triage, "_known_lead", lambda _c: lambda _i: True)
    monkeypatch.setattr(mycroft_triage, "triage_packets", fake_triage)
    out = tmp_path / "records" / "leads.jsonl"
    mycroft_triage.run_lead_hunter(str(ledger), None, None, records_out=out)  # type: ignore[arg-type]
    assert calls["research_lane"] is True
    assert calls["domain"] == "investigations"
    assert len(out.read_text().splitlines()) == 5
