"""Tests for spec1_bridge/proc_track_importer.py and its mycroft_triage wiring.

The proc_track checkout is a fixture. Each test writes a chamber_flow export
(exports/<session>.chamber_flow.jsonl) in the layout proc_track's
scripts/export_chamber_flow.py writes, built here from invented FIXTURE rows by
the small rule table in tests/fixtures/proc_track/replay_harness.py, a test
stand-in, not proc_track's code. Dates are relative to now so leads clear the
freshness gate.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import itertools
import json
import stat
from collections.abc import Callable
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from spec1_bridge import mycroft_triage
from spec1_bridge.adapters.base_adapter import excerpt_is_verbatim, read_artifact_text
from spec1_bridge.moby_runner import allocate_source_id
from spec1_bridge.mycroft_triage import Enrichment, OllamaEnricher, triage_packets
from spec1_bridge.proc_track_importer import (
    ADAPTER_NAME,
    ProcTrackError,
    export_path,
    history_url,
    import_proc_track,
    parse_action_date,
)

FIXTURE_HARNESS = (
    Path(__file__).parent / "fixtures" / "proc_track" / "replay_harness.py"
)
SESSION = "2026R1"


def _stamp(days_ago: float, hour: int = 10) -> str:
    moment = datetime.now(UTC) - timedelta(days=days_ago)
    return moment.replace(hour=hour, minute=0, second=0, microsecond=0).strftime(
        "%Y-%m-%dT%H:%M:%S"
    )


def _rows(
    prefix: str,
    number: int,
    actions: list[str],
    *,
    start_id: int,
    session: str = SESSION,
) -> list[dict[str, Any]]:
    return [
        {
            "MeasureHistoryId": start_id + index,
            "SessionKey": session,
            "MeasurePrefix": prefix,
            "MeasureNumber": number,
            "Chamber": "S",
            "ActionDate": _stamp(30 - index, hour=9 + index),
            "ActionText": text,
            "VoteText": None,
        }
        for index, text in enumerate(actions)
    ]


def _session_rows() -> list[dict[str, Any]]:
    intro, passed = "Introduction and first reading.", "Third reading. Passed."
    return [
        *_rows("SB", 1, [intro, passed, "Governor vetoed."], start_id=100),
        *_rows(
            "SB",
            2,
            [intro, passed, "Governor vetoed.", "Veto overridden by two-thirds vote."],
            start_id=200,
        ),
        *_rows(
            "HB",
            3,
            [intro, passed, "Governor signed with line-item veto."],
            start_id=300,
        ),
        *_rows(
            "HB",
            4,
            [intro, passed, "Filed without Governor's signature."],
            start_id=400,
        ),
        *_rows("HB", 5, [intro, passed, "Governor signed."], start_id=500),
        *_rows(
            "HB", 6, [intro, "Rule that proc_track has no mapping for."], start_id=600
        ),
        *_rows(
            "SB", 7, [intro, passed, "Governor vetoed."], start_id=700, session="2025R1"
        ),
    ]


def _fixture_harness() -> Any:
    spec = importlib.util.spec_from_file_location("_fixture_harness", FIXTURE_HARNESS)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _order(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        rows, key=lambda r: (r.get("ActionDate") or "", r.get("MeasureHistoryId") or 0)
    )


def chamber_flow_lines(rows: list[dict[str, Any]], session: str) -> list[str]:
    """FIXTURE export lines in the layout of proc_track's export script."""
    harness = _fixture_harness()
    by_measure: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("SessionKey") == session:
            key = f"{row['MeasurePrefix']}{row['MeasureNumber']}"
            by_measure.setdefault(key, []).append(row)
    lines = []
    for measure in sorted(by_measure):
        cached = by_measure[measure]
        ordered = _order(harness.apply_corrections(cached))
        item, halt, _gaps = harness.replay(measure, ordered)
        payload = {
            "session": session,
            "measure": measure,
            "measure_prefix": cached[0]["MeasurePrefix"],
            "measure_number": cached[0]["MeasureNumber"],
            "completed": halt is None,
            "halt": halt,
            "final_states": dict(item.states),
            "replay_payload": item.payload,
            "history": [
                {
                    "occurred_at": e[0],
                    "chamber": e[1],
                    "from_state": e[2],
                    "to_state": e[3],
                    "rule_id": e[4],
                }
                for e in item.history
            ],
            "rows": ordered,
            "row_rule_ids": [
                [e.rule_id for e in harness.parse_row(r.get("ActionText") or "")[0]]
                for r in ordered
            ],
            "cached_rows": cached,
            "proc_track_commit": "fixture",
            "harness_sha256": "0" * 64,
            "cache_sha256": "0" * 64,
        }
        lines.append(
            json.dumps(
                {
                    "schema_version": "1",
                    "producer": "proc_track",
                    "record_type": "chamber_flow",
                    "record_id": f"{session}/{measure}",
                    "created_at": "2026-11-25T12:00:00Z",
                    "payload": payload,
                }
            )
        )
    return lines


def write_export(root: Path, lines: list[str], session: str = SESSION) -> Path:
    path = export_path(root, session)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    return path


