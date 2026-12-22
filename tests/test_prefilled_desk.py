"""The desk fills in what the sealed records already settle."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
from fastapi.testclient import TestClient

from newsroom.penfield_desk import guide, source_roles
from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.candidates import draft_candidate, drafting_sources
from newsroom.penfield_desk.claude_drafter import DraftResult, DraftSource
from newsroom.story_builder import drafting, store, world_state_brief

Conn = psycopg.Connection[tuple[Any, ...]]
RECALL = json.dumps(
    {
        "results": [
            {
                "recalling_firm": "Example Pharma",
                "classification": "Class I",
                "reason_for_recall": "Presence of Particulate Matter",
            }
        ]
    },
    indent=2,
)
FEED = json.dumps(
    {
        "vulnerabilities": [
            {"cveID": f"CVE-2099-{n:04}", "vendor": f"Vendor {n}", "notes": "x" * 400}
            for n in range(400)
        ]
    }
)


def add_lead(
    db: Conn, source_id: str, url: str, text: str, excerpt: str, domain: str
) -> None:
    db.execute(
        """
        INSERT INTO source_registry (source_id, url, domain, tier, raw_sha256,
                                     archive_path, verbatim_text, retrieved_at)
        VALUES (%s, %s, 'agency.gov', 'tier_1_primary', %s, 'a.blob', %s, now())
        """,
        (source_id, url, "a" * 64, text),
    )
    db.execute(
        """
        INSERT INTO triage_records (record_id, adapter_name, subject_domain,
            anomaly_score, decomposition_receipt, paste_ready_prompt, source_ids)
        VALUES (%s, %s, %s, 80, %s, 'x', %s)
        """,
        (
            uuid.uuid4(),
            domain,
            domain,
            json.dumps({"verbatim_excerpts": {source_id: excerpt}}),
            [source_id],
        ),
    )


def brief(db: Conn) -> dict[str, Any]:
    add_lead(
        db,
        "S-1",
        "https://api.fda.gov/drug/enforcement.json",
        RECALL,
        "Presence of Particulate Matter",
        "supply_chain",
    )
    add_lead(
        db,
        "S-2",
        "https://www.cisa.gov/kev.json",
        FEED,
        "CVE-2099-0200",
        "cyber_threat",
    )
    add_lead(
        db,
        "S-3",
        "https://www.blm.gov/site",
        "SECRET LOCATION",
        "SECRET",
        "archaeological_antiquity",
    )
    db.execute(
        "INSERT INTO restricted_sources (source_id, reason) VALUES ('S-3', 'site')"
    )
    built = world_state_brief.build(db, datetime.now(UTC))
    assert built is not None
    candidate_id, _ = store.save_candidate(db, built)
    store.decide(db, candidate_id, "promoted")
    candidate = store.get_candidate(db, candidate_id)
    assert candidate is not None
    return candidate


class OneSourceDrafter:
    """Cites S-1 only and leaves the brief's other sources out."""

    def draft(self, lead_prompt: str, sources: list[DraftSource]) -> DraftResult:
        self.prompt, self.sources = lead_prompt, {s.source_id: s.text for s in sources}
        return DraftResult(
            headline="FDA lists a Class I recall by Example Pharma",
            deck="One recall record.",
            body_markdown='The record gives "Presence of Particulate Matter" [S-1].',
            verified_claims=[],
            uncertainty_disclosures=["The other leads are not described."],
        )


def test_brief_sources_carry_the_record_not_just_the_matched_words(db: Conn) -> None:
    candidate = brief(db)
    texts = {
        s.source_id: s.text
        for s in drafting.draft_sources(candidate, drafting_sources(db, candidate))
    }
    assert '"recalling_firm": "Example Pharma"' in texts["S-1"]
    # From a long feed: the whole matching entry, verbatim, and no other.
    assert '"vendor": "Vendor 200"' in texts["S-2"]
    assert "Vendor 199" not in texts["S-2"] and "Vendor 201" not in texts["S-2"]
    assert texts["S-2"].splitlines()[-1] in FEED
    # A restricted source's text never reaches the request.
    assert "SECRET" not in texts["S-3"]
    prompt = drafting.lead_prompt(candidate)
    assert all(f": {source_id}" in prompt for source_id in ("S-1", "S-2"))


def test_record_passage_falls_back_without_rewording() -> None:
    text = "\n".join(f"line {n} of the register" for n in range(2000))
    around = drafting.record_passage(text, "line  1500\nof the", 1000)
    assert "line 1500 of the register" in around and around in text
    assert len(around) <= 1000
    assert drafting.record_passage(text, "", 1000).startswith("line 0 of")


def test_new_brief_opens_filled_in_and_agrees_it_is_ready(
    db: Conn, ledger_dsn: str, tmp_path: Path
) -> None:
    slug = draft_candidate(db, brief(db), OneSourceDrafter(), tmp_path / "p.json")
    row = db.execute(
        "SELECT source_roles, badge_type FROM articles WHERE slug = %s", (slug,)
    ).fetchone()
    assert row == (
        dict.fromkeys(("S-1", "S-2", "S-3"), "government_record"),
        "FACT BRIEF",
    )
    # An older draft with no roles gets the same ones, and uncited sources do
    # not hold it at [Gates Failing].
    db.execute("UPDATE articles SET source_roles = '{}' WHERE slug = %s", (slug,))
    client = TestClient(
        create_app(ledger_dsn, lambda: None), base_url="http://127.0.0.1:8000"
    )
    page = client.get(f"/?article={slug}").text
    assert page.count('value="government_record" selected') == 3
    step = guide.story_next_step(db, slug, web_public=tmp_path, target=tmp_path)
    assert step is not None and "Failing" not in str(step)


def test_roles_are_filled_only_when_the_publisher_settles_them() -> None:
    role = source_roles.default_role
    assert role("https://api.fda.gov/drug/x.json") == "government_record"
    assert role("https://notreallygov.com/a.gov") is None
    assert (
        role(
            "https://olis.oregonlegislature.gov/liz/2022r1/Downloads/PublicTestimonyDocument/1"
        )
        is None
    )
    saved = {"S-1": "official"}
    assert source_roles.with_defaults(saved, [("S-1", "https://a.gov/")]) == saved
