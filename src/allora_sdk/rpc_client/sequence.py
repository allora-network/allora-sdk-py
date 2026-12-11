"""Shared account-sequence tracking for multi-client same-wallet submits.

When several ``TxManager`` instances share one wallet (e.g. MultiReputer), each
holds the submit lock for its own cycle, then releases it. The next manager
re-queries chain sequence; if the indexer has not yet seen the prior broadcast,
it reuses the just-consumed sequence and hits ``AccountSequenceMismatchError``.

``SharedAccountSequence`` keeps an in-process lower bound on the next sequence
to use. Cosmos account sequences must be exact consecutive integers, so the
hint is ``max(chain, last_consumed + 1)``.

Contract:
- Only read or write while holding the shared submit lock.
- Advance only on positive evidence of consumption: code 0, or a landed failure
  that carries the signer ``tx.acc_seq`` ante event (ante passed; deliver failed).
  Ante failures discard IncrementSequenceDecorator writes and must not raise the
  hint — response codes alone cannot tell those apart from msg failures.
- Bind to one wallet address at attach time; do not share across wallets.
- Do not clear the hint on ASM: a correctly advanced hint is a lower bound, and
  resetting it undoes the lagging-indexer benefit.
"""

from __future__ import annotations


class SharedAccountSequence:
    """Next-sequence hint shared by TxManagers on one wallet under the submit lock."""

    __slots__ = ("_next", "_address")

    def __init__(self) -> None:
        self._next: int | None = None
        self._address: str | None = None

    @property
    def next_sequence(self) -> int | None:
        return self._next

    @property
    def address(self) -> str | None:
        return self._address

    def bind(self, address: str) -> None:
        """Pin this hint to a wallet address; refuse cross-wallet reuse."""
        if self._address is None:
            self._address = address
            return
        if self._address != address:
            raise ValueError(
                f"SharedAccountSequence is bound to {self._address}, cannot use with {address}"
            )

    def next_base(self, chain_sequence: int) -> int:
        """First sequence to use: max(chain query, local hint)."""
        if self._next is None:
            return chain_sequence
        return max(chain_sequence, self._next)

    def observe_consumed(self, sequence: int) -> None:
        """Record that ``sequence`` was consumed on chain."""
        candidate = sequence + 1
        self._next = candidate if self._next is None else max(self._next, candidate)

    def reset(self) -> None:
        """Drop the local hint so the next cycle trusts the chain query only."""
        self._next = None
