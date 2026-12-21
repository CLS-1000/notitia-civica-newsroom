"""Sign-off signs with the listed spelling of the editor's name.

A name typed at sign-off is matched against PENFIELD_EDITORS, ignoring case and
spacing, and the listed spelling is what is stored and hashed. A name not on the
list is refused. Rows already signed are never rewritten: nothing here
updates a signed row.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import Conn
from fastapi.testclient import TestClient
from test_dossier_desk import ALL_CHECKS as DOSSIER_CHECKS
from test_dossier_desk import NOW as DOSSIER_NOW
from test_dossier_desk import make_edition
from test_phase2_workstation import (
    BASE_URL,
    BODY,
    NOW,
    SLUG,
    FakeAnthropic,
    article_row,
    drafter,
    seed,
    sign,
)

from newsroom.harlan_eternity.signoff import (
    DEFAULT_EDITORS,
    EDITORS_ENV,
    SignOffError,
    allowed_editors,
    canonical_editor,
    canonical_proof_hash,
    canonical_timestamp,
    sign_and_publish_dossier,
)
from newsroom.penfield_desk.app import create_app
from newsroom.penfield_desk.deploy import DeployConfig, Deployer
from newsroom.penfield_desk.fleet import Fleet

FULL = "Matthew James Lakamp"


@pytest.fixture
def full_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EDITORS_ENV, FULL)


# --- The list and the matching --------------------------------------------------------


def test_default_editor_is_the_full_name() -> None:
    assert DEFAULT_EDITORS == (FULL,)
    assert allowed_editors({}) == (FULL,)
    assert allowed_editors({EDITORS_ENV: " ; "}) == (FULL,)


def test_editor_list_comes_from_the_setting() -> None:
    assert allowed_editors({EDITORS_ENV: "Ada  Lovelace; Grace Hopper"}) == (
        "Ada Lovelace",
        "Grace Hopper",
    )


@pytest.mark.parametrize(
    "typed",
    [
        FULL,
        "matthew james lakamp",
        "  MATTHEW   James  Lakamp ",
        "Matthew\tJames Lakamp",
    ],
)
def test_case_and_spacing_resolve_to_the_listed_spelling(typed: str) -> None:
    assert canonical_editor(typed, [FULL]) == FULL


@pytest.mark.parametrize("typed", ["matthew lakamp", "Matt Lakamp", "", "   "])
def test_partial_other_or_blank_names_do_not_match(typed: str) -> None:
    assert canonical_editor(typed, [FULL]) is None


# --- Article sign-off -----------------------------------------------------------------


def test_lowercase_typing_signs_and_hashes_the_full_name(
    db: Conn, full_name: None
) -> None:
    seed(db)
    result = sign(db, editor_name="matthew james lakamp")
    assert result["editor_name"] == FULL
    expected = canonical_proof_hash(
        BODY, ["S-1", "S-2"], FULL, canonical_timestamp(NOW)
    )
    assert result["editorial_proof_hash"] == expected
    row = db.execute(
        "SELECT editor_name, editorial_proof_hash FROM articles WHERE slug = %s",
        (SLUG,),
    ).fetchone()
    assert row == (FULL, expected)


def test_a_name_not_on_the_list_is_refused_and_nothing_changes(
    db: Conn, full_name: None
) -> None:
    seed(db)
    with pytest.raises(SignOffError, match="not a desk editor") as refused:
        sign(db, editor_name="matthew lakamp")
    assert any(FULL in issue for issue in refused.value.issues)
    assert article_row(db) == ("drafting", "rule_based", False, None)


def test_blank_name_is_still_required(db: Conn, full_name: None) -> None:
    seed(db)
    with pytest.raises(SignOffError, match="editor name is required"):
        sign(db, editor_name="  ")


# --- Dossier sign-off -----------------------------------------------------------------


def test_dossier_sign_off_uses_the_listed_spelling(
    db: Conn, tmp_path: Path, full_name: None
) -> None:
    dossier_dir = make_edition(tmp_path)
    result = sign_and_publish_dossier(
        "geology_mining",
        "MATTHEW james   lakamp",
        DOSSIER_CHECKS,
        dossier_dir=dossier_dir,
        conn=db,
        clock=lambda: DOSSIER_NOW,
    )
    assert result["editor_name"] == FULL
    row = db.execute(
        "SELECT editor_name FROM field_dossier_editions WHERE dossier_id = %s",
        (result["dossier_id"],),
    ).fetchone()
    assert row == (FULL,)


def test_dossier_sign_off_refuses_an_unlisted_name(
    db: Conn, tmp_path: Path, full_name: None
) -> None:
    dossier_dir = make_edition(tmp_path)
    with pytest.raises(SignOffError, match="not a desk editor"):
        sign_and_publish_dossier(
            "geology_mining",
            "matthew lakamp",
            DOSSIER_CHECKS,
            dossier_dir=dossier_dir,
            conn=db,
            clock=lambda: DOSSIER_NOW,
        )
    count = db.execute("SELECT count(*) FROM field_dossier_editions").fetchone()
    assert count == (0,)


# --- The forms start with the full name -----------------------------------------------


def test_sign_off_form_is_prefilled_with_the_full_name(
    ledger_dsn: str, db: Conn, tmp_path: Path, full_name: None
) -> None:
    seed(db)
    app = create_app(
        ledger_dsn,
        lambda: drafter(FakeAnthropic()),
        fleet=Fleet(ledger_dsn, tmp_path / "runs.jsonl", env={}),
        deployer=Deployer(DeployConfig(dsn=ledger_dsn), spawn=lambda work: work()),
        archive_root=tmp_path,
    )
    with TestClient(app, base_url=BASE_URL) as client:
        html = client.get(f"/?article={SLUG}").text
    assert f'name="editor_name" value="{FULL}" autocomplete="off"' in html
