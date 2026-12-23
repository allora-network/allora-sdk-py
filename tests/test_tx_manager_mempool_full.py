"""Full mempool (sdk code 20): wait and re-broadcast instead of failing.

CheckTx rejects a broadcast with ErrMempoolIsFull when the node's mempool is at
capacity. The tx was never admitted, so its sequence is unspent and the same
operation can be re-broadcast once blocks drain the mempool. A submission window
is typically far longer than such a burst, so treating code 20 as terminal gives
up submissions that would have landed.

The waits must not consume max_retries or climb the gas ladder (more gas_wanted
only adds to block-gas pressure), must respect the caller timeout and the tx's
timeout_height, and must surface MempoolFullError once the wait budget is spent.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from allora_sdk.rpc_client.chain_errors import SDK_ERR_MEMPOOL_IS_FULL, is_mempool_full
from allora_sdk.rpc_client.config import AlloraNetworkConfig
from allora_sdk.rpc_client.tx_manager import (
    FeeTier,
    MempoolFullError,
    PendingTx,
    TxError,
    TxExpiredError,
    TxManager,
)
from allora_sdk.utils import Context
from allora_sdk.worker.worker import AlloraWorker


def _make_manager(tendermint_client=None, **kwargs) -> TxManager:
    wallet = Mock()
    wallet.address.return_value = "allo1sender"
    wallet.public_key.return_value = Mock()
    kwargs.setdefault("mempool_full_retry_delay", 0)
    manager = TxManager(
        wallet=wallet,
        tx_client=Mock(),
        auth_client=Mock(),
        bank_client=Mock(),
        feemarket_client=Mock(),
        config=AlloraNetworkConfig.testnet(),
        tendermint_client=tendermint_client,
        **kwargs,
    )
    manager.query_interval_secs = 0
    manager._pre_flight_checks = AsyncMock()
    manager._log_tx_response = Mock()
    return manager


def _pending(
    manager: TxManager,
    max_retries: int = 2,
    timeout: timedelta | None = None,
    timeout_height: int | None = None,
) -> PendingTx:
    return PendingTx(
        manager,
        parent_tx_id=1,
        type_url="/emissions.v10.InsertWorkerPayloadRequest",
        msgs=[Mock()],
        fee_tier=FeeTier.STANDARD,
        max_retries=max_retries,
        timeout=timeout,
        timeout_height=timeout_height,
    )


def _full() -> MempoolFullError:
    return MempoolFullError(codespace="sdk", code=SDK_ERR_MEMPOOL_IS_FULL, message="mempool is full")


def _landed(hash_: str = "HASH1") -> Mock:
    return Mock(tx_response=Mock(code=0, codespace="", txhash=hash_, raw_log="", events=[], logs=[]))


def _scripted_build(calls: list, outcomes: list):
    """Fake _build_and_broadcast: raise or return per scripted outcome, record args."""

    async def build(type_url, msgs, gas_limit, fee_mult, gas_mult, seq, **kwargs):
        calls.append({"gas_limit": gas_limit, "seq": seq})
        outcome = outcomes.pop(0) if outcomes else _full()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    return build


# --- classification -----------------------------------------------------------


def test_mempool_full_error_is_a_tx_error() -> None:
    assert issubclass(MempoolFullError, TxError)


def test_sdk_code_20_classifies_as_mempool_full() -> None:
    manager = _make_manager()
    resp = Mock(code=20, codespace="sdk", txhash="HASHX", raw_log="mempool is full")
    err = manager._exception_from_tx_response(resp)
    assert isinstance(err, MempoolFullError)
    assert err.code == 20 and err.codespace == "sdk"


def test_code_20_in_another_codespace_is_not_mempool_full() -> None:
    manager = _make_manager()
    resp = Mock(code=20, codespace="emissions", txhash="HASHX", raw_log="something else")
    assert not isinstance(manager._exception_from_tx_response(resp), MempoolFullError)
    assert not is_mempool_full("emissions", 20)
    assert is_mempool_full("sdk", 20)


# --- submission loop ------------------------------------------------------------


@pytest.mark.asyncio
async def test_full_mempool_is_waited_out_and_lands() -> None:
    """Two code-20 rejections, then admission: the tx lands without spending a
    retry attempt, at the same gas limit and with the same sequence choice."""
    manager = _make_manager()
    calls: list = []
    manager._build_and_broadcast = _scripted_build(
        calls, [_full(), _full(), ("HASH1", 200_000, Mock(), 7)]
    )
    manager.wait_for_tx = AsyncMock(return_value=_landed())

    pending = _pending(manager, max_retries=0)
    await manager._attempt_submissions(pending, gas_limit=200_000)
    resp = await pending.wait()

    assert resp.txhash == "HASH1"
    assert len(calls) == 3
    assert {c["gas_limit"] for c in calls} == {200_000}
    assert {c["seq"] for c in calls} == {None}
    assert pending.attempt == 0


@pytest.mark.asyncio
async def test_wait_budget_exhausted_surfaces_mempool_full_error() -> None:
    manager = _make_manager(mempool_full_max_waits=2)
    calls: list = []
    manager._build_and_broadcast = _scripted_build(calls, [])
    manager.wait_for_tx = AsyncMock()

    pending = _pending(manager, max_retries=0)
    await manager._attempt_submissions(pending, gas_limit=200_000)

    with pytest.raises(MempoolFullError):
        await pending.wait()
    assert len(calls) == 3  # first broadcast + 2 waits
    manager.wait_for_tx.assert_not_awaited()


@pytest.mark.asyncio
async def test_zero_waits_keeps_legacy_fail_fast(monkeypatch) -> None:
    manager = _make_manager(mempool_full_max_waits=0)
    calls: list = []
    manager._build_and_broadcast = _scripted_build(calls, [])
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    pending = _pending(manager, max_retries=2)
    await manager._attempt_submissions(pending, gas_limit=200_000)

    with pytest.raises(MempoolFullError):
        await pending.wait()
    assert len(calls) == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_wait_past_the_caller_timeout(monkeypatch) -> None:
    manager = _make_manager(mempool_full_retry_delay=5.0)
    calls: list = []
    manager._build_and_broadcast = _scripted_build(calls, [])
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)

    pending = _pending(manager, max_retries=0, timeout=timedelta(seconds=1))
    await manager._attempt_submissions(pending, gas_limit=200_000)

    with pytest.raises(MempoolFullError):
        await pending.wait()
    assert len(calls) == 1
    sleep.assert_not_awaited()


@pytest.mark.asyncio
async def test_window_closing_while_waiting_is_expiry_not_rebroadcast() -> None:
    """After a wait the tip passed timeout_height: TxExpiredError, no rebroadcast."""
    heights = iter([90, 101])  # pre-loop guard, then the post-wait guard
    tm = Mock()
    tm.get_latest_block = AsyncMock(
        side_effect=lambda *_: Mock(sdk_block=Mock(header=Mock(height=next(heights))), block=None)
    )
    manager = _make_manager(tm)
    calls: list = []
    manager._build_and_broadcast = _scripted_build(calls, [])

    pending = _pending(manager, max_retries=2, timeout_height=100)
    await manager._attempt_submissions(pending, gas_limit=200_000)

    with pytest.raises(TxExpiredError):
        await pending.wait()
    assert len(calls) == 1


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mempool_full_retry_delay": -1.0},
        {"mempool_full_retry_delay": float("nan")},
        {"mempool_full_retry_delay": float("inf")},
        {"mempool_full_max_waits": -1},
        {"mempool_full_max_waits": 1.5},
        {"mempool_full_max_waits": True},
    ],
)
def test_constructor_rejects_bad_mempool_settings(kwargs) -> None:
    with pytest.raises(ValueError):
        _make_manager(**kwargs)


def test_constructor_defaults() -> None:
    wallet = Mock()
    wallet.address.return_value = "allo1sender"
    manager = TxManager(
        wallet=wallet,
        tx_client=Mock(),
        auth_client=Mock(),
        bank_client=Mock(),
        feemarket_client=Mock(),
        config=AlloraNetworkConfig.testnet(),
    )
    assert manager.mempool_full_retry_delay > 0
    assert manager.mempool_full_max_waits > 0


# --- worker -------------------------------------------------------------------


def _worker(use_case) -> AlloraWorker:
    client = Mock()
    client.network = Mock(faucet_url=None, forge_url=None)
    worker = AlloraWorker(
        use_case=use_case,
        client=client,
        address="allo1test",
        topic_id=1,
        polling_interval=999,
    )
    worker._initialized = True
    worker._ctx = Context()
    worker._queue = asyncio.Queue()
    worker._chain_id = "allora-testnet-1"
    return worker


@pytest.mark.asyncio
async def test_worker_keeps_nonce_open_after_mempool_full(monkeypatch, caplog) -> None:
    use_case = Mock()
    use_case.name.return_value = "inferer"
    use_case.requires_sequential_nonces.return_value = False
    use_case.worker_is_whitelisted = AsyncMock(return_value=True)
    use_case.get_unfulfilled_nonces = AsyncMock(return_value={7})
    use_case.submit = AsyncMock(return_value=_full())
    worker = _worker(use_case)
    monkeypatch.setattr(worker, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(worker, "_log_balance", AsyncMock())
    monkeypatch.setattr(worker, "_maybe_faucet_request", AsyncMock())

    caplog.set_level(logging.DEBUG, logger="allora_sdk")
    await asyncio.wait_for(worker._maybe_submit(worker._ctx), timeout=5)

    assert 7 not in worker.submitted_nonces
    assert "Mempool still full after waiting" in caplog.text
    assert "Error submitting for this epoch" not in caplog.text

    # The nonce stayed open: the next cycle retries it.
    await asyncio.wait_for(worker._maybe_submit(worker._ctx), timeout=5)
    assert use_case.submit.await_count == 2
