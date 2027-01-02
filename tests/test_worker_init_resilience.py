"""Startup must be retryable, and must not deadlock.

`_ensure_initialized` performs one-time setup. Recording success before that
setup has happened turns any transient failure into a permanent one. Guarding it
with a lock fixes that but introduces a second hazard: `_log_balance` and
`_maybe_faucet_request` call back into `_ensure_initialized`, and asyncio.Lock
is not reentrant, so a naive lock deadlocks every startup.

These tests deliberately exercise the real re-entrant methods rather than
stubbing them. Stubbing those two is what hid the deadlock the first time.
Every drive is bounded so a hang fails the test instead of stalling the suite.
"""

import asyncio
import types

import pytest

from allora_sdk.worker.worker import AlloraWorker, DEFAULT_POLLING_INTERVAL_SECS

TIMEOUT = 5.0


class _Boom(Exception):
    pass


def _worker(fail_times: int = 0):
    """A worker whose chain-id check fails the first `fail_times` calls.

    `_log_balance` and `_maybe_faucet_request` keep their real re-entrant call
    into `_ensure_initialized`; only the chain I/O beneath them is stubbed.
    """
    w = object.__new__(AlloraWorker)
    w._initialized = False
    w._init_lock = asyncio.Lock()
    w._startup_tasks = set()
    w._optional_steps_completed = set()
    w._optional_steps_done = False
    w._optional_steps_running = False
    w._optional_steps_attempted = False
    w._startup_retry_task = None
    w._jitter_tasks = set()
    w._faucet_task = None
    w._faucet_not_before = 0.0
    w._faucet_disabled = False
    w._faucet_waiting_cooldown = False
    w._faucet_lock = asyncio.Lock()
    w._faucet_io_futures = set()
    w._shutting_down = False
    w._polling_interval_derived = False
    w.topic_id = 1
    w.polling_interval = DEFAULT_POLLING_INTERVAL_SECS
    w._explicit_polling_interval = None
    w.block_duration_secs = 6.0
    w.show_banner = False
    w.address = "allo1test"
    w.api_key = None
    w.calls = {"chain_id": 0, "balance": 0, "faucet": 0}

    async def raise_for_chain_id_mismatch():
        w.calls["chain_id"] += 1
        if w.calls["chain_id"] <= fail_times:
            raise _Boom("transient chain failure")
        return "allora-x-1"

    w.client = types.SimpleNamespace(raise_for_chain_id_mismatch=raise_for_chain_id_mismatch)

    async def _log_balance():
        # the real method re-enters _ensure_initialized; keep that behaviour
        await w._ensure_initialized()
        w.calls["balance"] += 1

    async def _maybe_faucet_request():
        await w._ensure_initialized()
        w.calls["faucet"] += 1

    async def _noop(*a, **k):
        return None

    w._derive_polling_interval = _noop
    w._show_banner = _noop
    w._log_balance = _log_balance
    w._maybe_faucet_request = _maybe_faucet_request
    return w


def _run(coro):
    async def bounded():
        return await asyncio.wait_for(coro, timeout=TIMEOUT)

    return asyncio.run(bounded())


def test_startup_does_not_deadlock_on_reentrant_calls():
    """The steps inside init call back into it. A non-reentrant lock held across
    them hangs every worker at startup."""
    w = _worker()
    try:
        _run(w._ensure_initialized())
    except asyncio.TimeoutError:
        pytest.fail("startup deadlocked: a nested _ensure_initialized blocked on the lock")
    assert w._initialized is True
    assert w.calls == {"chain_id": 1, "balance": 1, "faucet": 1}


def test_failed_init_is_retried_not_recorded_as_done():
    """A raise during startup must leave the worker uninitialised so the next
    call tries again, rather than silently skipping all setup forever."""
    w = _worker(fail_times=1)

    with pytest.raises(_Boom):
        _run(w._ensure_initialized())
    assert w._initialized is False, "failed init was recorded as complete"
    assert w._startup_tasks == set(), "re-entrancy marker leaked after a failure"

    _run(w._ensure_initialized())
    assert w._initialized is True
    assert w.calls["chain_id"] == 2


def test_successful_init_runs_once():
    w = _worker()
    _run(w._ensure_initialized())
    _run(w._ensure_initialized())
    assert w.calls["chain_id"] == 1


