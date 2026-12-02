"""Unit tests for SharedAccountSequence and TxManager integration."""

from __future__ import annotations

import hashlib
from unittest.mock import AsyncMock, Mock

import pytest
from cosmpy.aerial.wallet import LocalWallet
from cosmpy.crypto.keypairs import PrivateKey

from allora_sdk.rpc_client.config import AlloraNetworkConfig
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import MsgSend
from allora_sdk.rpc_client.sequence import SharedAccountSequence
from allora_sdk.rpc_client.tx_manager import TxManager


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


def _signing_manager(shared: SharedAccountSequence | None = None) -> TxManager:
    config = AlloraNetworkConfig.testnet()
    config.use_dynamic_gas_price = False
    config.congestion_aware_fees = False
    auth_client = Mock()
    # Indexer lag: always report sequence 10.
    auth_client.account_info = AsyncMock(
        return_value=Mock(info=Mock(sequence=10, account_number=1))
    )
    return TxManager(
        wallet=LocalWallet(PrivateKey(), prefix="allo"),
        tx_client=Mock(),
        auth_client=auth_client,
        bank_client=Mock(),
        feemarket_client=Mock(),
        config=config,
        shared_sequence=shared,
    )


def _msgs():
    return [MsgSend(from_address="allo1sender", to_address="allo1receiver")]


@pytest.mark.asyncio
async def test_build_and_broadcast_uses_shared_hint_over_stale_chain():
    shared = SharedAccountSequence()
    shared.observe_consumed(10)  # next must be >= 11
    manager = _signing_manager(shared)
    # asyncio.TimeoutError path returns hash of sent bytes + resolved seq
    import asyncio

    manager.tx_client.broadcast_tx = AsyncMock(side_effect=asyncio.TimeoutError())

    tx_hash, _, _, seq = await manager._build_and_broadcast(
        type_url="/cosmos.bank.v1beta1.MsgSend",
        msgs=_msgs(),
        gas_limit=200000,
        fee_multiplier=1.0,
        gas_multiplier=1.0,
        account_seq=None,
    )

    assert seq == 11
    sent = manager.tx_client.broadcast_tx.call_args.args[0].tx_bytes
    assert tx_hash == hashlib.sha256(sent).hexdigest().upper()


@pytest.mark.asyncio
async def test_note_sequence_consumed_advances_shared_hint():
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    manager._note_sequence_consumed(10)
    assert shared.next_sequence == 11
    assert shared.next_base(10) == 11
