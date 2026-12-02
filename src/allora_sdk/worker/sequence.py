"""Shared account-sequence tracking for multi-worker same-wallet submits.

When several ``AlloraWorker`` instances share one wallet (MultiReputer), each
holds the submit lock for its own cycle, then releases it. The next worker
re-queries chain sequence; if the indexer has not yet seen the prior broadcast,
it reuses the just-consumed sequence and hits ``AccountSequenceMismatchError``.

``SharedAccountSequence`` keeps an in-process lower bound on the next sequence
to use. It must only be read or written while holding the shared submit lock.
"""

from __future__ import annotations


class SharedAccountSequence:
    """Next-sequence hint shared by workers on one wallet under the submit lock."""

    __slots__ = ("_next",)

    def __init__(self) -> None:
        self._next: int | None = None

    @property
    def next_sequence(self) -> int | None:
        return self._next

    def next_base(self, chain_sequence: int) -> int:
        """First sequence to use: max(chain query, local hint)."""
        if self._next is None:
            return chain_sequence
        return max(chain_sequence, self._next)

    def observe_consumed(self, sequence: int) -> None:
        """Record that ``sequence`` was consumed on chain (success / included tx)."""
        candidate = sequence + 1
        self._next = candidate if self._next is None else max(self._next, candidate)

    def reset(self) -> None:
        """Drop the local hint so the next cycle trusts the chain query only."""
        self._next = None
