"""Unit tests for SharedAccountSequence."""

from allora_sdk.worker.sequence import SharedAccountSequence


def test_next_base_uses_chain_when_empty():
    gate = SharedAccountSequence()
    assert gate.next_base(7) == 7
    assert gate.next_sequence is None


def test_observe_consumed_advances_hint():
    gate = SharedAccountSequence()
    gate.observe_consumed(7)
    assert gate.next_sequence == 8
    assert gate.next_base(5) == 8
    assert gate.next_base(9) == 9


def test_reset_clears_hint():
    gate = SharedAccountSequence()
    gate.observe_consumed(3)
    gate.reset()
    assert gate.next_sequence is None
    assert gate.next_base(3) == 3
