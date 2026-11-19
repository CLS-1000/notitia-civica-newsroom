"""The three reasons a group of records can become a story candidate.

Each trigger is a plain, deterministic test over numbers already computed from
records. None of them judges whether anything is wrong; they only say that a
measurement is worth an editor's look.

- change: a value moved past a threshold against its baseline.
- pattern: at least N records share a cause or an actor.
- comparison: a ranking or share across a complete dataset.
"""

from __future__ import annotations

from collections.abc import Hashable, Mapping, Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Change:
    current: float
    baseline: float
    delta: float
    relative: float | None
    fired: bool


def change(
    current: float,
    baseline: float,
    *,
    min_relative: float | None = None,
    min_absolute: float | None = None,
) -> Change:
    """Fire when current moved from baseline by at least either threshold.

    relative is the move as a share of baseline, None when baseline is zero.
    """
    if min_relative is None and min_absolute is None:
        raise ValueError("change needs a relative or an absolute threshold")
    delta = current - baseline
    relative = delta / baseline if baseline else None
    fired = (min_absolute is not None and abs(delta) >= min_absolute) or (
        min_relative is not None
        and relative is not None
        and abs(relative) >= min_relative
    )
    return Change(current, baseline, delta, relative, fired)


def pattern[K: Hashable, R](
    groups: Mapping[K, Sequence[R]], min_records: int
) -> dict[K, Sequence[R]]:
    """The groups that hold at least min_records records, largest first."""
    if min_records < 2:
        raise ValueError("a pattern needs at least two records")
    kept = {key: items for key, items in groups.items() if len(items) >= min_records}
    return dict(sorted(kept.items(), key=lambda item: (-len(item[1]), str(item[0]))))


@dataclass(frozen=True, slots=True)
class Ranked[K: Hashable]:
    rank: int
    key: K
    value: float
    share: float


def comparison[K: Hashable](
    values: Mapping[K, float], *, top: int | None = None
) -> tuple[list[Ranked[K]], float]:
    """Rank every key by value, with its share of the total across all keys.

    Ties keep a stable order by key, and share an ordinal rank by position, so
    a reader can see a tie in the values themselves.
    """
    total = float(sum(values.values()))
    ordered = sorted(values.items(), key=lambda item: (-item[1], str(item[0])))
    ranked = [
        Ranked(index, key, float(value), (value / total) if total else 0.0)
        for index, (key, value) in enumerate(ordered, start=1)
    ]
    return (ranked[:top] if top is not None else ranked), total
