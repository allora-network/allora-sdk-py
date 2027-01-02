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

from allora_sdk.rpc_client.tx_manager import FeeTier, TxTimeoutError
from allora_sdk.utils import Context
from allora_sdk.worker import worker as worker_mod
from allora_sdk.worker.config import (
    DEFAULT_SUBMISSION_JITTER_SECS,
    resolve_submission_jitter_from_env,
)
from allora_sdk.worker.forecaster import Forecaster
from allora_sdk.worker.inferer import Inferer
from allora_sdk.worker.reputer import Reputer
from allora_sdk.worker.types import SupportsSubmissionDeadline, WorkerResult
from allora_sdk.worker.worker import (
    AlloraWorker,
    EventWorkerSubmissionWindowOpened,
    JitterPlan,
)


def _use_case_returning(result) -> MagicMock:
    use_case = MagicMock()
    use_case.name.return_value = "inferer"
    use_case.requires_sequential_nonces.return_value = False
    use_case.worker_is_whitelisted = AsyncMock(return_value=True)
    use_case.get_unfulfilled_nonces = AsyncMock(return_value={7})
    use_case.submit = AsyncMock(return_value=result)
    use_case.submission_timeout_height = AsyncMock(return_value=None)
    return use_case


def _landed() -> WorkerResult:
    return WorkerResult(submission={"y": 1.0}, tx_result=MagicMock(txhash="HASH"))


def _worker(
    use_case,
    submission_jitter_secs: float = 0.0,
    *,
    lock: asyncio.Lock | None = None,
    topic_id: int = 1,
) -> AlloraWorker:
    client = MagicMock()
    client.network = MagicMock(faucet_url=None, forge_url=None)
    client.bank.query.balance = AsyncMock(
        return_value=MagicMock(balance=MagicMock(amount="0"))
    )
    worker = AlloraWorker(
        use_case=use_case,
        client=client,
        address="allo1test",
        topic_id=topic_id,
        polling_interval=999,
        lock=lock,
        submission_jitter_secs=submission_jitter_secs,
    )
    worker._initialized = True
    worker._ctx = Context()
    worker._queue = asyncio.Queue()
    worker._chain_id = "allora-testnet-1"
    return worker


def _set_heights(worker: AlloraWorker, *heights: int) -> None:
    """Serve ``heights`` in order as the node's latest block."""
    worker.client.tendermint.query.get_latest_block = AsyncMock(
        side_effect=[
            MagicMock(sdk_block=MagicMock(header=MagicMock(height=h))) for h in heights
        ]
    )


def _client_with_topic(**topic) -> MagicMock:
    client = MagicMock()
    client.emissions.query.get_topic = AsyncMock(
        return_value=MagicMock(topic=MagicMock(**topic))
    )
    return client


def _role(name: str, client: MagicMock):
    if name == "inferer":
        return Inferer(MagicMock(), client, 1, lambda _: 1.0, FeeTier.STANDARD)
    if name == "forecaster":
        return Forecaster(MagicMock(), client, 1, lambda _: {}, FeeTier.STANDARD)
    return Reputer(MagicMock(), client, 1, lambda *_: 0.0)


def _neutralize(worker: AlloraWorker, monkeypatch) -> None:
    monkeypatch.setattr(worker, "_ensure_initialized", AsyncMock())
    monkeypatch.setattr(worker, "_log_balance", AsyncMock())
    monkeypatch.setattr(worker, "_maybe_faucet_request", AsyncMock())


@pytest.mark.parametrize(
    "entry_point",
    [AlloraWorker.inferer, AlloraWorker.reputer, AlloraWorker.forecaster, AlloraWorker.__init__],
)
def test_entry_points_keep_jitter_as_final_optional_parameter(entry_point):
    params = list(inspect.signature(entry_point).parameters.values())
    assert params[-1].name == "submission_jitter_secs"
    assert params[-1].default is None


@pytest.mark.parametrize(
    "factory, callback",
    [
        ("inferer", lambda _ctx: 1.0),
        ("reputer", lambda _ctx, _inf: 0.0),
        ("forecaster", lambda _ctx: {}),
    ],
)
def test_factories_forward_submission_jitter_secs(factory, callback, monkeypatch):
    wallet = MagicMock()
    wallet.address.return_value = "allo1factory"
    monkeypatch.setattr(worker_mod, "init_worker_wallet", lambda _cfg: wallet)
    monkeypatch.setattr(worker_mod, "AlloraRPCClient", lambda **_kwargs: MagicMock())

    worker = getattr(AlloraWorker, factory)(callback, submission_jitter_secs=3.25)

    assert worker.submission_jitter_secs == 3.25


def test_env_jitter_is_honored_only_when_arg_is_none(monkeypatch):
    monkeypatch.setenv("SUBMISSION_JITTER", "2.5")
    assert resolve_submission_jitter_from_env(None) == 2.5
    assert resolve_submission_jitter_from_env(0) == 0.0


