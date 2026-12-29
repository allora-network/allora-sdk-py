"""Opt-in submission jitter for window-open payload submissions.

Every process subscribed to a topic wakes on the same window event. Without a
random delay, simulations, broadcasts and fee retries all land together. The
SDK keeps jitter off by default (the off-chain node defaults to 5s) and caps
the draw at the remaining submission window so the delay cannot itself cost a
nonce.
"""

from __future__ import annotations

import asyncio
import inspect
from unittest.mock import AsyncMock, MagicMock

import pytest

from allora_sdk.rpc_client.client import (
    resolve_submission_jitter_from_env,
    resolve_tx_settings_from_env,
)
from allora_sdk.rpc_client.tx_manager import TxTimeoutError
from allora_sdk.utils import Context
from allora_sdk.worker import worker as worker_mod
from allora_sdk.worker.types import WorkerResult
from allora_sdk.worker.worker import AlloraWorker


def _use_case_returning(result) -> MagicMock:
    use_case = MagicMock()
    use_case.name.return_value = "inferer"
    use_case.requires_sequential_nonces.return_value = False
    use_case.worker_is_whitelisted = AsyncMock(return_value=True)
    use_case.get_unfulfilled_nonces = AsyncMock(return_value={7})
    use_case.submit = AsyncMock(return_value=result)
    return use_case


def _landed() -> WorkerResult:
    return WorkerResult(submission={"y": 1.0}, tx_result=MagicMock(txhash="HASH"))


def _worker(use_case, submission_jitter_secs: float = 0.0) -> AlloraWorker:
    client = MagicMock()
    client.network = MagicMock(faucet_url=None, forge_url=None)
    client.bank.query.balance = AsyncMock(
        return_value=MagicMock(balance=MagicMock(amount="0"))
    )
    worker = AlloraWorker(
        use_case=use_case,
        client=client,
        address="allo1test",
        topic_id=1,
        polling_interval=999,
        submission_jitter_secs=submission_jitter_secs,
    )
    worker._initialized = True
    worker._ctx = Context()
    worker._queue = asyncio.Queue()
    worker._chain_id = "allora-testnet-1"
    return worker


def _neutralize(worker: AlloraWorker, monkeypatch) -> None:
    monkeypatch.setattr(worker, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(worker, "_log_balance", AsyncMock())
    monkeypatch.setattr(worker, "_maybe_faucet_request", AsyncMock())


@pytest.mark.parametrize("factory", ["inferer", "reputer", "forecaster"])
def test_factories_expose_jitter_and_leave_it_unset(factory):
    param = inspect.signature(getattr(AlloraWorker, factory)).parameters[
        "submission_jitter_secs"
    ]
    assert param.default is None


def test_constructor_leaves_jitter_unset():
    param = inspect.signature(AlloraWorker.__init__).parameters[
        "submission_jitter_secs"
    ]
    assert param.default is None


def test_env_jitter_is_honored_only_when_arg_is_none(monkeypatch):
    monkeypatch.setenv("SUBMISSION_JITTER", "2.5")
    assert resolve_submission_jitter_from_env(None) == 2.5
    assert resolve_tx_settings_from_env()["submission_jitter_secs"] == 2.5

    assert resolve_submission_jitter_from_env(0) == 0.0
    assert resolve_tx_settings_from_env(submission_jitter_secs=0)[
        "submission_jitter_secs"
    ] == 0.0


def test_unset_env_disables_jitter(monkeypatch):
    monkeypatch.delenv("SUBMISSION_JITTER", raising=False)
    assert resolve_submission_jitter_from_env(None) == 0.0


@pytest.mark.parametrize("bad", [-0.001, float("inf"), float("nan")])
def test_non_finite_or_negative_jitter_is_rejected(bad):
    with pytest.raises(ValueError, match="submission_jitter_secs"):
        resolve_submission_jitter_from_env(bad)


def test_non_finite_env_jitter_is_rejected(monkeypatch):
    monkeypatch.setenv("SUBMISSION_JITTER", "inf")
    with pytest.raises(ValueError, match="submission_jitter_secs"):
        resolve_submission_jitter_from_env(None)


@pytest.mark.asyncio
async def test_zero_jitter_does_not_sleep(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=0)
    _neutralize(worker, monkeypatch)
    sleeper = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "_sleep_for_jitter", sleeper)

    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)

    sleeper.assert_not_awaited()
    assert use_case.submit.await_args.args == (7, None)


@pytest.mark.asyncio
async def test_positive_jitter_sleeps_once_per_nonce_and_not_on_retry(monkeypatch):
    # Keep the nonce open (a broadcast whose inclusion is unknown) so the next
    # cycle reaches the same nonce again; it must not sleep a second time.
    timeout = TxTimeoutError(message="broadcast timeout", tx_hash="HASH")
    use_case = _use_case_returning(timeout)
    worker = _worker(use_case, submission_jitter_secs=5)
    _neutralize(worker, monkeypatch)

    delays: list[float] = []

    async def fake_sleep(ctx, delay):
        delays.append(delay)
        return True

    monkeypatch.setattr(worker, "_sleep_for_jitter", fake_sleep)
    # No topic window loaded: the draw is uncapped, matching the node fallback.
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)

    assert delays == [5.0]
    assert use_case.submit.await_count == 2


@pytest.mark.asyncio
async def test_jitter_is_capped_at_remaining_submission_window(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    worker.block_duration_secs = 1.0
    worker._submission_window_blocks = 10
    _neutralize(worker, monkeypatch)

    delays: list[float] = []

    async def fake_sleep(ctx, delay):
        delays.append(delay)
        return True

    monkeypatch.setattr(worker, "_sleep_for_jitter", fake_sleep)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    # nonce 100, window 10, latest height 108 -> 2 blocks left -> cap 2s.
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 100, 108), timeout=5)

    assert delays == [2.0]


@pytest.mark.asyncio
async def test_zero_cap_skips_sleep_and_submits(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    worker.block_duration_secs = 1.0
    worker._submission_window_blocks = 10
    _neutralize(worker, monkeypatch)
    sleeper = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "_sleep_for_jitter", sleeper)

    # The window closes at nonce + window_blocks; nothing is left to sleep for.
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 100, 110), timeout=5)

    sleeper.assert_not_awaited()
    assert use_case.submit.await_args.args == (100, None)


@pytest.mark.asyncio
async def test_cancelling_worker_during_jitter_does_not_submit(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    _neutralize(worker, monkeypatch)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: 5.0)

    task = asyncio.create_task(worker._maybe_submit(worker._ctx, 7))
    await asyncio.sleep(0.05)
    worker._ctx.cancel()
    await asyncio.wait_for(task, timeout=2)

    use_case.submit.assert_not_awaited()
    assert worker._ctx.is_cancelled()


@pytest.mark.asyncio
async def test_constructor_resolves_env_jitter(monkeypatch):
    monkeypatch.setenv("SUBMISSION_JITTER", "1.5")
    worker = _worker(_use_case_returning(_landed()), submission_jitter_secs=None)
    assert worker.submission_jitter_secs == 1.5

    worker = _worker(_use_case_returning(_landed()), submission_jitter_secs=0)
    assert worker.submission_jitter_secs == 0.0