def test_concurrent_callers_initialise_once():
    """Setting the flag at the end opens a race the lock has to close."""
    w = _worker()

    async def drive():
        await asyncio.wait_for(
            asyncio.gather(*(w._ensure_initialized() for _ in range(5))), timeout=TIMEOUT
        )

    try:
        asyncio.run(drive())
    except asyncio.TimeoutError:
        pytest.fail("concurrent startup deadlocked")
    assert w.calls["chain_id"] == 1, f"initialised {w.calls['chain_id']} times"


def test_slow_optional_steps_do_not_block_other_callers():
    """The faucet cycle can await minutes of polling. Holding the init lock
    across it would stall every concurrent caller -- including a submission
    window opening in the meantime, which is the failure this PR removes.

    So the lock must cover only chain id and polling derivation; banner,
    balance and faucet run outside it.
    """
    w = _worker()
    released = asyncio.Event()
    other_finished = []

    async def slow_faucet():
        await w._ensure_initialized()          # real re-entrant call
        released.set()
        await asyncio.sleep(0.3)               # stands in for the faucet wait
        w.calls["faucet"] += 1

    w._maybe_faucet_request = slow_faucet

    async def drive():
        init = asyncio.create_task(w._ensure_initialized())
        await asyncio.wait_for(released.wait(), timeout=TIMEOUT)
        # while the faucet is still waiting, another caller must get through
        await asyncio.wait_for(w._ensure_initialized(), timeout=0.1)
        other_finished.append(True)
        await asyncio.wait_for(init, timeout=TIMEOUT)

    try:
        asyncio.run(drive())
    except asyncio.TimeoutError:
        pytest.fail("a concurrent caller was blocked by the slow optional steps")

    assert other_finished == [True]
    assert w._initialized is True


def test_essential_steps_still_happen_before_init_is_recorded():
    """Narrowing the lock must not mark the worker ready before the chain id
    and polling interval are actually resolved."""
    w = _worker()
    seen = {}

    async def derive():
        seen["initialized_during_derive"] = w._initialized
        return None

    w._derive_polling_interval = derive
    _run(w._ensure_initialized())

    assert seen["initialized_during_derive"] is False, (
        "worker was marked initialised before the polling interval was derived"
    )
    assert w._initialized is True


def test_optional_step_failure_does_not_fail_startup(caplog):
    """These steps run after `_initialized` is set, so a raise would fail the
    caller while every later call skips startup -- a transient balance query
    would present as a permanently broken worker."""
    import logging

    w = _worker()

    async def boom():
        raise RuntimeError("balance query failed")

    w._log_balance = boom

    with caplog.at_level(logging.WARNING):
        _run(w._ensure_initialized())

    assert w._initialized is True
    assert any("Optional startup step" in r.getMessage() for r in caplog.records), \
        [r.getMessage() for r in caplog.records]


def test_a_failing_step_does_not_stop_the_ones_after_it():
    """Each optional step is independent; one failing must not skip the rest."""
    w = _worker()
    ran = []

    async def boom():
        ran.append("banner-attempted")
        raise RuntimeError("banner failed")

    async def later():
        ran.append("faucet")

    w._show_banner = lambda *a, **k: boom()
    w._maybe_faucet_request = later

    _run(w._ensure_initialized())
    assert "faucet" in ran, f"a later step was skipped after an earlier failure: {ran}"


def test_essential_failure_still_propagates():
    """The tolerance must not extend to the steps inside the lock: a chain-id
    failure has to surface and leave the worker uninitialised."""
    w = _worker(fail_times=1)
    with pytest.raises(_Boom):
        _run(w._ensure_initialized())
    assert w._initialized is False


def test_cancelled_optional_phase_is_retried_by_the_next_caller():
    """`_initialized` is set before the optional steps run, so a cancellation
    mid-phase would otherwise abandon them permanently -- on testnet that
    silently skips the faucet and the worker never gets funded."""
    w = _worker()
    started = asyncio.Event()

    async def slow_faucet():
        started.set()
        await asyncio.sleep(10)          # cancelled before this completes
        w.calls["faucet"] += 1

    w._maybe_faucet_request = slow_faucet

    async def drive():
        t = asyncio.create_task(w._ensure_initialized())
        await asyncio.wait_for(started.wait(), timeout=TIMEOUT)
        t.cancel()
        try:
            await t
        except asyncio.CancelledError:
            pass
        assert w.calls["faucet"] == 0, "faucet should not have completed"
        assert w._optional_steps_done is False, "phase wrongly marked complete"

        # a later caller must retry the abandoned steps
        async def quick_faucet():
            w.calls["faucet"] += 1

        w._maybe_faucet_request = quick_faucet
        await asyncio.wait_for(w._ensure_initialized(), timeout=TIMEOUT)

    asyncio.run(drive())
    assert w.calls["faucet"] == 1, "the cancelled optional phase was never retried"


