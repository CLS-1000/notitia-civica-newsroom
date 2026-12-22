"""Story builder: triggers, candidate rules, builders, the ledger table and the desk.

Session caches and PDC responses are small synthetic fixtures with the real
shapes (OLIS MeasureHistoryActions rows; a data.wa.gov Socrata JSON array).
Datasets are sealed for real into a temporary archive. The drafter is the
desk's own ClaudeDrafter on a fake client, so nothing reaches the network.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_phase2_workstation import BASE_URL, FakeAnthropic, drafter

from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.claude_drafter import ClaudeDrafter
from newsroom.penfield_desk.cockpit import load_presentation
from newsroom.penfield_desk.deploy import DeployConfig, Deployer
from newsroom.story_builder import (
    drafting,
    oregon_session,
    store,
    wa_pdc,
    world_state_brief,
)
from newsroom.story_builder.__main__ import main as builder_main
from newsroom.story_builder.models import Candidate, CandidateError, Number, RecordRef
from newsroom.story_builder.triggers import change, comparison, pattern

# --- Fixtures -------------------------------------------------------------------

_ID = iter(range(700_000, 800_000))


def _row(
    session: str, prefix: str, number: int, chamber: str, day: str, text: str
) -> dict[str, Any]:
    return {
        "MeasureHistoryId": next(_ID),
        "SessionKey": session,
        "MeasurePrefix": prefix,
        "MeasureNumber": number,
        "Chamber": chamber,
        "ActionDate": f"{day}T08:00:00",
        "ActionText": text,
        "VoteText": None,
        "CreatedDate": f"{day}T08:00:05",
        "ModifiedDate": None,
        "PublicNotification": False,
    }


def _died(
    session: str, prefix: str, number: int, chamber: str, referral: str
) -> list[dict[str, Any]]:
    return [
        _row(
            session,
            prefix,
            number,
            chamber,
            "2025-01-13",
            f"First reading. Referred to {referral}.",
        ),
        _row(
            session,
            prefix,
            number,
            chamber,
            "2025-06-27",
            "In committee upon adjournment.",
        ),
    ]


def _law(session: str, number: int, first: str, signed: str) -> list[dict[str, Any]]:
    return [
        _row(
            session,
            "HB",
            number,
            "H",
            first,
            "First reading. Referred to Speaker's desk.",
        ),
        _row(session, "HB", number, "H", signed, "Governor signed."),
        _row(
            session,
            "HB",
            number,
            "H",
            signed,
            f"Chapter {number}, (2025 Laws): Effective date January 1, 2026.",
        ),
    ]


def session_rows(session: str = "2025R1") -> list[dict[str, Any]]:
    return [
        *_died(session, "HB", 1, "H", "Judiciary"),
        *_died(session, "HB", 2, "H", "Judiciary"),
        *_died(session, "SB", 1, "S", "Judiciary"),
        *_died(session, "SB", 2, "S", "Rules"),
        *_died(session, "HB", 3, "H", "Ways and Means by prior reference"),
        *_died(session, "SB", 3, "S", "Ways and Means by order of the President"),
        *_law(session, 10, "2025-01-13", "2025-03-03"),
        *_law(session, 11, "2025-01-13", "2025-04-23"),
    ]


def baseline_rows() -> list[dict[str, Any]]:
    return [
        *_law("2023R1", 20, "2023-01-09", "2023-07-28"),
        *_law("2023R1", 21, "2023-01-09", "2023-08-17"),
        *_died("2023R1", "HB", 22, "H", "Rules"),
    ]


def write_cache(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps(rows), encoding="utf-8")
    return path


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    return tmp_path / "archive"


def sealed_session(
    conn: Conn,
    tmp_path: Path,
    archive: Path,
    key: str = "2025R1",
    rows: list[dict[str, Any]] | None = None,
) -> oregon_session.Session:
    cache = write_cache(
        tmp_path / f"{key}.json", rows if rows is not None else session_rows(key)
    )
    source, _ = store.seal_dataset_file(
        conn, cache, oregon_session.ORIGIN_URL.format(session=key), archive_dir=archive
    )
    return oregon_session.load_session(
        key, source, store.read_sealed_bytes(source, tmp_path)
    )


def numbers_of(candidate: Candidate) -> dict[str, Any]:
    return {number.key: number.value for number in candidate.numbers}


# --- Triggers -------------------------------------------------------------------


def test_change_fires_on_either_threshold() -> None:
    assert change(141, 166, min_relative=0.10).fired
    assert not change(79.3, 77.4, min_absolute=5).fired
    assert change(79.3, 70, min_absolute=5).fired
    assert change(5, 0, min_relative=0.1).relative is None
    with pytest.raises(ValueError):
        change(1, 2)


def test_pattern_needs_n_records_and_orders_largest_first() -> None:
    groups = {"a": [1, 2], "b": [1], "c": [1, 2, 3]}
    assert list(pattern(groups, 2)) == ["c", "a"]
    with pytest.raises(ValueError):
        pattern(groups, 1)


def test_comparison_ranks_the_full_dataset_with_shares() -> None:
    ranked, total = comparison({"x": 2, "y": 6, "z": 2}, top=2)
    assert total == 10
    assert [(r.rank, r.key, r.share) for r in ranked] == [(1, "y", 0.6), (2, "x", 0.2)]


# --- Candidate rules ----------------------------------------------------------------


def _candidate(**overrides: Any) -> Candidate:
    records = [
        RecordRef(f"r{i}", "S-1", "tier_1_primary", f"r{i}", "{}") for i in range(2)
    ]
    values: dict[str, Any] = {
        "key": "k", "builder": "b", "trigger_kind": "pattern", "series": "cib",
        "stage": "synthesis", "title": "T", "why_news": "Because.",
        "numbers": [Number("n", "N", 2, "records", ("r0", "r1"))],
        "records": records, "source_ids": ["S-1"],
    }  # fmt: skip
    values.update(overrides)
    return Candidate(**values)


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"records": [RecordRef("r0", "S-1", "t", "l", "{}")],
          "numbers": [Number("n", "N", 1, "x", ("r0",))]}, "single record"),
        ({"numbers": [Number("n", "N", 2, "x", ())]}, "cites no record"),
        ({"numbers": [Number("n", "N", 2, "x", ("r0", "r9"))]}, "not attached"),
        ({"series": "gossip"}, "unknown series"),
        ({"trigger_kind": "hunch"}, "unknown trigger"),
        ({"source_ids": ["S-2"]}, "sources not listed"),
    ],
)  # fmt: skip
def test_candidate_rules_are_enforced(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(CandidateError, match=message):
        _candidate(**overrides).validate()


def test_ledger_refuses_single_record_and_uncited_numbers(db: Conn) -> None:
    insert = """
        INSERT INTO story_candidates
            (candidate_key, builder, trigger_kind, series, stage, title, why_news,
             source_ids, record_ids, numbers, records)
        VALUES (%s, 'b', 'pattern', 'cib', 'synthesis', 't', 'w', '{S-1}', %s, %s, '[]')
    """
    with pytest.raises(psycopg.errors.CheckViolation, match="candidate_groups_records"):
        db.execute(insert, ("one", ["r0"], json.dumps([{"record_ids": ["r0"]}])))
    with pytest.raises(
        psycopg.errors.CheckViolation, match="candidate_numbers_cite_records"
    ):
        db.execute(insert, ("bare", ["r0", "r1"], json.dumps([{"record_ids": []}])))


# --- Oregon session -------------------------------------------------------------------


def test_where_bills_died_counts_from_sealed_rows(
    db: Conn, tmp_path: Path, archive: Path
) -> None:
    session = sealed_session(db, tmp_path, archive)
    candidate = oregon_session.where_bills_died(session)
    candidate.validate()
    values = numbers_of(candidate)
    assert values["measures_total"] == 8
    assert values["left_in_committee"] == 6
    assert values["left_in_committee_share"] == "75.0%"
    assert values["committee:Joint Ways and Means"] == 2
    assert values["committee:House Judiciary"] == 2
    assert values["committee:Senate Judiciary"] == 1
    assert values["chamber:joint"] == 2
    assert candidate.trigger_kind == "comparison"
    assert (candidate.series, candidate.stage) == ("cib", "synthesis")
    assert "6 of 8 measures (75.0%)" in candidate.why_news
    blob = store.read_sealed_bytes(session.source, tmp_path).decode()
    for record in candidate.records:
        assert record.excerpt in blob
        assert record.tier == "tier_1_primary"
        assert record.provenance["sealed_sha256"] == session.source["raw_sha256"]


@pytest.mark.parametrize(
    ("chamber", "text", "committee"),
    [
        ("S", "Referred to Natural Resources and Wildfire, then Ways and Means.",
         "Senate Natural Resources and Wildfire"),
        ("S", "Referred to Natural Resources and Wildfire, then Judiciary, then Ways and Means.",
         "Senate Natural Resources and Wildfire"),
        ("S", "Referred to Veterans, Emergency Management, Federal and World Affairs, then Ways and Means.",
         "Senate Veterans, Emergency Management, Federal and World Affairs"),
        ("H", "Referred to Revenue by order of Speaker and then Ways and Means by prior reference.",
         "House Revenue"),
        ("H", "Referred to Revenue by prior reference and then Ways and Means .",
         "House Revenue"),
        ("H", "Referred to Transportation then to Ways and Means by order of the Speaker.",
         "House Transportation"),
        ("S", ("Referral to Revenue rescinded by order of President. Referred to Tax "
              "Expenditures by prior then to Ways and Means by order of the President."),
         "Senate Tax Expenditures"),
        ("H", "Referred to Ways and Means by prior reference.", "Joint Ways and Means"),
    ],
)  # fmt: skip
def test_sequential_referral_counts_under_the_first_committee(
    chamber: str, text: str, committee: str
) -> None:
    row = _row("2025R1", "SB", 1, chamber, "2025-01-13", text)
    found = oregon_session.committee_of([row])
    assert found is not None and found[0] == committee


def test_a_later_referral_moves_the_measure_on() -> None:
    rows = [
        _row("2025R1", "SB", 1, "S", "2025-01-13",
             "Referred to Education, then Ways and Means."),
        _row("2025R1", "SB", 1, "S", "2025-04-01",
             "Recommendation: Do pass and be referred to Ways and Means by prior reference."),
        _row("2025R1", "SB", 1, "S", "2025-04-01",
             "Referred to Ways and Means by prior reference."),
    ]  # fmt: skip
    found = oregon_session.committee_of(rows)
    assert found is not None and found[0] == "Joint Ways and Means"


def test_top_committees_ranks_and_shares(
    db: Conn, tmp_path: Path, archive: Path
) -> None:
    candidate = oregon_session.top_committees(
        sealed_session(db, tmp_path, archive), top=2
    )
    values = numbers_of(candidate)
    assert values["rank:1"] == 2 and values["rank:2"] == 2
    assert values["top_combined"] == 4
    assert values["top_combined_share"] == "66.7%"
    assert [n.label for n in candidate.numbers if n.key.startswith("rank:")] == [
        "#1 House Judiciary",
        "#2 Joint Ways and Means",
    ]


def test_time_to_law_fires_against_the_baseline(
    db: Conn, tmp_path: Path, archive: Path
) -> None:
    session = sealed_session(db, tmp_path, archive)
    baseline = sealed_session(db, tmp_path, archive, "2023R1", baseline_rows())
    candidate = oregon_session.time_to_law(session, baseline)
    assert candidate is not None
    candidate.validate()
    values = numbers_of(candidate)
    assert values["median_days"] == 74.5
    assert values["baseline_median_days"] == 210
    assert values["median_change_days"] == -135.5
    assert candidate.trigger_kind == "change"
    assert set(candidate.source_ids) == {
        session.source["source_id"],
        baseline.source["source_id"],
    }
    assert "faster" in candidate.why_news


def test_time_to_law_stays_quiet_below_the_threshold(
    db: Conn, tmp_path: Path, archive: Path
) -> None:
    session = sealed_session(db, tmp_path, archive)
    same = sealed_session(db, tmp_path, archive, "2023R1", session_rows("2023R1"))
    assert oregon_session.time_to_law(session, same) is None


def test_session_cache_must_reserialize_to_its_seal(
    db: Conn, tmp_path: Path, archive: Path
) -> None:
    cache = tmp_path / "pretty.json"
    cache.write_text(json.dumps(session_rows(), indent=1), encoding="utf-8")
    source, _ = store.seal_dataset_file(
        db,
        cache,
        oregon_session.ORIGIN_URL.format(session="2025R1"),
        archive_dir=archive,
    )
    with pytest.raises(oregon_session.SessionDataError, match="verbatim"):
        oregon_session.load_session(
            "2025R1", source, store.read_sealed_bytes(source, tmp_path)
        )


# --- Store ----------------------------------------------------------------------------


def test_sealing_is_additive_and_idempotent(
    db: Conn, tmp_path: Path, archive: Path
) -> None:
    cache = write_cache(tmp_path / "c.json", session_rows())
    url = oregon_session.ORIGIN_URL.format(session="2025R1")
    first, sealed = store.seal_dataset_file(db, cache, url, archive_dir=archive)
    again, sealed_again = store.seal_dataset_file(db, cache, url, archive_dir=archive)
    assert sealed and not sealed_again
    assert first["source_id"] == again["source_id"]
    assert first["domain"] == "api.oregonlegislature.gov"
    assert db.execute("SELECT count(*) FROM source_registry").fetchone() == (1,)
    blob = Path(first["archive_path"])
    assert blob.read_bytes() == cache.read_bytes()
    assert not blob.stat().st_mode & 0o222


def test_rebuild_never_overwrites_an_editor_decision(
    db: Conn, tmp_path: Path, archive: Path
) -> None:
    candidate = oregon_session.where_bills_died(sealed_session(db, tmp_path, archive))
    candidate_id, added = store.save_candidate(db, candidate)
    assert added
    assert store.decide(db, candidate_id, "killed")
    same_id, added_again = store.save_candidate(db, candidate)
    assert (same_id, added_again) == (candidate_id, False)
    row = store.get_candidate(db, candidate_id)
    assert row is not None and row["decision"] == "killed"
    assert store.list_candidates(db) == []
    assert len(store.list_candidates(db, include_killed=True)) == 1


def test_cli_builds_oregon_candidates(
    db: Conn,
    ledger_dsn: str,
    tmp_path: Path,
    archive: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("newsroom.story_builder.__main__.REPO_ROOT", tmp_path)
    current = write_cache(tmp_path / "2025R1.json", session_rows())
    prior = write_cache(tmp_path / "2023R1.json", baseline_rows())
    args = ["--dsn", ledger_dsn, "--archive-dir", str(archive), "oregon", "--session", "2025R1",
            "--cache", str(current), "--baseline-session", "2023R1", "--baseline-cache", str(prior)]  # fmt: skip
    assert builder_main(args) == 0
    first = json.loads(capsys.readouterr().out)
    assert [c["added"] for c in first["candidates"]] == [True, True, True]
    assert builder_main(args) == 0
    second = json.loads(capsys.readouterr().out)
    assert [c["added"] for c in second["candidates"]] == [False, False, False]
    assert all(not s["newly_sealed"] for s in second["sources"].values())
    assert db.execute("SELECT count(*) FROM story_candidates").fetchone() == (3,)
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)


# --- WA PDC ------------------------------------------------------------------------------


def _pdc(row_id: int, **fields: Any) -> dict[str, Any]:
    row = {
        "id": str(row_id), "report_number": "110394819", "type": "Candidate",
        "filer_name": "Pat Example", "office": "STATE SENATOR",
        "jurisdiction": "LEG DISTRICT 44 - SENATE", "election_year": "2026",
        "amount": "100.00", "receipt_date": "2026-10-20T00:00:00.000",
        "primary_general": "General", "contributor_category": "Individual",
        "contributor_name": "LEE, JORDAN",
    }  # fmt: skip
    row.update(fields)
    return row


def pdc_blob(rows: list[dict[str, Any]]) -> bytes:
    # Socrata's layout: '[' then objects joined by '\n,', not json.dumps output.
    return (
        "[" + "\n,".join(json.dumps(r, separators=(",", ":")) for r in rows) + "]\n"
    ).encode()


PDC_SOURCE = {"source_id": "S-7", "tier": "tier_1_primary", "raw_sha256": "c" * 64}


def test_pdc_rows_are_cut_verbatim_and_filtered() -> None:
    rows = [
        _pdc(1, amount="500.00"),
        _pdc(2, amount="250.00", contributor_name="SMALL CONTRIBUTIONS"),
        _pdc(
            3,
            amount="1000.00",
            office="GOVERNOR",
            jurisdiction="STATE OF WASHINGTON",
            filer_name="Sam Other",
            contributor_name="ACME PAC",
        ),
        _pdc(4, amount="9999.00", type="Political Committee"),
        _pdc(5, amount="75.00", primary_general="Primary"),
        _pdc(6, amount="25.00", contributor_name="ACME PAC"),
    ]
    blob = pdc_blob(rows)
    parsed = wa_pdc.parse_rows(blob)
    assert [p.record_id for p in parsed] == [f"pdc:{i}" for i in range(1, 7)]
    assert all(p.excerpt in blob.decode() for p in parsed)

    by_race = wa_pdc.late_money_by_race(PDC_SOURCE, blob, date(2026, 11, 3))
    by_race.validate()
    values = numbers_of(by_race)
    assert values["total"] == "$1,775.00"
    assert values["contributions"] == 4
    assert values["race:Governor — STATE OF WASHINGTON"] == "$1,000.00"
    assert (by_race.series, by_race.stage) == ("fin", "developing")

    givers = wa_pdc.top_contributors(PDC_SOURCE, blob, date(2026, 11, 3))
    values = numbers_of(givers)
    assert values["named_total"] == "$1,525.00"
    assert values["contributor:ACME PAC"] == "$1,025.00"
    assert values["contributor:LEE, JORDAN"] == "$500.00"
    assert not any("SMALL CONTRIBUTIONS" in n.label for n in givers.numbers)
    assert any("improper" in note for note in givers.caveats)


def test_pdc_race_label_uses_the_filed_position_once() -> None:
    row = wa_pdc.Row(
        _pdc(
            9,
            office="STATE REPRESENTATIVE",
            jurisdiction="LEG DISTRICT 18 - HOUSE",
            position="State Representative Pos. 1",
        ),
        "{}",
    )
    assert row.race == (
        "State Representative — LEG DISTRICT 18 - HOUSE, State Representative Pos. 1"
    )


def test_pdc_query_window_is_the_30_days_before_election_day() -> None:
    assert wa_pdc.window(date(2026, 11, 3)) == (date(2026, 10, 4), date(2026, 11, 2))
    url = wa_pdc.query_url(date(2026, 11, 3))
    assert "2026-10-04T00%3A00%3A00" in url and "2026-11-02T23%3A59%3A59" in url
    assert "address" not in url


# --- World State Brief --------------------------------------------------------------------


def add_spec1_lead(
    conn: Conn,
    source_id: str,
    score: float,
    topic: str,
    age_days: float,
    spec1_tier: str = "llm_verified",
) -> uuid.UUID:
    conn.execute(
        """
        INSERT INTO source_registry (source_id, url, domain, tier, raw_sha256, archive_path, verbatim_text, retrieved_at)
        VALUES (%s, 'https://www.congress.gov/x', 'congress.gov', 'tier_1_primary', %s, 'a.blob', 'text', now())
        """,
        (source_id, "d" * 64),
    )
    record_id = uuid.uuid4()
    receipt = {
        "verbatim_excerpts": {source_id: f"excerpt {source_id}"},
        "artifacts": [{"source_id": source_id, "metadata": {
            "engine": "spec-1", "spec1_record_id": f"rec-{source_id}",
            "spec1_classification": topic, "spec1_analysis_tier": spec1_tier,
            "spec1_schema_version": 2, "human_verdict": None}}],
    }  # fmt: skip
    conn.execute(
        """
        INSERT INTO triage_records (record_id, adapter_name, subject_domain, anomaly_score,
            decomposition_receipt, paste_ready_prompt, source_ids, created_at)
        VALUES (%s, 'spec1_importer', 'spec1_osint', %s, %s, 'x', %s, %s)
        """,
        (
            record_id,
            score,
            json.dumps(receipt),
            [source_id],
            datetime.now(UTC) - timedelta(days=age_days),
        ),
    )
    return record_id


def test_world_state_brief_picks_by_score_recency_and_topic(db: Conn) -> None:
    add_spec1_lead(db, "S-11", 90, "INVESTIGATE", 1)
    add_spec1_lead(db, "S-12", 85, "INVESTIGATE", 2)
    add_spec1_lead(db, "S-13", 80, "INVESTIGATE", 1)  # third on one topic: left out
    add_spec1_lead(db, "S-14", 60, "MONITOR", 3, spec1_tier="rule_based")
    add_spec1_lead(db, "S-15", 99, "MONITOR", 12)  # outside the week
    candidate = world_state_brief.build(db, datetime.now(UTC))
    assert candidate is not None
    candidate.validate()
    assert candidate.source_ids == ["S-11", "S-12", "S-14"]
    assert (candidate.series, candidate.trigger_kind) == ("wsb", "pattern")
    assert all(r.provenance["input"] == "unverified input" for r in candidate.records)
    tiers = {
        r.source_id: r.provenance["spec1_analysis_tier"] for r in candidate.records
    }
    # The ledger's own rule_based tier is never used to filter.
    assert tiers == {
        "S-11": "llm_verified",
        "S-12": "llm_verified",
        "S-14": "rule_based",
    }


def test_world_state_brief_needs_two_items(db: Conn) -> None:
    add_spec1_lead(db, "S-11", 90, "INVESTIGATE", 1)
    assert world_state_brief.build(db, datetime.now(UTC)) is None


def add_engine_lead(
    conn: Conn,
    source_id: str,
    adapter_name: str,
    subject_domain: str,
    score: float,
    age_days: float = 1.0,
    *,
    restricted: bool = False,
    editor_only: dict[str, Any] | None = None,
) -> uuid.UUID:
    conn.execute(
        """
        INSERT INTO source_registry (source_id, url, domain, tier, raw_sha256, archive_path, verbatim_text, retrieved_at)
        VALUES (%s, 'https://example.gov/record', 'example.gov', 'tier_1_primary', %s, 'a.blob', 'text', now())
        """,
        (source_id, "e" * 64),
    )
    if restricted:
        conn.execute(
            "INSERT INTO restricted_sources (source_id, reason) VALUES (%s, 'protected site')",
            (source_id,),
        )
    record_id = uuid.uuid4()
    receipt: dict[str, Any] = {
        "verbatim_excerpts": {source_id: f"excerpt {source_id}"},
        "artifacts": [{"source_id": source_id, "metadata": {"kind": adapter_name}}],
    }
    if editor_only is not None:
        receipt["editor_only"] = editor_only
    conn.execute(
        """
        INSERT INTO triage_records (record_id, adapter_name, subject_domain, anomaly_score,
            decomposition_receipt, paste_ready_prompt, source_ids, public_question, created_at)
        VALUES (%s, %s, %s, %s, %s, 'x', %s, %s, %s)
        """,
        (
            record_id,
            adapter_name,
            subject_domain,
            score,
            json.dumps(receipt),
            [source_id],
            f"What happened in {source_id}?",
            datetime.now(UTC) - timedelta(days=age_days),
        ),
    )
    return record_id


def test_world_state_brief_all_engines_family_first_and_caps(db: Conn) -> None:
    for idx, score in enumerate((95, 92, 91, 90), start=1):
        add_engine_lead(db, f"S-10{idx}", "delos_econ", "supply_chain", score)
    add_engine_lead(db, "S-105", "finance_markets", "financial_markets", 88)
    add_engine_lead(db, "S-106", "seldon_civic", "federal_legislation", 45)
    add_engine_lead(db, "S-107", "klein_biomed", "science_health", 42)
    add_spec1_lead(db, "S-108", 50, "INVESTIGATE", 1)

    candidate = world_state_brief.build(db, datetime.now(UTC))
    assert candidate is not None
    candidate.validate()
    assert set(candidate.source_ids) == {
        "S-101",
        "S-102",
        "S-103",
        "S-106",
        "S-107",
        "S-108",
    }
    assert "S-104" not in candidate.source_ids
    assert "S-105" not in candidate.source_ids
    families = {
        n.key: n.value for n in candidate.numbers if n.key.startswith("family:")
    }
    assert families["family:economy"] == 3
    assert families["family:civic"] == 1
    assert families["family:health"] == 1


def test_world_state_brief_redacts_restricted_and_editor_only(db: Conn) -> None:
    add_engine_lead(
        db,
        "S-201",
        "trantor_antiquity",
        "archaeological_antiquity",
        85,
        restricted=True,
        editor_only={"lat": 45.1234, "lon": -122.5678},
    )
    add_engine_lead(
        db,
        "S-202",
        "finance_markets",
        "financial_markets",
        80,
        editor_only={"insider_name": "Jane Private Executive", "officer_title": "CFO"},
    )
    candidate = world_state_brief.build(db, datetime.now(UTC))
    assert candidate is not None
    by_src = {r.source_id: r for r in candidate.records}
    assert by_src["S-201"].excerpt == ""
    assert "url" not in by_src["S-201"].provenance
    assert by_src["S-201"].provenance["restricted"] is True
    assert by_src["S-202"].excerpt == "excerpt S-202"
    serialized = json.dumps(
        [
            {"label": r.label, "excerpt": r.excerpt, "prov": r.provenance}
            for r in candidate.records
        ]
    )
    assert "Jane Private Executive" not in serialized
    assert "45.1234" not in serialized
    assert "editor_only" not in serialized


def test_world_state_brief_excludes_research_leads_and_counts_telemetry(
    db: Conn,
) -> None:
    add_engine_lead(db, "S-301", "seldon_civic", "federal_legislation", 75)
    add_engine_lead(db, "S-302", "finance_markets", "financial_markets", 70)
    db.execute(
        """
        INSERT INTO research_leads (lead_id, adapter_name, subject_domain, anomaly_score,
            failed_gate, failed_reason, public_question, paste_ready_prompt, receipt)
        VALUES (%s, 'finance_markets', 'financial_markets', 99.0,
            'authority', 'needs_primary_source', 'Unverified research lead?', 'prompt', '{}'::jsonb)
        """,
        (uuid.uuid4(),),
    )
    db.execute(
        """
        INSERT INTO sociology_telemetry.narrative_observations (
            domain, narrative_label, observed_text, source_ids, metrics, observed_at
        )
        VALUES (6, 'uap_cluster', 'observed text', ARRAY[]::text[], %s, now())
        """,
        (json.dumps({"receipt": {"detector": "valis_uap"}}),),
    )
    candidate = world_state_brief.build(db, datetime.now(UTC))
    assert candidate is not None
    assert all("Unverified research lead" not in r.label for r in candidate.records)
    assert set(candidate.source_ids) == {"S-301", "S-302"}
    telem = [n for n in candidate.numbers if n.key == "telemetry:valis_uap"]
    assert len(telem) == 1
    assert telem[0].value == 1
    assert telem[0].record_ids == ()
    assert "sociology_telemetry.narrative_observations" in telem[0].label


# --- Desk -----------------------------------------------------------------------------------


@pytest.fixture
def built(db: Conn, tmp_path: Path, archive: Path) -> dict[str, Any]:
    session = sealed_session(db, tmp_path, archive)
    candidate = oregon_session.where_bills_died(session)
    candidate_id, _ = store.save_candidate(db, candidate)
    return {
        "id": candidate_id,
        "source": session.source["source_id"],
        "candidate": candidate,
    }


def draft_payload(source_id: str) -> dict[str, Any]:
    return {
        "headline": "Oregon committees held six measures at adjournment",
        "deck": "A count from the session's action history.",
        "body_markdown": (
            f'Six of eight measures ended the session "In committee upon adjournment." [{source_id}]\n\n'
            f"Two were in the Joint Committee on Ways and Means. [{source_id}]"
        ),
        "verified_claims": [
            {
                "claim": "Six of eight measures stayed in committee",
                "source_ids": [source_id],
            }
        ],
        "uncertainty_disclosures": ["The records do not say why measures stopped."],
    }


@pytest.fixture
def desk(
    ledger_dsn: str, tmp_path: Path, built: dict[str, Any]
) -> tuple[TestClient, FakeAnthropic, Path]:
    client = FakeAnthropic(draft_payload(built["source"]))
    web = tmp_path / "web_public"
    app = create_app(
        ledger_dsn,
        lambda: drafter(client),
        deployer=Deployer(DeployConfig(dsn=ledger_dsn, web_public=web)),
        archive_root=tmp_path,
    )
    return (
        TestClient(app, base_url=BASE_URL),
        client,
        web / "src" / "data" / "presentation.json",
    )


def test_candidates_tab_lists_candidates_as_unverified_input(
    desk: tuple[TestClient, FakeAnthropic, Path], built: dict[str, Any]
) -> None:
    client, _, _ = desk
    html = client.get("/candidates").text
    assert "[CANDIDATES]" in html
    assert built["candidate"].title in html
    assert "Unverified input" in html
    assert "comparison" in html
    assert "Draft on desk" not in html  # not promoted yet


def test_candidate_page_shows_records_with_tier_and_provenance(
    desk: tuple[TestClient, FakeAnthropic, Path], built: dict[str, Any]
) -> None:
    client, _, _ = desk
    html = client.get(f"/candidates/{built['id']}").text
    first = built["candidate"].records[0]
    assert first.record_id in html
    assert "tier_1_primary" in html
    assert first.provenance["row_key"] in html
    assert built["source"] in html
    assert client.get(f"/candidates/{uuid.uuid4()}").status_code == 404


def test_promote_hold_kill(
    desk: tuple[TestClient, FakeAnthropic, Path], built: dict[str, Any], db: Conn
) -> None:
    client, _, _ = desk
    for decision in ("held", "killed", "promoted"):
        response = client.post(
            f"/candidates/{built['id']}/decision", data={"decision": decision}
        )
        assert response.status_code == 200
        row = store.get_candidate(db, built["id"])
        assert row is not None and row["decision"] == decision
    assert (
        client.post(
            f"/candidates/{built['id']}/decision", data={"decision": "publish"}
        ).status_code
        == 422
    )


def test_drafting_needs_promotion(
    desk: tuple[TestClient, FakeAnthropic, Path], built: dict[str, Any], db: Conn
) -> None:
    client, fake, _ = desk
    assert client.post(f"/candidates/{built['id']}/draft").status_code == 409
    assert fake.calls == []
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)


def test_drafting_a_candidate_lands_on_the_desk_unpublished(
    desk: tuple[TestClient, FakeAnthropic, Path], built: dict[str, Any], db: Conn
) -> None:
    client, fake, presentation = desk
    store.decide(db, built["id"], "promoted")
    response = client.post(f"/candidates/{built['id']}/draft", follow_redirects=False)
    assert response.status_code == 303
    slug = response.headers["location"].removeprefix("/?article=")

    # The drafter got the candidate's numbers and only its sealed source.
    sent = fake.calls[0]["messages"][0]["content"]
    assert "unverified input" in sent
    assert "Measures left in committee at adjournment: 6 measures" in sent
    assert built["source"] in sent

    row = db.execute(
        "SELECT status::text, analysis_tier::text, human_approved, source_ids, badge_type, uncertainty_disclosures FROM articles WHERE slug = %s",
        (slug,),
    ).fetchone()
    assert row is not None
    status, tier, approved, source_ids, badge, disclosures = row
    assert (status, tier, approved) == ("drafting", "rule_based", False)
    assert source_ids == [built["source"]] and badge == "FACT BRIEF"
    assert "The records do not say why measures stopped." in disclosures
    assert any("Counts are of measures" in item for item in disclosures)
    candidate = store.get_candidate(db, built["id"])
    assert candidate is not None and candidate["article_slug"] == slug
    assert load_presentation(presentation)[slug]["series"] == "cib"

    # Opening it on the desk shows the source records attached and the live gates.
    page = client.get(f"/?article={slug}").text
    assert "Story candidate · source records attached" in page
    assert built["candidate"].records[0].record_id in page
    assert "dors_venabili Gates" in page
    # A second draft request returns the same article, never a copy.
    again = client.post(f"/candidates/{built['id']}/draft", follow_redirects=False)
    assert again.headers["location"] == f"/?article={slug}"
    assert len(fake.calls) == 1
    # A drafted candidate cannot be killed out from under its article.
    assert not store.decide(db, built["id"], "killed")


def test_signing_in_a_candidate_promotes_and_drafts_it(
    ledger_dsn: str, tmp_path: Path, built: dict[str, Any], db: Conn
) -> None:
    """Automated mode: one sign-off promotes the candidate and starts the draft."""

    class Claude(ClaudeDrafter):
        def ask(self, system: str, message: str, schema: dict[str, Any]) -> str:
            if "headline" in schema["properties"]:
                return json.dumps(draft_payload(built["source"]))
            roles = [{"source_id": built["source"], "role": "government_record"}]
            return json.dumps({"source_roles": roles, "series": "fin"})

    web = tmp_path / "web_public"
    app = create_app(
        ledger_dsn,
        lambda: None,
        deployer=Deployer(DeployConfig(dsn=ledger_dsn, web_public=web)),
        auto_drafter=Claude,
        auto_submit=lambda job: job(),
    )
    client = TestClient(app, base_url=BASE_URL)
    client.post("/desk-mode", data={"mode": "automated"})
    page = client.get(f"/candidates/{built['id']}").text
    assert "[Sign In Story]" in page and ">[Draft]<" not in page
    assert "[Review And Sign In]" in client.get("/candidates").text

    client.post(
        f"/candidates/{built['id']}/sign-in", data={"editor_name": "Desk Editor"}
    )

    candidate = store.get_candidate(db, built["id"])
    assert candidate is not None and candidate["decision"] == "promoted"
    slug = candidate["article_slug"]
    row = db.execute(
        "SELECT source_roles, status::text FROM articles WHERE slug = %s", (slug,)
    ).fetchone()
    assert row == ({built["source"]: "government_record"}, "drafting")
    # The story builder already chose the series, so the suggestion is not used.
    framing = load_presentation(web / "src" / "data" / "presentation.json")
    assert framing[slug]["series"] == "cib"


def test_draft_sources_are_verbatim_record_samples(
    built: dict[str, Any], db: Conn
) -> None:
    candidate = store.get_candidate(db, built["id"])
    assert candidate is not None
    sources = [store.get_source(db, built["source"])]
    (source,) = drafting.draft_sources(candidate, sources)
    lines = source.text.splitlines()[1:]
    excerpts = {r["excerpt"] for r in candidate["records"]}
    assert lines and all(line in excerpts for line in lines)


def test_without_a_key_a_promoted_candidate_waits_for_a_pasted_reply(
    ledger_dsn: str, tmp_path: Path, built: dict[str, Any], db: Conn
) -> None:
    web = tmp_path / "web_public"
    app = create_app(
        ledger_dsn,
        lambda: None,
        deployer=Deployer(DeployConfig(dsn=ledger_dsn, web_public=web)),
        archive_root=tmp_path,
    )
    client = TestClient(app, base_url=BASE_URL)
    assert (
        'data-next-step="not_promoted"' in client.get(f"/candidates/{built['id']}").text
    )
    store.decide(db, built["id"], "promoted")
    assert (
        'data-next-step="candidate_ready"'
        in client.get(f"/candidates/{built['id']}").text
    )

    response = client.post(f"/candidates/{built['id']}/draft", follow_redirects=False)
    assert response.status_code == 303
    step = response.headers["location"]
    assert step.startswith("/claude-steps/")
    assert db.execute("SELECT count(*) FROM articles").fetchone() == (0,)
    page = client.get(f"/candidates/{built['id']}").text
    assert 'data-next-step="by_hand"' in page and step in page
    packet = client.get(f"{step}/packet").text
    assert "Measures left in committee at adjournment: 6 measures" in packet

    pasted = client.post(
        f"{step}/reply",
        data={
            "reply": json.dumps(draft_payload(built["source"])),
            "editor_name": "Desk Editor",
        },
        follow_redirects=False,
    )
    assert pasted.status_code == 303
    slug = pasted.headers["location"].removeprefix("/?article=")
    candidate = store.get_candidate(db, built["id"])
    assert candidate is not None and candidate["article_slug"] == slug
    presentation = web / "src" / "data" / "presentation.json"
    assert load_presentation(presentation)[slug]["series"] == "cib"