@pytest.fixture
def proc_track(tmp_path: Path) -> Path:
    root = tmp_path / "proc_track"
    write_export(root, chamber_flow_lines(_session_rows(), SESSION))
    return root


def _allocator() -> Callable[[], str]:
    counter = itertools.count(1)
    return lambda: f"S-{next(counter)}"


def _by_measure(packets: list[Any]) -> dict[str, Any]:
    return {p.source_artifacts[0].metadata["measure"]: p for p in packets}


def test_missing_export_raises_with_the_fix(tmp_path: Path) -> None:
    with pytest.raises(ProcTrackError, match="export_chamber_flow.py 2026R1"):
        import_proc_track(tmp_path, SESSION, _allocator(), archive_dir=tmp_path / "a")


def test_importer_never_loads_proc_track_code(tmp_path: Path) -> None:
    root = tmp_path / "proc_track"
    write_export(root, chamber_flow_lines(_session_rows(), SESSION))
    (root / "replay_harness.py").write_text("raise SystemExit('must not run')\n")
    result = import_proc_track(root, SESSION, _allocator(), archive_dir=tmp_path / "a")
    assert len(result.packets) == 4


def test_bad_and_other_session_records_are_refused_and_counted(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "proc_track"
    good = chamber_flow_lines(_session_rows(), SESSION)
    other = chamber_flow_lines(_session_rows(), "2025R1")[0]
    other = other.replace('"record_id": "2025R1/', '"record_id": "mixed/')
    broken = json.loads(good[0])
    broken["record_id"] = "broken"
    del broken["payload"]["row_rule_ids"]
    write_export(root, [*good, other, json.dumps(broken), "{not json"])
    with caplog.at_level("WARNING"):
        result = import_proc_track(
            root, SESSION, _allocator(), archive_dir=tmp_path / "a"
        )
    assert len(result.packets) == 4
    assert result.refused == 3
    assert "session '2025R1', expected '2026R1'" in caplog.text
    assert "row_rule_ids missing" in caplog.text


def test_notable_outcomes_become_leads(proc_track: Path, tmp_path: Path) -> None:
    result = import_proc_track(
        proc_track, SESSION, _allocator(), archive_dir=tmp_path / "a"
    )
    leads = _by_measure(result.packets)

    assert set(leads) == {"SB1", "SB2", "HB3", "HB4"}
    assert {m: p.source_artifacts[0].metadata["outcome"] for m, p in leads.items()} == {
        "SB1": "veto",
        "SB2": "veto_override",
        "HB3": "line_item_veto",
        "HB4": "enacted_without_signature",
    }
    assert leads["SB2"].anomaly_score == 85.0
    assert leads["SB2"].verbatim_excerpts == {
        leads["SB2"]
        .source_artifacts[0]
        .source_id: "Veto overridden by two-thirds vote."
    }
    assert result.measures_replayed == 6
    assert set(result.halts) == {"HB6"}
    for packet in result.packets:
        assert packet.adapter_name == ADAPTER_NAME
        assert packet.analysis_tier == "rule_based"
        assert packet.evidence_bar_passed is True
        assert packet.source_artifacts[0].tier == "tier_1_primary"


def test_halted_and_other_session_measures_are_not_leads(
    proc_track: Path, tmp_path: Path
) -> None:
    result = import_proc_track(
        proc_track, SESSION, _allocator(), archive_dir=tmp_path / "a"
    )
    measures = _by_measure(result.packets)
    assert "HB5" not in measures
    assert "HB6" not in measures
    assert "SB7" not in measures
    assert "NO RULE MATCHED" in result.halts["HB6"]


def test_sealed_blob_matches_hash_and_holds_the_excerpt(
    proc_track: Path, tmp_path: Path
) -> None:
    result = import_proc_track(
        proc_track, SESSION, _allocator(), archive_dir=tmp_path / "a"
    )
    for packet in result.packets:
        artifact = packet.source_artifacts[0]
        blob = Path(artifact.raw_payload_path)
        raw = blob.read_bytes()
        assert hashlib.sha256(raw).hexdigest() == artifact.sha256_hash
        assert not blob.stat().st_mode & stat.S_IWUSR
        text = read_artifact_text(raw, artifact.metadata["content_type"])
        assert text is not None
        for excerpt in packet.verbatim_excerpts.values():
            assert excerpt_is_verbatim(excerpt, text)
        rows = json.loads(raw)
        assert {row["MeasureHistoryId"] for row in rows} <= set(range(100, 500))


def test_reimport_is_deterministic_and_skips_known_leads(
    proc_track: Path, tmp_path: Path
) -> None:
    first = import_proc_track(
        proc_track, SESSION, _allocator(), archive_dir=tmp_path / "a"
    )
    second = import_proc_track(
        proc_track, SESSION, _allocator(), archive_dir=tmp_path / "b"
    )
    assert [p.lead_id for p in first.packets] == [p.lead_id for p in second.packets]
    assert [p.source_artifacts[0].sha256_hash for p in first.packets] == [
        p.source_artifacts[0].sha256_hash for p in second.packets
    ]

    known = {p.lead_id for p in first.packets}
    calls: list[str] = []

    def allocate() -> str:
        calls.append("x")
        return "S-1"

    third = import_proc_track(
        proc_track,
        SESSION,
        allocate,
        is_known=known.__contains__,
        archive_dir=tmp_path / "c",
    )
    assert third.packets == []
    assert third.skipped_known == 4
    assert calls == []
    assert not (tmp_path / "c").exists()


def test_measure_filter(proc_track: Path, tmp_path: Path) -> None:
    result = import_proc_track(
        proc_track, SESSION, _allocator(), archive_dir=tmp_path / "a", measures={"SB1"}
    )
    assert list(_by_measure(result.packets)) == ["SB1"]
    assert result.measures_replayed == 1


def test_action_date_is_salem_local_time() -> None:
    assert parse_action_date("2025-06-20T16:11:22") == datetime(
        2025, 6, 20, 23, 11, 22, tzinfo=UTC
    )
    assert parse_action_date("2025-01-13T08:01:32") == datetime(
        2025, 1, 13, 16, 1, 32, tzinfo=UTC
    )


def test_history_url_targets_one_measure() -> None:
    url = history_url("2025R1", "SB", 976)
    assert url.startswith(
        "https://api.oregonlegislature.gov/odata/ODataService.svc/MeasureHistoryActions?"
    )
    assert "SessionKey%20eq%20%272025R1%27" in url
    assert "MeasureNumber%20eq%20976" in url


class _OfflineEnricher(OllamaEnricher):
    def enrich(self, packet: Any) -> Enrichment:
        return Enrichment("unavailable", "test", error="offline")


def test_leads_clear_triage_and_land_in_the_ledger(
    proc_track: Path, tmp_path: Path, db: psycopg.Connection[tuple[Any, ...]]
) -> None:
    result = import_proc_track(
        proc_track,
        SESSION,
        lambda: allocate_source_id(db),
        archive_dir=tmp_path / "a",
    )
    report = triage_packets(result.packets, "oregon_civic", db, _OfflineEnricher())
    assert len(report.written) == 4
    assert report.rejected == []

    rows = db.execute(
        "SELECT adapter_name, analysis_tier::text, source_ids FROM triage_records"
    ).fetchall()
    assert {row[0] for row in rows} == {ADAPTER_NAME}
    assert {row[1] for row in rows} == {"rule_based"}
    registered = db.execute(
        "SELECT count(*) FROM source_registry WHERE domain = 'api.oregonlegislature.gov'"
    ).fetchone()
    assert registered is not None and registered[0] == 4


def _run_cli(argv: list[str]) -> tuple[int, dict[str, Any]]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        code = mycroft_triage.main(argv)
    out = buffer.getvalue().strip()
    return code, json.loads(out) if out else {}


def test_cli_proc_track_only_writes_then_dedupes(
    proc_track: Path,
    tmp_path: Path,
    ledger_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mycroft_triage, "OllamaEnricher", _OfflineEnricher)
    argv = [
        "--dsn",
        ledger_dsn,
        "--proc-track-path",
        str(proc_track),
        "--proc-track-session",
        SESSION,
        "--proc-track-only",
    ]

    code, summary = _run_cli(argv)
    assert code == 0
    assert summary == {"proc_track_importer": {"written": 4, "rejected": 0}}
    assert len(list((tmp_path / "archive" / "warc").glob("*.blob"))) == 4

    code, summary = _run_cli(argv)
    assert code == 0
    assert summary == {"proc_track_importer": {"written": 0, "rejected": 0}}
    assert len(list((tmp_path / "archive" / "warc").glob("*.blob"))) == 4


def test_cli_session_falls_back_to_session_key(
    proc_track: Path, tmp_path: Path, ledger_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(mycroft_triage, "OllamaEnricher", _OfflineEnricher)
    code, summary = _run_cli(
        [
            "--dsn",
            ledger_dsn,
            "--session-key",
            SESSION,
            "--proc-track-path",
            str(proc_track),
            "--proc-track-only",
        ]
    )
    assert code == 0
    assert summary["proc_track_importer"]["written"] == 4


def test_cli_rejects_bad_proc_track_arguments(
    tmp_path: Path, ledger_dsn: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OLIS_SESSION_KEY", raising=False)
    monkeypatch.delenv("PROC_TRACK_SESSION", raising=False)
    with pytest.raises(SystemExit) as no_session:
        mycroft_triage.main(["--dsn", ledger_dsn, "--proc-track-path", str(tmp_path)])
    assert no_session.value.code == 2
    with pytest.raises(SystemExit) as no_path:
        mycroft_triage.main(["--dsn", ledger_dsn, "--proc-track-only"])
    assert no_path.value.code == 2

    code, _summary = _run_cli(
        [
            "--dsn",
            ledger_dsn,
            "--proc-track-path",
            str(tmp_path / "missing"),
            "--proc-track-session",
            SESSION,
            "--proc-track-only",
        ]
    )
    assert code == 1