def test_unset_env_disables_jitter(monkeypatch):
    monkeypatch.delenv("SUBMISSION_JITTER", raising=False)
    assert DEFAULT_SUBMISSION_JITTER_SECS == 0.0
    assert resolve_submission_jitter_from_env(None) == DEFAULT_SUBMISSION_JITTER_SECS


@pytest.mark.parametrize("bad", [-0.001, float("inf"), float("nan")])
def test_non_finite_or_negative_jitter_is_rejected(bad):
    with pytest.raises(ValueError, match="submission_jitter_secs"):
        resolve_submission_jitter_from_env(bad)


def test_non_finite_env_jitter_is_rejected(monkeypatch):
    monkeypatch.setenv("SUBMISSION_JITTER", "inf")
    with pytest.raises(ValueError, match="submission_jitter_secs"):
        resolve_submission_jitter_from_env(None)


def test_garbage_env_jitter_names_the_variable(monkeypatch):
    monkeypatch.setenv("SUBMISSION_JITTER", "soon")
    with pytest.raises(ValueError, match="SUBMISSION_JITTER"):
        resolve_submission_jitter_from_env(None)


@pytest.mark.asyncio
async def test_zero_jitter_does_not_sleep(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=0)
    _neutralize(worker, monkeypatch)
    sleeper = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "_wait_for_jitter_window", sleeper)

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

    async def fake_wait(ctx, plan):
        delays.append(plan.delay)
        return True

    monkeypatch.setattr(worker, "_wait_for_jitter_window", fake_wait)
    # Unknown deadline: the draw is uncapped, matching the node fallback.
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)

    assert delays == [pytest.approx(5.0, abs=0.5)]
    assert use_case.submit.await_count == 2


@pytest.mark.asyncio
async def test_jitter_is_capped_at_remaining_submission_window(monkeypatch):
    use_case = _use_case_returning(_landed())
    use_case.get_unfulfilled_nonces.return_value = {100}
    worker = _worker(use_case, submission_jitter_secs=5)
    worker.block_duration_secs = 1.0
    use_case.submission_timeout_height.return_value = 110
    _set_heights(worker, 105)
    _neutralize(worker, monkeypatch)

    delays: list[float] = []

    async def fake_wait(ctx, plan):
        delays.append(plan.delay)
        return True

    monkeypatch.setattr(worker, "_wait_for_jitter_window", fake_wait)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    # Deadline 110, latest height 105, 2 blocks of headroom -> cap 3s.
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 100), timeout=5)

    assert delays == [3.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("height", [108, 110, 111])
async def test_zero_cap_skips_sleep_and_submits(height, monkeypatch):
    use_case = _use_case_returning(_landed())
    use_case.get_unfulfilled_nonces.return_value = {100}
    worker = _worker(use_case, submission_jitter_secs=5)
    worker.block_duration_secs = 1.0
    use_case.submission_timeout_height.return_value = 110
    _set_heights(worker, height)
    _neutralize(worker, monkeypatch)
    sleeper = AsyncMock(return_value=True)
    monkeypatch.setattr(worker, "_wait_for_jitter_window", sleeper)

    # Deadline 110: only the headroom, or nothing, is left.
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 100), timeout=5)

    sleeper.assert_not_awaited()
    assert 100 in worker._jittered_nonces
    assert use_case.submit.await_args.args == (100, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blocks_per_sleep, expected",
    [
        (6, [7.0, 2.0]),  # 110 - 101 - 2, then 111 - 107 - 2
        (8, [7.0]),  # 111 - 109 - 2 leaves nothing, so no second sleep
    ],
)
async def test_height_advancing_during_a_sleep_shrinks_the_next_cap(
    blocks_per_sleep, expected, monkeypatch
):
    use_case = _use_case_returning(_landed())
    use_case.get_unfulfilled_nonces.return_value = {100, 101}
    use_case.submission_timeout_height.side_effect = lambda nonce: nonce + 10
    worker = _worker(use_case, submission_jitter_secs=60)
    worker.block_duration_secs = 1.0
    _set_heights(worker, 101)
    _neutralize(worker, monkeypatch)
    delays: list[float] = []

    async def fake_wait(ctx, plan):
        delays.append(plan.delay)
        _set_heights(worker, 101 + blocks_per_sleep)
        return True

    monkeypatch.setattr(worker, "_wait_for_jitter_window", fake_wait)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    await asyncio.wait_for(worker._maybe_submit(worker._ctx), timeout=5)

    assert delays == expected
    assert [c.args[0] for c in use_case.submit.await_args_list] == [100, 101]


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["inferer", "forecaster"])
async def test_worker_roles_cap_jitter_at_worker_window(role, monkeypatch):
    client = _client_with_topic(worker_submission_window=10)
    worker = _worker(_role(role, client), submission_jitter_secs=60)
    worker.block_duration_secs = 1.0
    _set_heights(worker, 1003)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    assert await worker.use_case.submission_timeout_height(1000) == 1010
    assert (await worker._plan_submission_jitter(1000, 60)).delay == 5.0


