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
    OutOfGasError,
    PendingTx,
    TxError,
    TxExpiredError,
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


def _tx_response(
    code: int,
    raw_log: str = "",
    codespace: str = "sdk",
    *,
    events: list | None = None,
) -> Mock:
    return Mock(
        code=code,
        codespace=codespace,
        txhash="HASH1",
        raw_log=raw_log,
        gas_wanted=0,
        gas_used=0,
        events=events or [],
        logs=[],
    )


def _acc_seq_events(address: str, sequence: int) -> list:
    return [
        Mock(
            type="tx",
            attributes=[Mock(key="acc_seq", value=f"{address}/{sequence}")],
        )
    ]


def _acc_seq_events_bytes(address: str, sequence: int) -> list:
    """Real GetTx wire shape: EventAttribute key/value are proto bytes."""
    from cosmpy.protos.tendermint.abci.types_pb2 import Event, EventAttribute

    return [
        Event(
            type="tx",
            attributes=[
                EventAttribute(
                    key=b"acc_seq",
                    value=f"{address}/{sequence}".encode(),
                )
            ],
        )
    ]


def _seq_from_tx_bytes(tx_bytes: bytes) -> int:
    from cosmpy.protos.cosmos.tx.v1beta1.tx_pb2 import AuthInfo, TxRaw

    raw = TxRaw()
    raw.ParseFromString(tx_bytes)
    auth_info = AuthInfo()
    auth_info.ParseFromString(raw.auth_info_bytes)
    return int(auth_info.signer_infos[0].sequence)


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
    with pytest.raises(TxExpiredError):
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
async def test_asm_keeps_hint_so_stale_query_still_uses_it():
    """After a successful code-0 submit, an ASM from a lagging query must not
    clear the hint — the next *real* build should still sign above the stale chain."""
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    manager._pre_flight_checks = AsyncMock()
    manager._log_tx_response = Mock()
    manager._raise_if_expired = AsyncMock()
    manager.account_sequence_retry_delay = 0

    # Seed via a real code-0 note so the hint is a legitimate lower bound.
    manager._note_sequence_if_consumed(_tx_response(0), 10)
    assert shared.next_sequence == 11

    signed_seqs: list[int] = []

    async def broadcast_side_effect(req):
        signed_seqs.append(_seq_from_tx_bytes(req.tx_bytes))
        if len(signed_seqs) == 1:
            return Mock(
                tx_response=Mock(
                    txhash="",
                    code=32,
                    raw_log="account sequence mismatch",
                    codespace="sdk",
                )
            )
        return Mock(
            tx_response=Mock(txhash="HASH2", code=0, raw_log="", codespace="")
        )

    manager.tx_client.broadcast_tx = AsyncMock(side_effect=broadcast_side_effect)
    success = Mock()
    success.tx_response = _tx_response(0)
    manager.wait_for_tx = AsyncMock(return_value=success)
    manager._raise_for_status = Mock()

    pending = _pending(manager, max_retries=1)
    await manager._attempt_submissions(pending, gas_limit=200_000, account_seq=None)
    await pending.wait()

    assert shared.next_sequence == 12
    # Both real builds signed the hint (11), not the stale chain query (10).
    assert signed_seqs == [11, 11]


@pytest.mark.asyncio
async def test_landed_post_ante_oog_with_acc_seq_advances_shared_hint():
    """Msg-execution OOG after ante carries acc_seq; the shared hint must advance."""
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    addr = str(manager.wallet.address())
    pending = _pending(manager, max_retries=0)
    pending.last_tx_hash = "HASH1"
    pending.last_sequence = 10
    pending.attempt = 0

    landed = _tx_response(
        11,
        "out of gas in location: WriteFlat; gasWanted: 1",
        codespace="sdk",
        events=_acc_seq_events(addr, 10),
    )
    manager._try_confirm_landed = AsyncMock(return_value=landed)

    outcome = await manager._bail_if_landed(pending)
    assert outcome is _LandedOutcome.FINALIZED
    assert isinstance(manager._exception_from_tx_response(landed), OutOfGasError)
    assert shared.next_sequence == 11
    with pytest.raises(OutOfGasError):
        await pending.wait()