def test_second_caller_does_not_queue_behind_a_slow_optional_phase():
    """The optional phase is guarded by a flag, not a lock: a caller arriving
    while the faucet is polling returns at once instead of waiting minutes."""
    w = _worker()
    started = asyncio.Event()

    async def slow_faucet():
        started.set()
        await asyncio.sleep(0.4)
        w.calls["faucet"] += 1

    w._maybe_faucet_request = slow_faucet

    async def drive():
        t = asyncio.create_task(w._ensure_initialized())
        await asyncio.wait_for(started.wait(), timeout=TIMEOUT)
        await asyncio.wait_for(w._ensure_initialized(), timeout=0.1)   # must not block
        await asyncio.wait_for(t, timeout=TIMEOUT)

    try:
        asyncio.run(drive())
    except asyncio.TimeoutError:
        pytest.fail("second caller queued behind the slow optional phase")
    assert w.calls["faucet"] == 1, "optional steps ran more than once"


def test_failed_derivation_is_retried_on_a_later_cycle():
    """A transient topic query leaves the interval on the 120s fallback. Without
    a retry the worker keeps that for its lifetime and polls straight past a
    short submission window -- the failure this PR exists to remove."""
    w = _worker()
    attempts = []

    async def derive_fails():
        attempts.append("fail")
        return None                      # mirrors the caught-exception path

    async def derive_succeeds():
        attempts.append("ok")
        w._polling_interval_derived = True
        w.polling_interval = 18
        return None

    w._derive_polling_interval = derive_fails
    _run(w._ensure_initialized())
    assert w._initialized is True
    assert w._polling_interval_derived is False, "unresolved derivation marked as done"
    assert w.polling_interval == DEFAULT_POLLING_INTERVAL_SECS

    w._derive_polling_interval = derive_succeeds
    _run(w._ensure_initialized())        # the next submission cycle
    assert attempts == ["fail", "ok"], attempts
    assert w.polling_interval == 18, "the retry did not take effect"


def test_resolved_derivation_is_not_repeated():
    """Once resolved, the interval must not be re-derived on every cycle."""
    w = _worker()
    calls = []

    async def derive():
        calls.append(1)
        w._polling_interval_derived = True
        return None

    w._derive_polling_interval = derive
    _run(w._ensure_initialized())
    _run(w._ensure_initialized())
    _run(w._ensure_initialized())
    assert calls == [1], f"derivation ran {len(calls)} times"


def test_concurrent_retries_derive_once():
    """Several callers arriving while the interval is still unresolved must not
    each fire their own topic lookup."""
    w = _worker()
    calls = []

    async def derive_fails():
        return None

    w._derive_polling_interval = derive_fails
    _run(w._ensure_initialized())
    assert w._polling_interval_derived is False

    async def derive_slow():
        calls.append(1)
        await asyncio.sleep(0.05)
        w._polling_interval_derived = True
        return None

    w._derive_polling_interval = derive_slow

    async def drive():
        await asyncio.wait_for(
            asyncio.gather(*(w._ensure_initialized() for _ in range(5))), timeout=TIMEOUT
        )

    asyncio.run(drive())
    assert calls == [1], f"derivation retried {len(calls)} times concurrently"


def test_a_failed_optional_step_is_retried_by_the_next_caller():
    """A failed step must not be treated as a completed one.

    Cancellation is already retried; a transient failure was not — the flag was
    set unconditionally after the loop, so a faucet 5xx or a balance blip left a
    worker permanently unfunded for the process lifetime behind one warning.
    """
    w = _worker()
    calls = {"balance": 0}

    async def flaky_balance():
        calls["balance"] += 1
        if calls["balance"] == 1:
            raise RuntimeError("transient balance failure")

    w._log_balance = flaky_balance

    _run(w._ensure_initialized())
    assert calls["balance"] == 1
    assert w._optional_steps_done is False, "a failed step was marked complete"

    _run(w._ensure_initialized())
    assert calls["balance"] == 2, "the failed step was never retried"
    assert w._optional_steps_done is True