@pytest.mark.asyncio
async def test_reputer_caps_jitter_at_reputer_window_not_worker_window(monkeypatch):
    # Reputer end block: 1000 + 50 + 22 + 36 = 1108. The worker window (10)
    # closed long before and must not zero the cap.
    client = _client_with_topic(
        worker_submission_window=10, ground_truth_lag=50, epoch_length=36
    )
    worker = _worker(_role("reputer", client), submission_jitter_secs=60)
    worker.block_duration_secs = 1.0
    _set_heights(worker, 1100)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    assert await worker.use_case.submission_timeout_height(1000) == 1108
    assert (await worker._plan_submission_jitter(1000, 60)).delay == 6.0


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["inferer", "forecaster", "reputer"])
async def test_unavailable_topic_metadata_leaves_jitter_uncapped(role, monkeypatch):
    client = MagicMock()
    client.emissions.query.get_topic = AsyncMock(side_effect=RuntimeError("down"))
    worker = _worker(_role(role, client), submission_jitter_secs=5)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    assert await worker.use_case.submission_timeout_height(1000) is None
    assert (await worker._plan_submission_jitter(1000, 5)).delay == pytest.approx(5.0, abs=0.5)


@pytest.mark.parametrize("role", ["inferer", "forecaster", "reputer"])
def test_builtin_roles_support_submission_deadline(role):
    assert isinstance(_role(role, MagicMock()), SupportsSubmissionDeadline)


@pytest.mark.asyncio
async def test_deadline_programming_error_is_not_swallowed(monkeypatch):
    use_case = _use_case_returning(_landed())
    use_case.submission_timeout_height.side_effect = TypeError("bug")
    worker = _worker(use_case, submission_jitter_secs=5)
    _neutralize(worker, monkeypatch)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: 0.01)

    with pytest.raises(TypeError, match="bug"):
        await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)

    use_case.submit.assert_not_awaited()
    assert use_case.submission_timeout_height.await_count == 1
    assert 7 not in worker._jittered_nonces
    assert not worker._claimed_nonces
    assert not worker._submit_lock.locked()

    # The failed cycle left no marker, so the next one resolves the deadline
    # again and submits.
    use_case.submission_timeout_height.side_effect = None
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)

    assert use_case.submission_timeout_height.await_count == 2
    assert 7 in worker._jittered_nonces
    assert use_case.submit.await_count == 1


@pytest.mark.asyncio
async def test_use_case_without_deadline_hook_draws_uncapped(monkeypatch):
    use_case = _use_case_returning(_landed())
    del use_case.submission_timeout_height
    worker = _worker(use_case, submission_jitter_secs=5)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    assert await worker._submission_timeout_height(1000) is None
    assert (await worker._plan_submission_jitter(1000, 5)).delay == pytest.approx(5.0, abs=0.5)


@pytest.mark.asyncio
async def test_deadline_is_resolved_through_a_delegating_wrapper():
    class Wrapper:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

    inner = _role("inferer", _client_with_topic(worker_submission_window=10))
    worker = _worker(Wrapper(inner), submission_jitter_secs=5)

    assert await worker._submission_timeout_height(1000) == 1010


@pytest.mark.asyncio
async def test_unknown_height_draws_uncapped(monkeypatch):
    use_case = _use_case_returning(_landed())
    use_case.submission_timeout_height.return_value = 1001
    worker = _worker(use_case, submission_jitter_secs=5)
    worker.client.tendermint.query.get_latest_block = AsyncMock(
        side_effect=RuntimeError("down")
    )
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    assert (await worker._plan_submission_jitter(1000, 5)).delay == pytest.approx(5.0, abs=0.5)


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
    assert 7 not in worker._jittered_nonces


@pytest.mark.asyncio
async def test_fast_blocks_end_the_jitter_wait_at_the_headroom(monkeypatch):
    # At the estimated 6s per block the draw is capped at 48s, but the chain
    # reaches 1010 - 2 = 1008 after two polls.
    use_case = _use_case_returning(_landed())
    use_case.submission_timeout_height.return_value = 1010
    worker = _worker(use_case, submission_jitter_secs=60)
    worker.block_duration_secs = 6.0
    monkeypatch.setattr(worker_mod, "SUBMISSION_JITTER_POLL_SECS", 0.01)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)
    heights = iter([1000, 1007, 1008])
    marked_during_wait: list[bool] = []

    async def current_height():
        marked_during_wait.append(1000 in worker._jittered_nonces)
        return next(heights)

    monkeypatch.setattr(worker, "_current_block_height", current_height)

    ready = await asyncio.wait_for(
        worker._apply_submission_jitter(worker._ctx, 1000), timeout=2
    )

    assert ready
    assert use_case.submission_timeout_height.await_count == 1
    assert marked_during_wait == [False, False, False]
    assert 1000 in worker._jittered_nonces


