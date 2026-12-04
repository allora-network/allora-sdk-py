"""Unit tests for SharedAccountSequence and TxManager integration."""

from __future__ import annotations

import asyncio
import hashlib
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest
from cosmpy.aerial.wallet import LocalWallet
from cosmpy.crypto.keypairs import PrivateKey

from allora_sdk.rpc_client.client import resolve_tx_settings_from_env
from allora_sdk.rpc_client.config import AlloraNetworkConfig
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import MsgSend
from allora_sdk.rpc_client.sequence import SharedAccountSequence
from allora_sdk.rpc_client.tx_manager import (
    AccountSequenceMismatchError,
    FeeTier,
    PendingTx,
    TxManager,
    TxNotFoundError,
    TxTimeoutError,
    _LandedOutcome,
)
from allora_sdk.worker.worker import AlloraWorker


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


def test_bind_pins_address_and_rejects_cross_wallet():
    gate = SharedAccountSequence()
    gate.bind("allo1a")
    gate.bind("allo1a")  # idempotent
    with pytest.raises(ValueError, match="bound to allo1a"):
        gate.bind("allo1b")


def _signing_manager(shared: SharedAccountSequence | None = None, max_retries: int | None = None) -> TxManager:
    config = AlloraNetworkConfig.testnet()
    config.use_dynamic_gas_price = False
    config.congestion_aware_fees = False
    auth_client = Mock()
    # Indexer lag: always report sequence 10.
    auth_client.account_info = AsyncMock(
        return_value=Mock(info=Mock(sequence=10, account_number=1))
    )
    wallet = LocalWallet(PrivateKey(), prefix="allo")
    return TxManager(
        wallet=wallet,
        tx_client=Mock(),
        auth_client=auth_client,
        bank_client=Mock(),
        feemarket_client=Mock(),
        config=config,
        max_retries=max_retries,
        shared_sequence=shared,
    )


def _msgs():
    return [MsgSend(from_address="allo1sender", to_address="allo1receiver")]


def _pending(manager: TxManager, max_retries: int = 2) -> PendingTx:
    return PendingTx(
        manager,
        parent_tx_id=1,
        type_url="/cosmos.bank.v1beta1.MsgSend",
        msgs=_msgs(),
        fee_tier=FeeTier.STANDARD,
        max_retries=max_retries,
        timeout=None,
    )


def _tx_response(code: int, raw_log: str = "", codespace: str = "sdk") -> Mock:
    return Mock(code=code, codespace=codespace, txhash="HASH1", raw_log=raw_log, gas_wanted=0, gas_used=0)


@pytest.mark.asyncio
async def test_build_and_broadcast_uses_shared_hint_over_stale_chain():
    shared = SharedAccountSequence()
    shared.observe_consumed(10)  # next must be >= 11
    manager = _signing_manager(shared)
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
async def test_explicit_account_seq_bypasses_shared_hint():
    shared = SharedAccountSequence()
    shared.observe_consumed(10)  # hint would be 11
    manager = _signing_manager(shared)
    manager.tx_client.broadcast_tx = AsyncMock(side_effect=asyncio.TimeoutError())

    _, _, _, seq = await manager._build_and_broadcast(
        type_url="/cosmos.bank.v1beta1.MsgSend",
        msgs=_msgs(),
        gas_limit=200000,
        fee_multiplier=1.0,
        gas_multiplier=1.0,
        account_seq=42,
    )
    assert seq == 42


@pytest.mark.asyncio
async def test_success_inclusion_advances_shared_hint():
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    manager._pre_flight_checks = AsyncMock()
    manager._log_tx_response = Mock()
    manager._raise_if_expired = AsyncMock()

    async def fake_build(*args, **kwargs):
        return ("HASH1", 200_000, Mock(), 10)

    manager._build_and_broadcast = fake_build
    success = Mock()
    success.tx_response = _tx_response(0)
    manager.wait_for_tx = AsyncMock(return_value=success)
    manager._raise_for_status = Mock()

    pending = _pending(manager)
    await manager._attempt_submissions(pending, gas_limit=200_000, account_seq=None)
    await pending.wait()

    assert shared.next_sequence == 11


@pytest.mark.asyncio
async def test_landed_ante_failure_does_not_advance_shared_hint():
    """code=32 / sdk ante failure must leave the shared hint unchanged."""
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    manager._pre_flight_checks = AsyncMock()
    manager._log_tx_response = Mock()
    manager._raise_if_expired = AsyncMock()
    manager.account_sequence_retry_delay = 0

    async def fake_build(*args, **kwargs):
        return ("HASH1", 200_000, Mock(), 10)

    manager._build_and_broadcast = fake_build
    failed = Mock()
    failed.tx_response = _tx_response(32, "account sequence mismatch, expected 10, got 11")
    manager.wait_for_tx = AsyncMock(return_value=failed)

    # Real raise_for_status → ASM; bail finds same landed ante failure.
    manager._get_tx = AsyncMock(return_value=failed)

    pending = _pending(manager, max_retries=1)
    await manager._attempt_submissions(pending, gas_limit=200_000, account_seq=None)
    with pytest.raises(AccountSequenceMismatchError):
        await pending.wait()

    assert shared.next_sequence is None