def test_steps_that_succeeded_are_not_repeated_on_retry():
    """Only the failed step is retried; the rest must not run twice.

    Otherwise one flaky step would re-request the faucet on every cycle.
    """
    w = _worker()
    calls = {"faucet": 0, "balance": 0}

    async def ok_faucet():
        calls["faucet"] += 1

    async def flaky_balance():
        calls["balance"] += 1
        if calls["balance"] == 1:
            raise RuntimeError("transient balance failure")

    w._maybe_faucet_request = ok_faucet
    w._log_balance = flaky_balance

    _run(w._ensure_initialized())
    _run(w._ensure_initialized())

    assert calls["balance"] == 2, "the failed step should have been retried"
    assert calls["faucet"] == 1, (
        "a step that already succeeded ran again; a flaky sibling would re-request "
        "the faucet on every cycle"
    )


def test_faucet_exhaustion_is_not_recorded_as_success():
    """A faucet that gives up must not mark its step complete.

    It retries internally and previously fell out of the loop returning None,
    which is indistinguishable from 'funded' to the caller — so the worker
    stayed unfunded for the process lifetime with no further attempt.
    """
    w = _worker()
    attempts = {"n": 0}

    async def exhausted_faucet():
        attempts["n"] += 1
        raise RuntimeError("faucet request failed after 5 attempts")

    w._maybe_faucet_request = exhausted_faucet

    _run(w._ensure_initialized())
    assert "faucet" not in w._optional_steps_completed, (
        "an exhausted faucet was recorded as a completed step"
    )
    assert w._optional_steps_done is False

    _run(w._ensure_initialized())
    assert attempts["n"] == 2, "funding was never retried"


def test_a_retrying_startup_step_does_not_block_the_submission_path():
    """`_ensure_initialized` runs on every poll and every window event.

    A failing faucet retries internally for minutes, so awaiting a *retry*
    there would push submissions past short windows. Only the first pass is
    awaited; later ones run detached.
    """
    w = _worker()
    started = asyncio.Event()
    release = asyncio.Event()
    finished = []

    async def slow_faucet():
        started.set()
        await release.wait()
        finished.append(1)
        raise RuntimeError("faucet still down")

    w._maybe_faucet_request = slow_faucet

    async def drive():
        # First pass: awaited, so let it fail fast.
        release.set()
        await w._ensure_initialized()
        assert "faucet" not in w._optional_steps_completed
        assert finished == [1]

        # Second pass: the step is slow now and must NOT be awaited.
        release.clear()
        started.clear()
        await asyncio.wait_for(w._ensure_initialized(), timeout=1.0)

        # The retry is in flight, but the caller already returned.
        await asyncio.wait_for(started.wait(), timeout=1.0)
        assert not finished[1:], "the caller waited for the retry to finish"

        # No try/except around drive(): a broad one would let a first-pass
        # regression raise the same error and route the test through its pass
        # path. The step's exception is caught and logged inside
        # _run_startup_steps, so the retry task completes normally.
        release.set()
        await asyncio.wait_for(w._startup_retry_task, timeout=1.0)
        assert finished == [1, 1], "the retry did not run to completion"
        assert "faucet" not in w._optional_steps_completed

    asyncio.run(drive())


def test_cleanup_cancels_an_in_flight_startup_retry():
    """A detached retry must not outlive the worker.

    The faucet step polls balance for minutes, so a retry left running after
    shutdown keeps issuing network requests against a stopped worker.
    """
    import types as _types

    w = _worker()
    started = asyncio.Event()
    cancelled = []

    async def hanging_faucet():
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise

    w._maybe_faucet_request = hanging_faucet
    w._subscription_ids = []
    w.client = _types.SimpleNamespace(
        events=_types.SimpleNamespace(unsubscribe=lambda _i: asyncio.sleep(0))
    )

    async def drive():
        w._optional_steps_attempted = True
        w._spawn_startup_step_retry(None)
        await asyncio.wait_for(started.wait(), timeout=1.0)

        ctx = _types.SimpleNamespace(cancel=lambda: None, cleanup=lambda: asyncio.sleep(0))
        await asyncio.wait_for(w._cleanup(ctx), timeout=2.0)

        assert cancelled == [1], "the in-flight retry was not cancelled"
        assert w._startup_retry_task is None

    asyncio.run(drive())