@pytest.mark.asyncio
@pytest.mark.parametrize("height", [1007, None])
async def test_jitter_wait_runs_the_full_delay_before_the_headroom(height, monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=60)
    monkeypatch.setattr(worker_mod, "SUBMISSION_JITTER_POLL_SECS", 0.01)
    # Blocks fast enough that 1007 -> 1008 fits in the delay.
    monkeypatch.setattr(worker_mod, "SUBMISSION_JITTER_MIN_BLOCK_SECS", 0.01)
    current_height = AsyncMock(return_value=height)
    monkeypatch.setattr(worker, "_current_block_height", current_height)
    plan = JitterPlan(delay=0.1, latest_start_height=1008, height=height)
    loop = asyncio.get_running_loop()

    started = loop.time()
    assert await worker._wait_for_jitter_window(worker._ctx, plan)
    assert loop.time() - started >= 0.09
    assert current_height.await_count > 0


@pytest.mark.asyncio
async def test_far_deadline_is_not_polled_during_the_wait(monkeypatch):
    # 98 spare blocks at 0.25s each cannot pass within 0.1s.
    use_case = _use_case_returning(_landed())
    use_case.submission_timeout_height.return_value = 1100
    worker = _worker(use_case, submission_jitter_secs=60)
    monkeypatch.setattr(worker_mod, "SUBMISSION_JITTER_POLL_SECS", 0.01)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: 0.1)
    current_height = AsyncMock(return_value=1000)
    monkeypatch.setattr(worker, "_current_block_height", current_height)
    loop = asyncio.get_running_loop()

    started = loop.time()
    assert await worker._apply_submission_jitter(worker._ctx, 1000)
    assert loop.time() - started >= 0.09

    # Only the read that capped the draw.
    assert current_height.await_count == 1
    assert use_case.submission_timeout_height.await_count == 1


@pytest.mark.asyncio
async def test_close_deadline_is_polled_and_ends_the_wait_early(monkeypatch):
    # 4 spare blocks at 0.25s each could pass within 30s.
    worker = _worker(_use_case_returning(_landed()), submission_jitter_secs=60)
    monkeypatch.setattr(worker_mod, "SUBMISSION_JITTER_POLL_SECS", 0.01)
    current_height = AsyncMock(side_effect=[1006, 1008])
    monkeypatch.setattr(worker, "_current_block_height", current_height)
    plan = JitterPlan(delay=30.0, latest_start_height=1008, height=1004)

    assert await asyncio.wait_for(
        worker._wait_for_jitter_window(worker._ctx, plan), timeout=2
    )
    assert current_height.await_count == 2


@pytest.mark.parametrize(
    "delay, latest_start_height, height, reachable",
    [
        (0.9, 1004, 1000, False),  # four blocks need at least 1s
        (1.0, 1004, 1000, True),
        (0.1, 1004, None, True),
        (60.0, None, None, False),
    ],
)
def test_deadline_reachability(delay, latest_start_height, height, reachable):
    plan = JitterPlan(delay, latest_start_height, height)
    assert plan.deadline_reachable_during_delay() is reachable


@pytest.mark.asyncio
async def test_slow_height_read_does_not_extend_the_jitter_wait(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=60)
    monkeypatch.setattr(worker_mod, "SUBMISSION_JITTER_POLL_SECS", 0.01)

    hang, started, _ = _stalled_call()
    monkeypatch.setattr(worker, "_current_block_height", hang)
    plan = JitterPlan(delay=0.1, latest_start_height=1008)

    assert await asyncio.wait_for(
        worker._wait_for_jitter_window(worker._ctx, plan), timeout=2
    )
    assert started.is_set()


@pytest.mark.asyncio
async def test_cancelling_a_polled_jitter_wait_leaves_no_marker(monkeypatch):
    use_case = _use_case_returning(_landed())
    use_case.submission_timeout_height.return_value = 1010
    worker = _worker(use_case, submission_jitter_secs=60)
    monkeypatch.setattr(worker, "_current_block_height", AsyncMock(return_value=1000))
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    task = asyncio.create_task(worker._apply_submission_jitter(worker._ctx, 1000))
    await asyncio.sleep(0.05)
    assert not task.done()
    worker._ctx.cancel()

    assert await asyncio.wait_for(task, timeout=2) is False
    assert 1000 not in worker._jittered_nonces


def _stalled_call() -> tuple[AsyncMock, asyncio.Event, asyncio.Event]:
    """An RPC that never answers, with events for its start and its cancellation."""
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def stall(*_args):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    return AsyncMock(side_effect=stall), started, cancelled