@pytest.mark.asyncio
async def test_landed_sdk5_without_acc_seq_does_not_advance_shared_hint():
    """Ante fee-escrow insufficient funds can land without consuming the sequence."""
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    pending = _pending(manager, max_retries=0)
    pending.last_tx_hash = "HASH1"
    pending.last_sequence = 10
    pending.attempt = 0

    landed = _tx_response(5, "insufficient funds", codespace="sdk", events=[])
    manager._try_confirm_landed = AsyncMock(return_value=landed)

    outcome = await manager._bail_if_landed(pending)
    assert outcome is _LandedOutcome.FINALIZED
    assert shared.next_sequence is None
    with pytest.raises(TxError):
        await pending.wait()


@pytest.mark.asyncio
async def test_landed_sdk5_with_acc_seq_advances_shared_hint():
    """Msg-execution insufficient funds after ante still consumed the sequence."""
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    addr = str(manager.wallet.address())
    pending = _pending(manager, max_retries=0)
    pending.last_tx_hash = "HASH1"
    pending.last_sequence = 10
    pending.attempt = 0

    landed = _tx_response(
        5,
        "insufficient funds",
        codespace="sdk",
        events=_acc_seq_events(addr, 10),
    )
    manager._try_confirm_landed = AsyncMock(return_value=landed)

    outcome = await manager._bail_if_landed(pending)
    assert outcome is _LandedOutcome.FINALIZED
    assert shared.next_sequence == 11
    with pytest.raises(TxError):
        await pending.wait()


@pytest.mark.asyncio
async def test_note_sequence_rejects_cross_wallet_hint():
    """observe path must refuse a hint already bound to another wallet."""
    shared = SharedAccountSequence()
    # Pre-bind to this manager's wallet so observe does not cross-wallet.
    manager = _signing_manager(shared)
    assert shared.address == str(manager.wallet.address())

    other = SharedAccountSequence()
    other.bind("allo1other")
    foreign = _signing_manager(None)
    foreign.shared_sequence = other
    with pytest.raises(ValueError, match="bound to allo1other"):
        foreign._note_sequence_if_consumed(_tx_response(0), 5)


@pytest.mark.asyncio
async def test_explicit_seq_success_still_binds_and_advances_hint():
    """Code-0 inclusion advances the hint even when build bypassed it."""
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    manager._pre_flight_checks = AsyncMock()
    manager._log_tx_response = Mock()
    manager._raise_if_expired = AsyncMock()

    async def fake_build(*args, **kwargs):
        return ("HASH1", 200_000, Mock(), 42)

    manager._build_and_broadcast = fake_build
    success = Mock()
    success.tx_response = _tx_response(0)
    manager.wait_for_tx = AsyncMock(return_value=success)
    manager._raise_for_status = Mock()

    pending = _pending(manager)
    await manager._attempt_submissions(pending, gas_limit=200_000, account_seq=42)
    await pending.wait()

    assert shared.address == str(manager.wallet.address())
    assert shared.next_sequence == 43


def test_max_retries_rejects_negative_and_non_int():
    with pytest.raises(ValueError, match="max_retries"):
        _signing_manager(max_retries=-1)
    with pytest.raises(ValueError, match="max_retries"):
        _signing_manager(max_retries=1.5)  # type: ignore[arg-type]


def test_max_retries_constructor_default():
    manager = _signing_manager(max_retries=5)
    assert manager.default_max_retries == 5


@pytest.mark.asyncio
async def test_submit_transaction_per_call_max_retries_overrides_default():
    manager = _signing_manager(max_retries=5)
    manager._attempt_submissions = AsyncMock()
    pending = await manager.submit_transaction(
        type_url="/cosmos.bank.v1beta1.MsgSend",
        msgs=_msgs(),
        max_retries=1,
    )
    assert pending.max_retries == 1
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
    mock_client.tx_manager.wallet.address.return_value = "allo1test"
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
    mock_client.tx_manager.wallet.address.return_value = "allo1test"
    lock = asyncio.Lock()
    with pytest.raises(ValueError, match="already bound"):
        AlloraWorker(
            use_case=mock_use_case,
            client=mock_client,
            address="allo1test",
            lock=lock,
            shared_sequence=second,
        )