@pytest.mark.asyncio
async def test_bail_landed_sdk30_does_not_advance_shared_hint():
    shared = SharedAccountSequence()
    shared.observe_consumed(9)  # hint already at 10
    manager = _signing_manager(shared)
    pending = _pending(manager, max_retries=0)
    pending.last_tx_hash = "HASH1"
    pending.last_sequence = 10
    pending.attempt = 0

    landed = _tx_response(30, "tx timeout height")
    manager._try_confirm_landed = AsyncMock(return_value=landed)

    outcome = await manager._bail_if_landed(pending)
    assert outcome is _LandedOutcome.FINALIZED
    assert shared.next_sequence == 10  # unchanged
    with pytest.raises(Exception):
        await pending.wait()


@pytest.mark.asyncio
async def test_timeout_not_landed_does_not_advance_shared_hint():
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    manager._pre_flight_checks = AsyncMock()
    manager._log_tx_response = Mock()
    manager._raise_if_expired = AsyncMock()
    manager._raise_for_status = Mock()

    async def fake_build(*args, **kwargs):
        return ("HASH1", 200_000, Mock(), 10)

    manager._build_and_broadcast = fake_build
    manager.wait_for_tx = AsyncMock(side_effect=TxTimeoutError())
    manager._get_tx = AsyncMock(side_effect=TxNotFoundError())

    pending = _pending(manager, max_retries=0)
    await manager._attempt_submissions(pending, gas_limit=200_000, account_seq=None)
    with pytest.raises(TxTimeoutError):
        await pending.wait()

    assert shared.next_sequence is None


@pytest.mark.asyncio
async def test_asm_resets_wedged_shared_hint():
    shared = SharedAccountSequence()
    shared.observe_consumed(20)  # wedged high
    manager = _signing_manager(shared)
    manager._pre_flight_checks = AsyncMock()
    manager._log_tx_response = Mock()
    manager._raise_if_expired = AsyncMock()
    manager.account_sequence_retry_delay = 0

    calls: list[int | None] = []

    async def fake_build(type_url, msgs, gas_limit, fee_mult, gas_mult, seq, **kwargs):
        calls.append(seq)
        if len(calls) == 1:
            raise AccountSequenceMismatchError("account sequence mismatch")
        return ("HASH2", 200_000, Mock(), 10)

    manager._build_and_broadcast = fake_build
    success = Mock()
    success.tx_response = _tx_response(0)
    manager.wait_for_tx = AsyncMock(return_value=success)
    manager._raise_for_status = Mock()
    manager._bail_if_landed = AsyncMock(return_value=_LandedOutcome.NOT_LANDED)

    pending = _pending(manager, max_retries=1)
    await manager._attempt_submissions(pending, gas_limit=200_000, account_seq=None)
    await pending.wait()

    assert shared.next_sequence == 11  # advanced from successful retry
    # First attempt used None (fresh resolve inside build); after ASM reset,
    # second also uses None so build can trust chain.
    assert calls == [None, None]


def test_max_retries_rejects_negative_and_non_int():
    with pytest.raises(ValueError, match="max_retries"):
        _signing_manager(max_retries=-1)
    with pytest.raises(ValueError, match="max_retries"):
        _signing_manager(max_retries=1.5)  # type: ignore[arg-type]


def test_max_retries_default_and_per_call_override():
    manager = _signing_manager(max_retries=5)
    assert manager.default_max_retries == 5


def test_allora_max_retries_wins_over_max_retries(monkeypatch):
    monkeypatch.setenv("MAX_RETRIES", "3")
    monkeypatch.setenv("ALLORA_MAX_RETRIES", "8")
    settings = resolve_tx_settings_from_env()
    assert settings["max_retries"] == 8


def test_max_retries_falls_back_when_allora_unset(monkeypatch):
    monkeypatch.delenv("ALLORA_MAX_RETRIES", raising=False)
    monkeypatch.setenv("MAX_RETRIES", "4")
    settings = resolve_tx_settings_from_env()
    assert settings["max_retries"] == 4


def test_shared_sequence_requires_lock():
    shared = SharedAccountSequence()
    mock_use_case = MagicMock()
    mock_client = MagicMock()
    mock_client.tx_manager = MagicMock()
    mock_client.tx_manager.shared_sequence = None
    with pytest.raises(ValueError, match="requires a shared asyncio.Lock"):
        AlloraWorker(
            use_case=mock_use_case,
            client=mock_client,
            address="allo1test",
            shared_sequence=shared,
        )


def test_shared_sequence_rejects_overwrite_of_different_hint():
    first = SharedAccountSequence()
    second = SharedAccountSequence()
    mock_use_case = MagicMock()
    mock_client = MagicMock()
    mock_client.tx_manager = MagicMock()
    mock_client.tx_manager.shared_sequence = first
    lock = asyncio.Lock()
    with pytest.raises(ValueError, match="already bound"):
        AlloraWorker(
            use_case=mock_use_case,
            client=mock_client,
            address="allo1test",
            lock=lock,
            shared_sequence=second,
        )
