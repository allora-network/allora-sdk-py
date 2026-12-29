"""Pruning behaviour of TimestampOrderedSet."""

from __future__ import annotations

import time

from allora_sdk.utils import TimestampOrderedSet

DAY_SECS = 24 * 60 * 60


def _make_set(entries: dict[int, float]) -> TimestampOrderedSet:
    """Build a set from value -> timestamp."""
    result = TimestampOrderedSet()
    for value, timestamp in entries.items():
        result.add(value, timestamp=timestamp)
    return result


def test_prune_keeps_listed_values_and_removes_other_old_ones() -> None:
    nonces = _make_set({1: 10.0, 2: 20.0, 3: 30.0, 4: 100.0})

    # 99 is not in the set: keeping an unknown value must not add it.
    assert nonces.prune(50.0, keep={2, 99}) == 2

    assert list(nonces) == [(20.0, 2), (100.0, 4)]


def test_prune_without_keep_removes_every_old_value() -> None:
    nonces = _make_set({1: 10.0, 2: 20.0, 3: 100.0})
    assert nonces.prune(50.0) == 2
    assert list(nonces.values()) == [3]


def test_prune_older_than_honours_keep() -> None:
    now = time.time()
    nonces = _make_set({1: now - 2 * DAY_SECS, 2: now - 2 * DAY_SECS, 3: now})

    assert nonces.prune_older_than(DAY_SECS, keep={1}) == 1
    assert list(nonces.values()) == [1, 3]

    assert nonces.prune_older_than(DAY_SECS) == 1
    assert list(nonces.values()) == [3]