def test_shared_sequence_binds_signer_not_caller_address():
    shared = SharedAccountSequence()
    mock_use_case = MagicMock()
    mock_client = MagicMock()
    mock_client.tx_manager = MagicMock()
    mock_client.tx_manager.shared_sequence = None
    mock_client.tx_manager.wallet.address.return_value = "allo1signer"
    lock = asyncio.Lock()
    AlloraWorker(
        use_case=mock_use_case,
        client=mock_client,
        address="allo1mismatched",
        lock=lock,
        shared_sequence=shared,
    )
    assert shared.address == "allo1signer"
    assert mock_client.tx_manager.shared_sequence is shared


async def _await_autostake_tasks(worker: AlloraWorker) -> None:
    tasks = list(worker._autostake_tasks)
    if tasks:
        # Propagate unexpected task failures so these tests catch crashes.
        await asyncio.gather(*tasks)


@pytest.mark.asyncio
async def test_autostake_callback_holds_submit_lock():
    """Rewards-settled autostake must serialize under the same submit lock."""
    lock = asyncio.Lock()
    shared = SharedAccountSequence()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_handle(event, block_height=None):
        entered.set()
        await release.wait()

    mock_use_case = MagicMock()
    mock_use_case.autostake = object()
    mock_use_case.handle_rewards_settled = slow_handle
    mock_client = MagicMock()
    mock_client.tx_manager = MagicMock()
    mock_client.tx_manager.shared_sequence = None
    mock_client.tx_manager.wallet.address.return_value = "allo1test"

    worker = AlloraWorker(
        use_case=mock_use_case,
        client=mock_client,
        address="allo1test",
        topic_id=69,
        lock=lock,
        shared_sequence=shared,
    )

    event = MagicMock()
    event.topic_id = 69
    event.addresses = ["allo1test"]
    event.rewards = ["1000000"]

    # Handler returns after scheduling; lock work runs on a detached task.
    await worker._handle_rewards_settled(event, 1)
    await entered.wait()
    assert lock.locked()

    # A payload submit must wait until autostake releases the lock.
    submit_started = asyncio.Event()
    submit_got_lock = asyncio.Event()

    async def try_submit():
        submit_started.set()
        async with worker._submit_lock:
            submit_got_lock.set()

    waiter = asyncio.create_task(try_submit())
    await submit_started.wait()
    await asyncio.sleep(0.05)
    assert not submit_got_lock.is_set()

    release.set()
    await _await_autostake_tasks(worker)
    await waiter
    assert submit_got_lock.is_set()


@pytest.mark.asyncio
async def test_landed_bytes_acc_seq_advances_shared_hint():
    """Cosmpy GetTx events carry bytes key/value; decode must still match."""
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    addr = str(manager.wallet.address())
    pending = _pending(manager, max_retries=0)
    pending.last_tx_hash = "HASH1"
    pending.last_sequence = 10
    pending.attempt = 0

    landed = _tx_response(
        11,
        "out of gas",
        codespace="sdk",
        events=_acc_seq_events_bytes(addr, 10),
    )
    manager._try_confirm_landed = AsyncMock(return_value=landed)

    outcome = await manager._bail_if_landed(pending)
    assert outcome is _LandedOutcome.FINALIZED
    assert shared.next_sequence == 11
    with pytest.raises(OutOfGasError):
        await pending.wait()