def test_no_replacement_retry_is_spawned_during_shutdown():
    """Cancelling the in-flight retry is not enough on its own.

    _cleanup cancels the task and then awaits ctx.cleanup(); a polling cycle or
    window event arriving in that gap would call _spawn_startup_step_retry and
    start a replacement that outlives the shutdown the cancel just performed.
    """
    import types as _types

    w = _worker()
    started = asyncio.Event()

    spawned_during_shutdown = []

    async def hanging_faucet():
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise

    w._maybe_faucet_request = hanging_faucet
    w._subscription_ids = []

    async def ctx_cleanup():
        # The window the guard exists for: the task handle has been cleared, so
        # nothing else stops a poller starting a replacement here.
        before = w._startup_retry_task
        w._spawn_startup_step_retry(None)
        if w._startup_retry_task is not before:
            spawned_during_shutdown.append("during-ctx-cleanup")

    w.client = _types.SimpleNamespace(
        events=_types.SimpleNamespace(unsubscribe=lambda _i: asyncio.sleep(0))
    )

    async def drive():
        w._optional_steps_attempted = True
        w._spawn_startup_step_retry(None)
        await asyncio.wait_for(started.wait(), timeout=1.0)

        ctx = _types.SimpleNamespace(cancel=lambda: None, cleanup=ctx_cleanup)
        await asyncio.wait_for(w._cleanup(ctx), timeout=2.0)

        assert not spawned_during_shutdown, (
            f"a replacement retry was started during shutdown: {spawned_during_shutdown}"
        )

    asyncio.run(drive())


def test_restarting_a_stopped_worker_re_enables_startup_retries():
    """`_shutting_down` latches on cleanup, so it has to be cleared on run().

    Otherwise a worker that is stopped and started again never retries its
    optional startup steps for the rest of the process lifetime.
    """
    w = _worker()
    w._shutting_down = True          # as _cleanup would have left it
    w._optional_steps_attempted = True

    async def drive():
        w._spawn_startup_step_retry(None)
        assert w._startup_retry_task is None, "guard should suppress while shutting down"

        # What run() does before initialising.
        w._shutting_down = False

        w._spawn_startup_step_retry(None)
        assert w._startup_retry_task is not None, (
            "a restarted worker never retries its startup steps"
        )
        await asyncio.wait_for(w._startup_retry_task, timeout=1.0)

    asyncio.run(drive())


def test_run_clears_the_shutdown_latch_before_initialising():
    """The test above simulates what run() does; this pins that run() does it.

    Driving run() for real needs a full worker, chain and event loop, so assert
    on its source instead: the reset must appear, and before the
    _ensure_initialized call, or the first pass is suppressed on a restart.
    """
    import inspect

    src = inspect.getsource(AlloraWorker.run)
    assert "self._shutting_down = False" in src, (
        "run() does not clear the shutdown latch; a restarted worker never "
        "retries its startup steps"
    )
    assert src.index("self._shutting_down = False") < src.index("_ensure_initialized"), (
        "the latch is cleared after initialisation, so the first pass still runs "
        "under it"
    )


