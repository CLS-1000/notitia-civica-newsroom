"""House style: every printed title goes in square brackets, exactly once."""

from __future__ import annotations

import pytest

from field_dossier.titles import bracket


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("Case File", "[Case File]"),
        ("  World State Brief  ", "[World State Brief]"),
        ("[Already bracketed]", "[Already bracketed]"),
        ("[SB 976] passes", "[[SB 976] passes]"),
        ("", ""),
        ("   ", ""),
    ],
)
def test_bracket(given: str, expected: str) -> None:
    assert bracket(given) == expected