@pytest.mark.asyncio
async def test_landed_acc_seq_for_other_address_does_not_advance():
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    pending = _pending(manager, max_retries=0)
    pending.last_tx_hash = "HASH1"
    pending.last_sequence = 10
    pending.attempt = 0

    landed = _tx_response(
        11,
        "out of gas",
        codespace="sdk",
        events=_acc_seq_events_bytes("allo1other", 10),
    )
    manager._try_confirm_landed = AsyncMock(return_value=landed)

    outcome = await manager._bail_if_landed(pending)
    assert outcome is _LandedOutcome.FINALIZED
    assert shared.next_sequence is None
    with pytest.raises(OutOfGasError):
        await pending.wait()


@pytest.mark.asyncio
async def test_landed_acc_seq_for_different_sequence_does_not_advance():
    shared = SharedAccountSequence()
    manager = _signing_manager(shared)
    addr = str(manager.wallet.address())
    pending = _pending(manager, max_retries=0)
    pending.last_tx_hash = "HASH1"
    pending.last_sequence = 10
    pending.attempt = 0

    landed = _tx_response(
        11,
        "out of gas",
        codespace="sdk",
        events=_acc_seq_events_bytes(addr, 99),
    )
    manager._try_confirm_landed = AsyncMock(return_value=landed)

    outcome = await manager._bail_if_landed(pending)
    assert outcome is _LandedOutcome.FINALIZED
    assert shared.next_sequence is None
    with pytest.raises(OutOfGasError):
        await pending.wait()


def _autostake_worker(**kwargs):
    mock_use_case = MagicMock()
    mock_use_case.autostake = object()
    mock_client = MagicMock()
    mock_client.tx_manager = MagicMock()
    mock_client.tx_manager.shared_sequence = None
    mock_client.tx_manager.wallet.address.return_value = "allo1test"
    defaults = dict(
        use_case=mock_use_case,
        client=mock_client,
        address="allo1test",
        topic_id=69,
    )
    defaults.update(kwargs)
    worker = AlloraWorker(**defaults)
    return worker, mock_use_case


def _rewards_event(*, topic_id=69, addresses=None, rewards=None):
    event = MagicMock()
    event.topic_id = topic_id
    event.addresses = addresses if addresses is not None else ["allo1test"]
    event.rewards = rewards if rewards is not None else ["1000000"]
    return event


@pytest.mark.asyncio
async def test_autostake_without_external_lock_skips_lock():
    worker, use_case = _autostake_worker()
    use_case.handle_rewards_settled = AsyncMock()
    # Poison the private lock: if the handler took it, this would hang / fail.
    await worker._submit_lock.acquire()
    try:
        await asyncio.wait_for(
            worker._handle_rewards_settled(_rewards_event(), 1),
            timeout=1.0,
        )
    finally:
        worker._submit_lock.release()
    use_case.handle_rewards_settled.assert_awaited_once()


@pytest.mark.asyncio
async def test_autostake_with_shared_lock_but_no_shared_sequence_still_locks():
    """Same-wallet workers that share only the lock must still serialize autostake."""
    lock = asyncio.Lock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_handle(event, block_height=None):
        entered.set()
        await release.wait()

    worker, use_case = _autostake_worker(lock=lock)
    use_case.handle_rewards_settled = slow_handle

    await worker._handle_rewards_settled(_rewards_event(), 1)
    await entered.wait()
    assert lock.locked()
    release.set()
    await _await_autostake_tasks(worker)
    assert not lock.locked()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "event",
    [
        pytest.param(_rewards_event(topic_id=70), id="topic_mismatch"),
        pytest.param(_rewards_event(addresses=["allo1other"]), id="missing_address"),
        pytest.param(_rewards_event(rewards=["0"]), id="zero_reward"),
    ],
)
async def test_autostake_pre_lock_filters_return_early(event):
    lock = asyncio.Lock()
    shared = SharedAccountSequence()
    worker, use_case = _autostake_worker(lock=lock, shared_sequence=shared)
    use_case.handle_rewards_settled = AsyncMock()

    await worker._handle_rewards_settled(event, 1)
    await _await_autostake_tasks(worker)
    use_case.handle_rewards_settled.assert_not_awaited()
    assert not lock.locked()
    assert not worker._autostake_tasks


