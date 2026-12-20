"""The EDITORIAL badge's gates. Pure functions: no database, no model."""

from __future__ import annotations

import pytest

from newsroom.dors_venabili.gatekeeper import (
    audit_editorial,
    check_source_diversity,
    has_editorial_label,
    is_steelman,
    run_all_gates,
)

TEXTS = {
    "S-1": "The agency reported 14 closed sites in June.",
    "S-2": "The board voted 5 to 2 to delay the audit.",
}
TIER_1 = {"S-1": "tier_1_primary", "S-2": "tier_1_primary"}
HEADLINE = "Editorial: The board should finish the audit before the vote"
BODY = (
    "The agency reported 14 closed sites in June. [S-1]\n\n"
    "We think the board should finish the audit before it votes again. [S-2]\n\n"
    "Steelman: The board voted to delay so the audit could cover a full year. [S-2]"
)
ROLES = {"S-1": "government_record", "S-2": "government_record"}


def editorial(**overrides: object) -> list[str]:
    values: dict[str, object] = {
        "headline": HEADLINE,
        "body": BODY,
        "badge_type": "EDITORIAL",
        "source_tiers": TIER_1,
    } | overrides
    return audit_editorial(
        str(values["headline"]),
        str(values["body"]),
        badge_type=str(values["badge_type"]),
        source_tiers=values["source_tiers"],  # type: ignore[arg-type]
    )


def test_labeled_sourced_editorial_with_a_steelman_passes() -> None:
    assert editorial() == []


@pytest.mark.parametrize("badge", ["ANALYSIS", "FACT BRIEF", "INVESTIGATION", ""])
def test_other_badges_are_not_held_to_editorial_rules(badge: str) -> None:
    assert editorial(badge_type=badge, headline="Board delays audit", body="x") == []


@pytest.mark.parametrize("badge", ["EDITORIAL", "[EDITORIAL]", "editorial"])
def test_badge_spellings_all_count(badge: str) -> None:
    assert editorial(badge_type=badge, headline="Board should finish audit")


@pytest.mark.parametrize(
    "headline",
    ["The board should finish the audit", "Opinion: finish the audit", ""],
)
def test_editorial_headline_must_carry_the_label(headline: str) -> None:
    issues = editorial(headline=headline)
    assert issues == [
        (
            "an editorial headline must start with 'Editorial:', so readers know "
            "it is opinion"
        )
    ]


@pytest.mark.parametrize(
    "headline", ["Editorial: Finish the audit", "  editorial: finish the audit"]
)
def test_label_is_case_insensitive(headline: str) -> None:
    assert has_editorial_label(headline)


def test_editorial_needs_a_steelman_paragraph() -> None:
    body = BODY.replace("Steelman: ", "")
    assert editorial(body=body) == [
        (
            "an editorial needs a paragraph that starts with 'Steelman:' and makes "
            "the strongest case against its view"
        )
    ]


@pytest.mark.parametrize(
    "paragraph",
    ["Steelman: the case", "**Steelman:** the case", "**Steelman**: the case"],
)
def test_steelman_spellings(paragraph: str) -> None:
    assert is_steelman(paragraph)


def test_steelman_must_open_the_paragraph() -> None:
    assert not is_steelman("A fair steelman: the case")


def test_editorial_may_cite_tier_two_but_not_lower() -> None:
    tiers = {"S-1": "tier_2_institutional", "S-2": "tier_3_secondary"}
    assert editorial(source_tiers=tiers) == [
        (
            "an editorial argues from records: S-2 is tier_3_secondary, only Tier 1 "
            "and Tier 2 sources may be cited"
        )
    ]


def test_run_all_gates_adds_the_editorial_gate_only_for_editorials() -> None:
    def names(badge: str) -> list[str]:
        gates = run_all_gates(
            headline=HEADLINE,
            body=BODY,
            source_texts=TEXTS,
            roles=ROLES,
            is_private_person=False,
            right_of_reply_logged=False,
            badge_type=badge,
            source_tiers=TIER_1,
        )
        return [gate.name for gate in gates]

    assert names("ANALYSIS")[-1] == "diversity"
    assert "editorial" not in names("ANALYSIS")
    assert names("EDITORIAL")[-1] == "editorial"


def test_records_only_editorial_passes_the_gates() -> None:
    gates = run_all_gates(
        headline=HEADLINE,
        body=BODY,
        source_texts=TEXTS,
        roles=ROLES,
        is_private_person=False,
        right_of_reply_logged=False,
        badge_type="EDITORIAL",
        source_tiers=TIER_1,
    )
    assert {gate.name: gate.issues for gate in gates if gate.issues} == {}


def test_unlabeled_editorial_fails_the_editorial_gate() -> None:
    gates = run_all_gates(
        headline="The board should finish the audit",
        body=BODY,
        source_texts=TEXTS,
        roles=ROLES,
        is_private_person=False,
        right_of_reply_logged=False,
        badge_type="EDITORIAL",
        source_tiers=TIER_1,
    )
    failed = [gate.name for gate in gates if not gate.passed]
    assert failed == ["editorial"]


# --- Source diversity -----------------------------------------------------------


def test_records_only_editorial_needs_roles_but_no_ceiling() -> None:
    cited = ["S-1", "S-2", "S-2"]
    assert (
        check_source_diversity(
            cited, ROLES, badge_type="EDITORIAL", source_tiers=TIER_1
        )
        == []
    )
    assert check_source_diversity(
        cited, {"S-1": "government_record"}, badge_type="EDITORIAL", source_tiers=TIER_1
    ) == ["no role assigned to S-2"]


def test_one_record_editorial_gets_no_outright_pass() -> None:
    assert check_source_diversity(
        ["S-1"], {}, badge_type="EDITORIAL", source_tiers=TIER_1
    ) == ["no role assigned to S-1"]


def test_editorial_citing_below_tier_one_keeps_the_ceiling() -> None:
    tiers = {"S-1": "tier_1_primary", "S-2": "tier_2_institutional"}
    issues = check_source_diversity(
        ["S-1", "S-2"], ROLES, badge_type="EDITORIAL", source_tiers=tiers
    )
    assert issues == ["role 'government_record' is 100% of citations, limit is 60%"]


def test_analysis_keeps_the_ceiling_on_records() -> None:
    issues = check_source_diversity(
        ["S-1", "S-2"], ROLES, badge_type="ANALYSIS", source_tiers=TIER_1
    )
    assert issues == ["role 'government_record' is 100% of citations, limit is 60%"]