def _stall_lookup(
    worker: AlloraWorker, use_case: MagicMock, lookup: str
) -> tuple[asyncio.Event, asyncio.Event]:
    """Stall the deadline or the height query; return its start and cancel events."""
    use_case.submission_timeout_height.return_value = 1010
    call, started, cancelled = _stalled_call()
    if lookup == "deadline":
        use_case.submission_timeout_height = call
    else:
        worker.client.tendermint.query.get_latest_block = call
    return started, cancelled


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["deadline", "height"])
async def test_cancelling_a_stalled_lookup_releases_the_nonce(lookup, monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=60)
    _neutralize(worker, monkeypatch)
    started, cancelled = _stall_lookup(worker, use_case, lookup)

    task = asyncio.create_task(worker._maybe_submit(worker._ctx, 7))
    await asyncio.wait_for(started.wait(), timeout=2)
    assert 7 in worker._claimed_nonces
    worker._ctx.cancel()
    await asyncio.wait_for(task, timeout=1)

    assert cancelled.is_set()
    use_case.submit.assert_not_awaited()
    assert 7 not in worker._jittered_nonces
    assert not worker._claimed_nonces


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["deadline", "height"])
async def test_stalled_lookup_cannot_extend_the_jitter_budget(lookup):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=0.1)
    _, cancelled = _stall_lookup(worker, use_case, lookup)
    loop = asyncio.get_running_loop()

    started_at = loop.time()
    ready = await asyncio.wait_for(
        worker._apply_submission_jitter(worker._ctx, 1000), timeout=2
    )

    assert ready
    assert 0.09 <= loop.time() - started_at < 1
    assert cancelled.is_set()
    # The jitter is spent, so a retry of this nonce must not wait again.
    assert 1000 in worker._jittered_nonces


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["deadline", "height"])
async def test_slow_lookup_shrinks_the_draw_to_the_remaining_budget(lookup, monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=0.1)

    async def deadline(_nonce):
        await asyncio.sleep(0.05 if lookup == "deadline" else 0)
        return 1100

    async def current_height():
        await asyncio.sleep(0.05 if lookup == "height" else 0)
        return 1000

    use_case.submission_timeout_height = deadline
    monkeypatch.setattr(worker, "_current_block_height", current_height)
    caps: list[float] = []

    def draw(_low, high):
        caps.append(high)
        return high

    monkeypatch.setattr(worker_mod.random, "uniform", draw)
    loop = asyncio.get_running_loop()

    started_at = loop.time()
    assert await asyncio.wait_for(
        worker._apply_submission_jitter(worker._ctx, 1000), timeout=2
    )
    elapsed = loop.time() - started_at

    # The margins only absorb timer resolution and scheduling delay.
    assert len(caps) == 1
    assert 0 < caps[0] <= 0.055
    assert elapsed < 0.15


@pytest.mark.asyncio
async def test_task_cancellation_drains_a_stalled_lookup():
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=60)
    started, cancelled = _stall_lookup(worker, use_case, "height")

    task = asyncio.create_task(worker._apply_submission_jitter(worker._ctx, 1000))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=2)

    assert cancelled.is_set()
    assert 1000 not in worker._jittered_nonces


def _controlled_sleep(worker: AlloraWorker, monkeypatch):
    """Replace the jitter sleep with one the test starts and finishes."""
    started, finish = asyncio.Event(), asyncio.Event()

    async def wait(ctx, plan):
        started.set()
        await finish.wait()
        return not ctx.is_cancelled()

    monkeypatch.setattr(worker, "_wait_for_jitter_window", wait)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)
    return started, finish


@pytest.mark.asyncio
async def test_cleanup_during_jitter_wakes_the_sleeper_without_submitting(monkeypatch):
    # run(timeout=...) goes straight to _cleanup; nothing cancels ctx first.
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=3600)
    _neutralize(worker, monkeypatch)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)
    ctx = worker._ctx

    task = asyncio.create_task(worker._maybe_submit(ctx, 7))
    await asyncio.sleep(0.05)
    assert 7 in worker._claimed_nonces
    assert not task.done()

    await asyncio.wait_for(worker._cleanup(ctx), timeout=2)
    await asyncio.wait_for(task, timeout=2)

    assert ctx.is_cancelled()
    use_case.submit.assert_not_awaited()
    assert 7 not in worker._jittered_nonces
    assert not worker._claimed_nonces


def _window_opened(nonce: int) -> EventWorkerSubmissionWindowOpened:
    return EventWorkerSubmissionWindowOpened(topic_id=1, nonce_block_height=nonce)


def _event_worker(use_case, monkeypatch, submission_jitter_secs: float) -> AlloraWorker:
    use_case.submission_window_event_type.return_value = EventWorkerSubmissionWindowOpened
    worker = _worker(use_case, submission_jitter_secs=submission_jitter_secs)
    _neutralize(worker, monkeypatch)
    return worker