def test_real_startup_steps_retry_transient_faucet_outcomes() -> None:
    """Composition test: real _run_startup_steps + real _maybe_faucet_request.

    Transient outcomes (503 UNAVAILABLE) must not mark the faucet startup step
    complete, must keep it pending through cooldown SKIPPED ticks, and must
    retry once the cooldown expires until FUNDED marks the step complete.
    """
    import json
    import time as _time
    from unittest.mock import AsyncMock, Mock, patch
    import requests as _requests

    client = Mock()
    client.network = Mock(forge_url="https://forge.example")
    client.raise_for_chain_id_mismatch = AsyncMock(return_value="allora-testnet-1")
    client.emissions = Mock()
    client.emissions.query = Mock()
    client.emissions.query.get_topic = AsyncMock(
        return_value=Mock(topic=Mock(worker_submission_window=20, metadata="test"))
    )
    balances = [0, 0, 0, 10**18]

    async def query_balance(_req):
        amount = balances.pop(0) if len(balances) > 1 else balances[0]
        return Mock(balance=Mock(amount=str(amount)))

    client.bank = Mock()
    client.bank.query = Mock()
    client.bank.query.balance = AsyncMock(side_effect=query_balance)

    w = AlloraWorker(
        use_case=Mock(),
        client=client,
        address="allo1test",
        api_key="forge_sk_test_123",
        topic_id=1,
        show_banner=False,
    )

    def http_resp(status: int, body: dict) -> _requests.Response:
        resp = _requests.Response()
        resp.status_code = status
        resp._content = json.dumps(body).encode()
        return resp

    responses = [
        http_resp(503, {"error": "out of funds"}),
        http_resp(202, {"id": "req-1"}),
    ]

    async def drive() -> None:
        with (
            patch("allora_sdk.worker.faucet.requests.post", side_effect=responses) as post_mock,
            patch("allora_sdk.worker.worker.asyncio.sleep", new=AsyncMock()),
        ):
            # Pass 1: 503 UNAVAILABLE leaves faucet pending, not completed.
            await w._ensure_initialized()
            assert "banner" in w._optional_steps_completed
            assert "balance" in w._optional_steps_completed
            assert "faucet" not in w._optional_steps_completed
            assert w._optional_steps_done is False
            assert post_mock.call_count == 1

            # Pass 2: while on cooldown, _maybe_faucet_request returns SKIPPED
            # without calling POST, and the step must STILL remain incomplete.
            await w._ensure_initialized()
            assert w._startup_retry_task is not None
            await w._startup_retry_task
            assert "faucet" not in w._optional_steps_completed
            assert w._optional_steps_done is False
            assert post_mock.call_count == 1

            # Pass 3: once cooldown expires, next startup retry posts again and completes.
            w._faucet_not_before = _time.time() - 1.0
            await w._ensure_initialized()
            assert w._startup_retry_task is not None
            await w._startup_retry_task
            assert "faucet" in w._optional_steps_completed
            assert w._optional_steps_done is True
            assert post_mock.call_count == 2

    asyncio.run(asyncio.wait_for(drive(), timeout=TIMEOUT))


@pytest.mark.parametrize(
    "status,body,api_key,expect_completed",
    [
        (404, {"error": "not found"}, "forge_sk_test_123", False),
        (202, {"id": "req-pending"}, "forge_sk_test_123", False),
        (401, {"error": "bad key"}, "forge_sk_test_123", True),
        (None, None, None, True),
    ],
)
def test_real_startup_steps_completion_rules_by_faucet_outcome(
    monkeypatch: pytest.MonkeyPatch,
    status: int | None,
    body: dict | None,
    api_key: str | None,
    expect_completed: bool,
) -> None:
    """Verify non-terminal outcomes stay pending while permanent disables complete."""
    import json
    from unittest.mock import AsyncMock, Mock, patch
    import requests as _requests

    monkeypatch.delenv("ALLORA_API_KEY", raising=False)
    client = Mock()
    client.network = Mock(forge_url="https://forge.example")
    client.raise_for_chain_id_mismatch = AsyncMock(return_value="allora-testnet-1")
    client.emissions = Mock()
    client.emissions.query = Mock()
    client.emissions.query.get_topic = AsyncMock(
        return_value=Mock(topic=Mock(worker_submission_window=20, metadata="test"))
    )
    client.bank = Mock()
    client.bank.query = Mock()
    client.bank.query.balance = AsyncMock(return_value=Mock(balance=Mock(amount="0")))

    w = AlloraWorker(
        use_case=Mock(),
        client=client,
        address="allo1test",
        api_key=api_key,
        topic_id=1,
        show_banner=False,
    )

    resp = _requests.Response()
    if status is not None:
        resp.status_code = status
        resp._content = json.dumps(body).encode()

    async def drive() -> None:
        with (
            patch("allora_sdk.worker.faucet.requests.post", return_value=resp),
            patch("allora_sdk.worker.faucet.requests.get", return_value=_requests.Response()),
            patch("allora_sdk.worker.worker.asyncio.sleep", new=AsyncMock()),
        ):
            await w._ensure_initialized()

    asyncio.run(asyncio.wait_for(drive(), timeout=TIMEOUT))
    assert ("faucet" in w._optional_steps_completed) is expect_completed
    assert w._optional_steps_done is expect_completed
