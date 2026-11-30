"""Lead -> Case File draft: what the machine fills, what it leaves, and the check."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from field_dossier.case_file import (
    BLANKS,
    CaseFileError,
    build_case_file,
    candidate_leads,
    check_case_file,
    load_record,
    unmark_case_file,
    write_case_file,
)
from scripts.lead_to_case_file import main

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
PAGE = b"SKY MYSTERY. Farmers report a flying saucer over the ridge."


def row(tmp_path: Path, **over: Any) -> dict[str, Any]:
    blob = tmp_path / "S-900000001.blob"
    blob.write_bytes(PAGE)
    base: dict[str, Any] = {
        "record_id": "abcdef1234567890abcdef12",
        "beat": "uap_ancient",
        "producer": "chronicling_america",
        "title": "Flying saucer over the ridge",
        "central_finding": "This newspaper passage uses the phrase “flying saucer”.",
        "reference": "The Bend Bulletin, 1947-07-08, p. 1",
        "record_date": "1947-07-08",
        "score": 61.0,
        "signal": "PRESS_MENTION",
        "open_question": "What did the witnesses describe?",
        "records_to_pull": [
            "https://chroniclingamerica.loc.gov/lccn/x/1947-07-08/ed-1/seq-1/"
        ],
        "evidence": [
            {
                "source_id": "S-900000001",
                "source_name": "chronicling_america_page",
                "origin_url": "https://tile.loc.gov/x.xml",
                "sha256": hashlib.sha256(PAGE).hexdigest(),
                "captured_at": "2026-11-29T11:50:00+00:00",
                "archive_path": str(blob),
                "tier": "tier_2_press",
                "kind": "alto_xml",
                "fixture": False,
            }
        ],
        "excerpt": "Farmers report a flying saucer over the ridge.",
        "location": "",
        "analysis_tier": "code_verified",
        "verifier_model": "llama3.2:latest",
        "verifier_note": "whole claim checked exactly in code; model did not confirm: a phrase",
        "edition": "2026-11-29",
        "run_id": "run1234",
        "content_hash": "c" * 64,
    }
    base.update(over)
    return base


def fill_all(html: str) -> str:
    return re.sub(r'<span class="f" data-fill="[^"]+">[^<]*</span>', "written", html)


def test_draft_has_every_blank_and_the_machine_facts(tmp_path: Path) -> None:
    html = build_case_file(row(tmp_path), now=NOW)
    assert sorted(re.findall(r'data-fill="([^"]+)"', html)) == sorted(
        b.key for b in BLANKS
    )
    assert "seal matches" in html
    assert hashlib.sha256(PAGE).hexdigest() in html
    assert "CF-2026-11-29-UAP-ANCIENT-abcdef12" in html
    assert "Draft · not reviewed" in html
    assert "HOW TO FINISH THIS CASE FILE" in html
    assert "Not primary records: S-01 (tier_2_press)" in html
    assert "Whether what it reports happened is" in html


def test_check_lists_each_blank_then_passes_when_filled(tmp_path: Path) -> None:
    html = build_case_file(row(tmp_path), now=NOW)
    problems = check_case_file(html)
    assert len(problems) == len(BLANKS)
    assert all(p.startswith("blank left:") for p in problems)
    assert check_case_file(fill_all(html)) == []


@pytest.mark.parametrize(
    ("change", "state"), [("tamper", "mismatch"), ("delete", "missing")]
)
def test_check_refuses_a_seal_that_no_longer_matches(
    tmp_path: Path, change: str, state: str
) -> None:
    record = row(tmp_path)
    html = fill_all(build_case_file(record, now=NOW))
    blob = Path(record["evidence"][0]["archive_path"])
    if change == "tamper":
        blob.write_bytes(PAGE + b" edited")
    else:
        blob.unlink()
    assert check_case_file(html) == [f"S-01 seal {state}: {blob}"]


def test_check_refuses_a_file_this_tool_did_not_make() -> None:
    assert check_case_file("<html>hand made</html>") == [
        "evidence list missing: the draft was not made by this tool"
    ]


def test_every_value_is_escaped(tmp_path: Path) -> None:
    evil = "<script>alert(1)</script>"
    html = build_case_file(
        row(tmp_path, title=evil, excerpt=evil, verifier_note=evil), now=NOW
    )
    assert evil not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    found = re.search(r'id="case-evidence">(.*?)</script>', html, re.DOTALL)
    assert found and json.loads(found.group(1))[0]["n"] == 1


def test_load_record_takes_the_latest_row_and_refuses_ambiguity(tmp_path: Path) -> None:
    old, new = row(tmp_path, score=1.0), row(tmp_path, score=2.0)
    other = row(tmp_path, record_id="abcdef99")
    assert load_record([old, new], "abcdef1234")["score"] == 2.0
    with pytest.raises(CaseFileError, match="matches 2 records"):
        load_record([new, other], "abcdef")
    with pytest.raises(CaseFileError, match="at least 6"):
        load_record([new], "abc")
    with pytest.raises(CaseFileError, match="no record"):
        load_record([new], "zzzzzz")


def test_candidate_leads_skip_verified_and_put_code_verified_first(
    tmp_path: Path,
) -> None:
    rows = [
        row(tmp_path, record_id="r1", analysis_tier="rule_based", score=90.0),
        row(tmp_path, record_id="r2", analysis_tier="code_verified", score=10.0),
        row(tmp_path, record_id="r3", analysis_tier="llm_verified"),
    ]
    assert [r["record_id"] for r in candidate_leads(rows)] == ["r2", "r1"]


def test_write_never_overwrites(tmp_path: Path) -> None:
    out = tmp_path / "drafts"
    path = write_case_file(row(tmp_path), out, now=NOW)
    assert path.name == "cf-2026-11-29-uap-ancient-abcdef12.html"
    with pytest.raises(CaseFileError, match="already exists"):
        write_case_file(row(tmp_path), out, now=NOW)


def test_cli_make_then_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps(row(tmp_path)) + "\n", encoding="utf-8")
    out = tmp_path / "drafts"
    assert main(["--ledger", str(ledger), "list"]) == 0
    assert "code_verified" in capsys.readouterr().out
    assert (
        main(["--ledger", str(ledger), "make", "abcdef12", "--out-dir", str(out)]) == 0
    )
    [draft] = out.glob("*.html")
    assert main(["check", str(draft)]) == 1
    assert f"{len(BLANKS)} to do" in capsys.readouterr().out
    draft.write_text(fill_all(draft.read_text(encoding="utf-8")), encoding="utf-8")
    assert main(["check", str(draft)]) == 0
    assert main(["--ledger", str(tmp_path / "none.jsonl"), "list"]) == 2


def test_text_written_inside_a_blank_is_kept_and_unmarked(tmp_path: Path) -> None:
    html = build_case_file(row(tmp_path), now=NOW)
    needs = next(b.needs for b in BLANKS if b.key == "summary")
    marked = f'<span class="f" data-fill="summary">{needs}</span>'
    assert marked in html
    written = html.replace(
        marked, '<span class="f" data-fill="summary">The page reports lights.</span>'
    )
    problems = check_case_file(written)
    assert len(problems) == len(BLANKS)
    assert [p for p in problems if p.startswith("written but still marked")] == [
        (
            "written but still marked as a blank: Executive Summary — "
            f"{needs} (run: lead_to_case_file.py unmark <file>)"
        )
    ]

    fixed, keys = unmark_case_file(written)
    assert keys == ["summary"]
    assert "The page reports lights." in fixed
    assert 'data-fill="summary"' not in fixed
    # the other eleven are still blanks, and still reported as blanks
    assert len(check_case_file(fixed)) == len(BLANKS) - 1
    assert all(p.startswith("blank left:") for p in check_case_file(fixed))
    assert unmark_case_file(html) == (html, [])


def test_every_title_is_in_brackets(tmp_path: Path) -> None:
    html = build_case_file(row(tmp_path), now=NOW)
    assert "<h1>[Case File]</h1>" in html
    assert "<title>[Case File · " in html
    assert "<h2>[E X E C U T I V E   S U M M A R Y]</h2>" in html
    assert '<h4 class="kicker">[THE LEAD]</h4>' in html
    assert '<div class="boxh">[HOW TO FINISH THIS CASE FILE]</div>' in html
    headings = re.findall(r"<h([1-4])[^>]*>(.*?)</h\1>", html, re.DOTALL)
    assert headings and all(text.startswith("[") for _, text in headings)
    # The headline and question blanks sit inside the brackets and still count.
    assert '<div class="verb">[<span' in html
    assert len(check_case_file(html)) == len(BLANKS)