@pytest.mark.asyncio
async def test_autostake_hold_timeout_is_swallowed_and_releases_lock(caplog):
    lock = asyncio.Lock()
    shared = SharedAccountSequence()

    async def slow_handle(event, block_height=None):
        await asyncio.sleep(1.0)

    worker, use_case = _autostake_worker(
        lock=lock,
        shared_sequence=shared,
        submit_hold_timeout_secs=0.05,
    )
    use_case.handle_rewards_settled = slow_handle

    with caplog.at_level("ERROR"):
        await worker._handle_rewards_settled(_rewards_event(), 1)
        await _await_autostake_tasks(worker)

    assert not lock.locked()
    assert any("Autostake" in r.message and "abandoned" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_autostake_inner_timeout_error_still_propagates():
    lock = asyncio.Lock()
    shared = SharedAccountSequence()

    async def boom(event, block_height=None):
        raise asyncio.TimeoutError("grpc deadline")

    worker, use_case = _autostake_worker(
        lock=lock,
        shared_sequence=shared,
        submit_hold_timeout_secs=30.0,
    )
    use_case.handle_rewards_settled = boom

    with pytest.raises(asyncio.TimeoutError, match="grpc deadline"):
        await worker._autostake_under_submit_lock(_rewards_event(), 1)
    assert not lock.locked()


@pytest.mark.asyncio
async def test_autostake_handler_returns_before_lock_work_finishes():
    """Websocket gather must not wait on the submit lock."""
    lock = asyncio.Lock()
    entered = asyncio.Event()
    release = asyncio.Event()

    async def slow_handle(event, block_height=None):
        entered.set()
        await release.wait()

    worker, use_case = _autostake_worker(lock=lock)
    use_case.handle_rewards_settled = slow_handle

    await asyncio.wait_for(worker._handle_rewards_settled(_rewards_event(), 1), timeout=0.5)
    await entered.wait()
    assert lock.locked()
    release.set()
    await _await_autostake_tasks(worker)


@pytest.mark.asyncio
async def test_cleanup_cancels_in_flight_autostake_and_releases_lock():
    """Detached autostake must not outlive worker shutdown while holding the lock."""
    import types as _types

    lock = asyncio.Lock()
    entered = asyncio.Event()
    cancelled = []

    async def hanging_handle(event, block_height=None):
        entered.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    worker, use_case = _autostake_worker(lock=lock)
    use_case.handle_rewards_settled = hanging_handle
    worker._subscription_ids = []
    worker.client.events = _types.SimpleNamespace(
        unsubscribe=lambda _i: asyncio.sleep(0)
    )

    await worker._handle_rewards_settled(_rewards_event(), 1)
    await entered.wait()
    assert lock.locked()
    assert worker._autostake_tasks

    ctx = _types.SimpleNamespace(cancel=lambda: None, cleanup=lambda: asyncio.sleep(0))
    await asyncio.wait_for(worker._cleanup(ctx), timeout=2.0)

    assert cancelled == [1]
    assert not lock.locked()
    assert worker._autostake_tasks == set()


@pytest.mark.asyncio
async def test_shutting_down_skips_scheduling_autostake():
    worker, use_case = _autostake_worker(lock=asyncio.Lock())
    use_case.handle_rewards_settled = AsyncMock()
    worker._shutting_down = True

    await worker._handle_rewards_settled(_rewards_event(), 1)

    assert worker._autostake_tasks == set()
    use_case.handle_rewards_settled.assert_not_awaited()


@pytest.mark.asyncio
async def test_autostake_exits_if_shutdown_won_the_lock_race():
    """A waiter that acquires the lock mid-cleanup must not delegate."""
    lock = asyncio.Lock()
    worker, use_case = _autostake_worker(lock=lock)
    use_case.handle_rewards_settled = AsyncMock()
    worker._shutting_down = True

    await worker._autostake_under_submit_lock(_rewards_event(), 1)

    use_case.handle_rewards_settled.assert_not_awaited()
    assert not lock.locked()
