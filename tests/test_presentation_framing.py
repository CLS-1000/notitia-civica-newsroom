"""Tests for P5-P7: desk presentation framing, plain-language check, and preflight warnings."""

from __future__ import annotations

from pathlib import Path

import pytest

from newsroom.harlan_eternity.signoff import REQUIRED_CHECKS, missing_checks
from newsroom.penfield_desk.app import presentation_from_form
from newsroom.penfield_desk.cockpit import (
    load_presentation,
    presentation_warnings,
    save_presentation_entry,
)


def test_required_checks_includes_plain_language() -> None:
    assert "plain_language_reviewed" in REQUIRED_CHECKS
    all_four = {k: True for k in REQUIRED_CHECKS if k != "plain_language_reviewed"}
    assert missing_checks(all_four) == ["plain_language_reviewed"]
    assert missing_checks(all_four | {"plain_language_reviewed": True}) == []


def test_presentation_from_form_normalizes_and_skips_empty() -> None:
    assert presentation_from_form({}) is None
    assert (
        presentation_from_form(
            {
                "pres_series": "invalid-code",
                "pres_stage": "unknown-stage",
                "pres_thread": "Bad Thread With Spaces!",
            }
        )
        is None
    )

    parsed = presentation_from_form(
        {
            "pres_series": "cib",
            "pres_stage": "breaking",
            "pres_jurisdiction": " US-OR-Portland ",
            "pres_topics": "Water Audit,  Campaign Finance!! , ",
            "pres_thread": "oregon-2026-session",
        }
    )
    assert parsed == {
        "series": "cib",
        "stage": "breaking",
        "thread": "oregon-2026-session",
        "jurisdiction": "us-or-portland",
        "topics": ["water-audit", "campaign-finance"],
    }


def test_save_and_load_presentation_roundtrip(tmp_path: Path) -> None:
    target = tmp_path / "src" / "data" / "presentation.json"
    save_presentation_entry(
        target,
        "first-brief",
        {
            "series": "fin",
            "stage": "breaking",
            "thread": None,
            "jurisdiction": "wa",
            "topics": [],
        },
    )
    save_presentation_entry(
        target,
        "second-brief",
        {
            "series": "cib",
            "stage": "synthesis",
            "thread": "water-2026",
            "jurisdiction": "or",
            "topics": ["water"],
        },
    )

    loaded = load_presentation(target)
    assert set(loaded) == {"first-brief", "second-brief"}
    assert loaded["first-brief"]["series"] == "fin"
    assert loaded["second-brief"]["thread"] == "water-2026"


@pytest.mark.parametrize(
    ("articles", "presentation", "expected_substrings"),
    [
        (
            [{"slug": "unlabelled-slug"}],
            {},
            ["unlabelled-slug: missing entry in presentation.json"],
        ),
        (
            [{"slug": "partial-slug"}],
            {"partial-slug": {"series": "cib", "stage": None}},
            ["partial-slug: incomplete series or stage"],
        ),
        (
            [{"slug": "complete-slug"}],
            {"complete-slug": {"series": "cib", "stage": "breaking", "thread": None}},
            [],
        ),
    ],
)
def test_presentation_warnings(
    articles: list[dict[str, object]],
    presentation: dict[str, dict[str, object]],
    expected_substrings: list[str],
) -> None:
    warnings = presentation_warnings(articles, presentation)
    assert len(warnings) == len(expected_substrings)
    for expected, actual in zip(expected_substrings, warnings, strict=True):
        assert expected in actual