@pytest.mark.asyncio
async def test_window_event_does_not_block_the_reader_during_jitter(monkeypatch):
    use_case, other_use_case = (_use_case_returning(_landed()) for _ in range(2))
    worker = _event_worker(use_case, monkeypatch, submission_jitter_secs=5)
    other = _event_worker(other_use_case, monkeypatch, submission_jitter_secs=0)
    started, finish = _controlled_sleep(worker, monkeypatch)

    # One reader awaits each callback in turn, as the event dispatcher does.
    await asyncio.wait_for(
        worker._handle_submission_window_opened_event(_window_opened(7), 7), timeout=1
    )
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.wait_for(
        other._handle_submission_window_opened_event(_window_opened(7), 7), timeout=1
    )
    assert other_use_case.submit.await_count == 1
    use_case.submit.assert_not_awaited()

    (task,) = worker._jitter_tasks
    finish.set()
    await asyncio.wait_for(task, timeout=2)
    assert use_case.submit.await_count == 1
    assert not worker._jitter_tasks


@pytest.mark.asyncio
async def test_cleanup_drains_detached_jitter_tasks(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _event_worker(use_case, monkeypatch, submission_jitter_secs=5)
    started, _ = _controlled_sleep(worker, monkeypatch)
    ctx = worker._ctx

    await worker._handle_submission_window_opened_event(_window_opened(7), 7)
    await asyncio.wait_for(started.wait(), timeout=2)
    (task,) = worker._jitter_tasks
    await asyncio.wait_for(worker._cleanup(ctx), timeout=2)

    assert task.cancelled()
    assert not worker._jitter_tasks
    assert not worker._claimed_nonces
    use_case.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_detached_jitter_failure_is_logged(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _event_worker(use_case, monkeypatch, submission_jitter_secs=5)
    monkeypatch.setattr(worker, "_maybe_submit", AsyncMock(side_effect=TypeError("bug")))
    log_error = MagicMock()
    monkeypatch.setattr(worker_mod.logger, "error", log_error)

    await worker._handle_submission_window_opened_event(_window_opened(7), 7)
    (task,) = worker._jitter_tasks
    await asyncio.wait({task}, timeout=2)
    await asyncio.sleep(0)

    assert not worker._jitter_tasks
    assert "bug" in log_error.call_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", ["cancel_context", "shutting_down_flag"])
async def test_shutdown_while_waiting_for_lock_does_not_submit(shutdown, monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    _neutralize(worker, monkeypatch)
    started, finish = _controlled_sleep(worker, monkeypatch)

    task = asyncio.create_task(worker._maybe_submit(worker._ctx, 7))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.wait_for(worker._submit_lock.acquire(), timeout=1)
    finish.set()
    await asyncio.sleep(0.05)
    assert not task.done()

    if shutdown == "cancel_context":
        worker._ctx.cancel()
    else:
        worker._shutting_down = True
    worker._submit_lock.release()
    await asyncio.wait_for(task, timeout=2)

    use_case.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_lock_is_free_during_jitter_and_held_during_submit(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    _neutralize(worker, monkeypatch)
    started, finish = _controlled_sleep(worker, monkeypatch)
    locked_during_submit: list[bool] = []

    async def submit(nonce, account_seq):
        locked_during_submit.append(worker._submit_lock.locked())
        return _landed()

    use_case.submit.side_effect = submit
    task = asyncio.create_task(worker._maybe_submit(worker._ctx, 7))
    await asyncio.wait_for(started.wait(), timeout=2)

    # A same-wallet worker sharing the lock can take it while this one sleeps,
    # and the sleeper still waits its turn before submitting.
    await asyncio.wait_for(worker._submit_lock.acquire(), timeout=1)
    finish.set()
    await asyncio.sleep(0.05)
    use_case.submit.assert_not_awaited()
    worker._submit_lock.release()

    await asyncio.wait_for(task, timeout=2)
    assert locked_during_submit == [True]
    assert not worker._submit_lock.locked()


@pytest.mark.asyncio
async def test_overlapping_cycle_does_not_submit_a_nonce_early_or_twice(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    _neutralize(worker, monkeypatch)
    started, finish = _controlled_sleep(worker, monkeypatch)

    event_cycle = asyncio.create_task(worker._maybe_submit(worker._ctx, 7))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.wait_for(worker._maybe_submit(worker._ctx), timeout=2)
    use_case.submit.assert_not_awaited()

    finish.set()
    await asyncio.wait_for(event_cycle, timeout=2)
    assert use_case.submit.await_count == 1
    assert not worker._claimed_nonces


@pytest.mark.asyncio
async def test_nonce_recorded_during_jitter_is_not_submitted(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    _neutralize(worker, monkeypatch)
    started, finish = _controlled_sleep(worker, monkeypatch)

    task = asyncio.create_task(worker._maybe_submit(worker._ctx, 7))
    await asyncio.wait_for(started.wait(), timeout=2)
    worker.submitted_nonces.add(7)
    finish.set()
    await asyncio.wait_for(task, timeout=2)

    use_case.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_hold_timeout_excludes_jitter_and_still_bounds_submit(monkeypatch):
    use_case = _use_case_returning(_landed())
    worker = _worker(use_case, submission_jitter_secs=5)
    worker.submit_hold_timeout_secs = 0.1
    _neutralize(worker, monkeypatch)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: 0.3)
    submitting = asyncio.Event()

    async def hang(nonce, account_seq):
        submitting.set()
        await asyncio.Event().wait()

    use_case.submit.side_effect = hang
    await asyncio.wait_for(worker._maybe_submit(worker._ctx, 7), timeout=5)

    assert submitting.is_set()
    assert not worker._submit_lock.locked()
    assert not worker._claimed_nonces
    assert 7 not in worker.submitted_nonces


@pytest.mark.asyncio
async def test_shared_lock_sibling_skips_jitter_completed_before_timeout(monkeypatch):
    shared_lock = asyncio.Lock()
    timeout = TxTimeoutError(message="broadcast timeout", tx_hash="HASH")
    use_case_a = _use_case_returning(timeout)
    use_case_b = _use_case_returning(_landed())
    worker_a = _worker(use_case_a, submission_jitter_secs=5, lock=shared_lock)
    worker_b = _worker(use_case_b, submission_jitter_secs=5, lock=shared_lock)
    _neutralize(worker_a, monkeypatch)
    _neutralize(worker_b, monkeypatch)
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    async def no_wait(ctx, plan):
        return True

    slept_b: list[float] = []

    async def record_wait(ctx, plan):
        slept_b.append(plan.delay)
        return True

    monkeypatch.setattr(worker_a, "_wait_for_jitter_window", no_wait)
    monkeypatch.setattr(worker_b, "_wait_for_jitter_window", record_wait)

    # A takes the jitter, then its broadcast times out and leaves nonce 7 open.
    await asyncio.wait_for(worker_a._maybe_submit(worker_a._ctx, 7), timeout=2)

    shared = worker_a._shared_topic_nonces()
    assert shared is not None
    assert 7 in worker_a._jittered_nonces
    assert 7 in shared.jittered

    # B recovers the same nonce and must submit without sleeping again.
    await asyncio.wait_for(worker_b._maybe_submit(worker_b._ctx, 7), timeout=2)

    assert worker_b._shared_topic_nonces() is shared
    assert slept_b == []
    assert use_case_b.submit.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "topic_id, chain_id",
    [(2, "allora-testnet-1"), (1, "allora-mainnet-1")],
)
async def test_shared_jitter_is_scoped_to_topic_and_chain(
    topic_id, chain_id, monkeypatch
):
    shared_lock = asyncio.Lock()
    worker_a = _worker(
        _use_case_returning(_landed()),
        submission_jitter_secs=5,
        lock=shared_lock,
        topic_id=1,
    )
    worker_b = _worker(
        _use_case_returning(_landed()),
        submission_jitter_secs=5,
        lock=shared_lock,
        topic_id=topic_id,
    )
    worker_a._chain_id = "allora-testnet-1"
    worker_b._chain_id = chain_id
    monkeypatch.setattr(worker_mod.random, "uniform", lambda low, high: high)

    async def no_wait(ctx, plan):
        return True

    slept_b: list[float] = []

    async def record_wait(ctx, plan):
        slept_b.append(plan.delay)
        return True

    monkeypatch.setattr(worker_a, "_wait_for_jitter_window", no_wait)
    monkeypatch.setattr(worker_b, "_wait_for_jitter_window", record_wait)

    assert await asyncio.wait_for(
        worker_a._apply_submission_jitter(worker_a._ctx, 7), timeout=2
    )
    assert 7 in worker_a._shared_topic_nonces().jittered

    shared_b = worker_b._shared_topic_nonces()
    assert shared_b is not worker_a._shared_topic_nonces()
    assert 7 not in shared_b.jittered

    assert await asyncio.wait_for(
        worker_b._apply_submission_jitter(worker_b._ctx, 7), timeout=2
    )
    assert slept_b == [pytest.approx(5.0, abs=0.5)]
    assert 7 in worker_b._jittered_nonces


def test_shared_topic_nonces_before_chain_resolution_uses_none_chain():
    client = MagicMock()
    client.network = MagicMock(chain_id=None)
    lock = asyncio.Lock()
    worker = AlloraWorker(
        use_case=_use_case_returning(_landed()),
        client=client,
        address="allo1test",
        topic_id=1,
        lock=lock,
        submission_jitter_secs=0,
    )

    assert worker._chain_id is None
    shared = worker._shared_topic_nonces()

    assert shared is not None
    assert (None, "allo1test", "inferer", 1) in worker_mod._SHARED_LOCK_NONCES[lock]
    assert worker_mod._SHARED_LOCK_NONCES[lock][
        (None, "allo1test", "inferer", 1)
    ] is shared


@pytest.mark.asyncio
async def test_shared_lock_prevents_duplicate_broadcast_across_same_topic_workers(
    monkeypatch,
):
    shared_lock = asyncio.Lock()
    use_case_a = _use_case_returning(_landed())
    use_case_b = _use_case_returning(_landed())
    worker_a = _worker(use_case_a, submission_jitter_secs=5, lock=shared_lock)
    worker_b = _worker(use_case_b, submission_jitter_secs=5, lock=shared_lock)
    _neutralize(worker_a, monkeypatch)
    _neutralize(worker_b, monkeypatch)
    started_a, finish_a = _controlled_sleep(worker_a, monkeypatch)
    _controlled_sleep(worker_b, monkeypatch)

    task_a = asyncio.create_task(worker_a._maybe_submit(worker_a._ctx, 7))
    await asyncio.wait_for(started_a.wait(), timeout=2)

    # Second worker sharing the same lock, wallet, role, and topic must not
    # claim or broadcast the nonce while the first is sleeping.
    await asyncio.wait_for(worker_b._maybe_submit(worker_b._ctx, 7), timeout=2)
    use_case_b.submit.assert_not_awaited()

    finish_a.set()
    await asyncio.wait_for(task_a, timeout=2)
    assert use_case_a.submit.await_count == 1

    # Once submitted, the sibling worker still sees it as submitted.
    await asyncio.wait_for(worker_b._maybe_submit(worker_b._ctx, 7), timeout=2)
    use_case_b.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_lock_skips_jittered_submit_after_non_jitter_sibling_submits(
    monkeypatch,
):
    shared_lock = asyncio.Lock()
    use_case_jitter = _use_case_returning(_landed())
    use_case_immediate = _use_case_returning(_landed())
    worker_jitter = _worker(use_case_jitter, submission_jitter_secs=5, lock=shared_lock)
    worker_immediate = _worker(
        use_case_immediate, submission_jitter_secs=0, lock=shared_lock
    )
    _neutralize(worker_jitter, monkeypatch)
    _neutralize(worker_immediate, monkeypatch)
    started, finish = _controlled_sleep(worker_jitter, monkeypatch)

    task = asyncio.create_task(worker_jitter._maybe_submit(worker_jitter._ctx, 7))
    await asyncio.wait_for(started.wait(), timeout=2)

    await asyncio.wait_for(worker_immediate._maybe_submit(worker_immediate._ctx, 7), timeout=2)
    assert use_case_immediate.submit.await_count == 1

    finish.set()
    await asyncio.wait_for(task, timeout=2)
    use_case_jitter.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_shared_lock_does_not_block_different_topics_roles_or_chains(monkeypatch):
    shared_lock = asyncio.Lock()
    use_case_infer = _use_case_returning(_landed())
    use_case_forecast = _use_case_returning(_landed())
    use_case_forecast.name.return_value = "forecaster"
    use_case_other_topic = _use_case_returning(_landed())
    use_case_other_chain = _use_case_returning(_landed())

    worker_infer = _worker(
        use_case_infer, submission_jitter_secs=5, lock=shared_lock, topic_id=1
    )
    worker_forecast = _worker(
        use_case_forecast, submission_jitter_secs=0, lock=shared_lock, topic_id=1
    )
    worker_other_topic = _worker(
        use_case_other_topic, submission_jitter_secs=0, lock=shared_lock, topic_id=2
    )
    worker_other_chain = _worker(
        use_case_other_chain, submission_jitter_secs=0, lock=shared_lock, topic_id=1
    )
    for w in (worker_infer, worker_forecast, worker_other_topic):
        _neutralize(w, monkeypatch)
        w._chain_id = "allora-testnet-1"
    _neutralize(worker_other_chain, monkeypatch)
    worker_other_chain._chain_id = "allora-mainnet-1"
    started, finish = _controlled_sleep(worker_infer, monkeypatch)

    task = asyncio.create_task(worker_infer._maybe_submit(worker_infer._ctx, 7))
    await asyncio.wait_for(started.wait(), timeout=2)

    await asyncio.wait_for(worker_forecast._maybe_submit(worker_forecast._ctx, 7), timeout=2)
    await asyncio.wait_for(
        worker_other_topic._maybe_submit(worker_other_topic._ctx, 7), timeout=2
    )
    await asyncio.wait_for(
        worker_other_chain._maybe_submit(worker_other_chain._ctx, 7), timeout=2
    )
    finish.set()
    await asyncio.wait_for(task, timeout=2)

    assert use_case_infer.submit.await_count == 1
    assert use_case_forecast.submit.await_count == 1
    assert use_case_other_topic.submit.await_count == 1
    assert use_case_other_chain.submit.await_count == 1


@pytest.mark.asyncio
async def test_constructor_resolves_env_jitter(monkeypatch):
    monkeypatch.setenv("SUBMISSION_JITTER", "1.5")
    worker = _worker(_use_case_returning(_landed()), submission_jitter_secs=None)
    assert worker.submission_jitter_secs == 1.5

    worker = _worker(_use_case_returning(_landed()), submission_jitter_secs=0)
    assert worker.submission_jitter_secs == 0.0