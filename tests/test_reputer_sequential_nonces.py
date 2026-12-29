"""Reputer nonces are submitted one at a time, oldest first.

The chain stores one loss bundle per (topic, reputer) without a nonce and
closing a nonce consumes and wipes it. When two reputer windows are open at
once, only the oldest may be submitted; a newer one must wait for it to close.
"""

from __future__ import annotations

import logging
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from allora_sdk.rpc_client.protos.emissions.v10 import EventWorkerSubmissionWindowOpened
from allora_sdk.rpc_client.tx_manager import TxError
from allora_sdk.utils import Context
from allora_sdk.worker.reputer import Reputer
from allora_sdk.worker.types import (
    AlreadySubmittedError,
    SupportsSequentialNonces,
    UseCase,
    WorkerResult,
    use_case_requires_sequential_nonces,
)
from allora_sdk.worker.worker import AlloraWorker, POLLS_PER_WINDOW


def make_mock_use_case(sequential: bool) -> MagicMock:
    """A mock use case whose nonce policy is explicit.

    A bare MagicMock answers every method with another truthy mock, which
    silently selects the sequential branch. Tests must choose the policy.
    """
    use_case = MagicMock()
    use_case.requires_sequential_nonces.return_value = sequential
    return use_case


class _UseCaseWithoutSequentialNonces:
    """A third-party use case written before requires_sequential_nonces existed."""

    def __init__(self, open_nonces: set[int], submit_result: Exception) -> None:
        self._open_nonces = set(open_nonces)
        self._submit_result = submit_result
        self.submitted: list[int] = []

    def name(self) -> str:
        return "third-party"

    def submission_window_event_type(self) -> type[EventWorkerSubmissionWindowOpened]:
        return EventWorkerSubmissionWindowOpened

    async def initialize(self) -> bool:
        return True

    async def worker_is_whitelisted(self) -> bool:
        return True

    async def get_unfulfilled_nonces(self) -> set[int]:
        return set(self._open_nonces)

    async def submit(self, nonce: int, account_seq: int | None) -> WorkerResult[float] | TxError | Exception:
        self.submitted.append(nonce)
        return self._submit_result


# Checked by mypy: the base protocol must not demand the optional capability.
_legacy_implements: type[UseCase[EventWorkerSubmissionWindowOpened, float]] = _UseCaseWithoutSequentialNonces


class _DelegatingUseCase:
    """A wrapper that forwards everything to the use case it decorates."""

    def __init__(self, inner: object) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def _worker_for(use_case):
    client = MagicMock()
    client.bank.query.balance = AsyncMock(return_value=MagicMock(balance=MagicMock(amount="1000000000")))
    client.auth.query.account_info = AsyncMock(return_value=MagicMock(info=MagicMock(sequence=7)))
    client.network = MagicMock(faucet_url=None, forge_url=None)

    worker = AlloraWorker(use_case=use_case, client=client, address="allo1test", topic_id=69, polling_interval=999)
    worker._initialized = True
    worker._chain_id = "allora-testnet-1"
    worker._ctx = Context()
    return worker, use_case


def _make_worker(open_nonces, submit_result=None, query_error=None, *, sequential=True):
    use_case = make_mock_use_case(sequential)
    use_case.name.return_value = "reputer"
    use_case.worker_is_whitelisted = AsyncMock(return_value=True)
    if query_error is not None:
        use_case.get_unfulfilled_nonces = AsyncMock(side_effect=query_error)
    else:
        use_case.get_unfulfilled_nonces = AsyncMock(return_value=set(open_nonces))
    use_case.submit = AsyncMock(return_value=submit_result or Exception("stop after submit"))
    return _worker_for(use_case)


class TestReputerSequentialNonces:
    @pytest.mark.asyncio
    async def test_two_open_windows_submit_only_the_oldest(self):
        worker, use_case = _make_worker(open_nonces={1000, 1100})
        await worker._maybe_submit_impl(worker._ctx)
        assert [c.args[0] for c in use_case.submit.await_args_list] == [1000]

    @pytest.mark.asyncio
    async def test_newer_window_waits_while_submitted_older_nonce_is_open(self):
        worker, use_case = _make_worker(open_nonces={1000, 1100})
        worker.submitted_nonces.add(1000)
        await worker._maybe_submit_impl(worker._ctx)
        use_case.submit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_blocked_oldest_logs_once_then_warns(self, caplog):
        worker, use_case = _make_worker(open_nonces={1000, 1100})
        worker.submitted_nonces.add(1000)

        with caplog.at_level(logging.INFO, logger="allora_sdk"):
            for _ in range(2 * POLLS_PER_WINDOW + 2):
                await worker._maybe_submit_impl(worker._ctx)

        wait_infos = [
            r for r in caplog.records
            if r.levelno == logging.INFO and "waiting for nonce 1000 to close" in r.getMessage()
        ]
        warnings = [
            r for r in caplog.records
            if r.levelno == logging.WARNING and "blocked on nonce 1000" in r.getMessage()
        ]
        assert len(wait_infos) == 1
        assert len(warnings) == 1
        assert "69" in warnings[0].getMessage()
        assert str(2 * POLLS_PER_WINDOW + 1) in warnings[0].getMessage()
        use_case.submit.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "interruption",
        [
            pytest.param({"return_value": set()}, id="no-open-nonces"),
            pytest.param({"return_value": {1000}}, id="no-newer-nonce"),
            pytest.param({"return_value": {900, 1000, 1100}}, id="unhandled-oldest-submitted"),
            pytest.param({"side_effect": RuntimeError("rpc down")}, id="query-failed"),
        ],
    )
    async def test_interrupted_wait_starts_a_new_blocking_episode(self, interruption, caplog):
        worker, use_case = _make_worker(open_nonces={1000, 1100})
        worker.submitted_nonces.add(1000)
        blocked_query = use_case.get_unfulfilled_nonces

        async def run_blocked_cycles(count: int) -> int:
            """Run blocked cycles and return how many stall warnings they logged."""
            caplog.clear()
            use_case.get_unfulfilled_nonces = blocked_query
            for _ in range(count):
                await worker._maybe_submit_impl(worker._ctx)
            return sum("blocked on nonce 1000" in r.getMessage() for r in caplog.records)

        async def interrupt() -> None:
            use_case.get_unfulfilled_nonces = AsyncMock(**interruption)
            await worker._maybe_submit_impl(worker._ctx)
            worker.submitted_nonces.discard(900)

        threshold = 2 * POLLS_PER_WINDOW + 1
        with caplog.at_level(logging.INFO, logger="allora_sdk"):
            assert await run_blocked_cycles(threshold - 1) == 0
            await interrupt()
            # The earlier cycles must not count towards this episode.
            assert await run_blocked_cycles(threshold - 1) == 0
            assert await run_blocked_cycles(1) == 1
            await interrupt()
            # The earlier warning must not suppress this episode's own.
            assert await run_blocked_cycles(threshold) == 1

    @pytest.mark.asyncio
    async def test_newer_window_submitted_once_older_nonce_closed(self):
        worker, use_case = _make_worker(open_nonces={1100})
        worker.submitted_nonces.add(1000)
        await worker._maybe_submit_impl(worker._ctx)
        assert [c.args[0] for c in use_case.submit.await_args_list] == [1100]

    @pytest.mark.asyncio
    async def test_window_opened_event_does_not_bypass_open_older_nonce(self):
        worker, use_case = _make_worker(open_nonces={1000, 1100})
        worker.submitted_nonces.add(1000)
        await worker._maybe_submit_impl(worker._ctx, nonce=1100)
        use_case.submit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stale_window_opened_event_does_not_suppress_current_oldest(self):
        # The event was queued while an earlier submit held the lock; nonce
        # 1000's window has closed since, and the query only reports 1100.
        worker, use_case = _make_worker(open_nonces={1100})
        worker.submitted_nonces.add(1000)
        await worker._maybe_submit_impl(worker._ctx, nonce=1000)
        assert [c.args[0] for c in use_case.submit.await_args_list] == [1100]

    @pytest.mark.asyncio
    async def test_window_opened_event_submits_when_it_is_the_oldest(self):
        worker, use_case = _make_worker(open_nonces=set())
        await worker._maybe_submit_impl(worker._ctx, nonce=1100)
        assert [c.args[0] for c in use_case.submit.await_args_list] == [1100]

    @pytest.mark.asyncio
    async def test_unknown_open_nonces_skips_the_cycle(self):
        worker, use_case = _make_worker(open_nonces=set(), query_error=RuntimeError("rpc down"))
        await worker._maybe_submit_impl(worker._ctx, nonce=1100)
        use_case.submit.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sequential", [True, False])
    async def test_open_handled_nonce_older_than_a_day_is_not_resubmitted(self, sequential):
        worker, use_case = _make_worker(open_nonces={1000}, sequential=sequential)
        two_days_ago = time.time() - 2 * 24 * 60 * 60
        worker.submitted_nonces.add(900, timestamp=two_days_ago)
        worker.submitted_nonces.add(1000, timestamp=two_days_ago)

        await worker._maybe_submit_impl(worker._ctx)

        use_case.submit.assert_not_awaited()
        assert 1000 in worker.submitted_nonces
        assert 900 not in worker.submitted_nonces, "closed nonces must still expire"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("sequential", [True, False])
    async def test_failed_query_does_not_expire_handled_nonces(self, sequential):
        worker, use_case = _make_worker(
            open_nonces=set(), query_error=RuntimeError("rpc down"), sequential=sequential
        )
        worker.submitted_nonces.add(1000, timestamp=time.time() - 2 * 24 * 60 * 60)

        await worker._maybe_submit_impl(worker._ctx, nonce=1000)

        use_case.submit.assert_not_awaited()
        assert 1000 in worker.submitted_nonces

    @pytest.mark.asyncio
    async def test_policy_is_resolved_once_per_cycle(self):
        worker, use_case = _make_worker(open_nonces={1000, 1100})
        await worker._maybe_submit_impl(worker._ctx)
        use_case.requires_sequential_nonces.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_non_sequential_query_failure_still_submits_event_nonce(self):
        worker, use_case = _make_worker(
            open_nonces=set(), query_error=RuntimeError("rpc down"), sequential=False
        )
        await worker._maybe_submit_impl(worker._ctx, nonce=1100)
        assert [c.args[0] for c in use_case.submit.await_args_list] == [1100]

    @pytest.mark.asyncio
    async def test_given_up_oldest_nonce_blocks_newer_until_it_closes(self):
        # A rejected submission for 1000 marks it as handled; 1100 still has
        # to wait for 1000 to close.
        worker, use_case = _make_worker(
            open_nonces={1000, 1100},
            submit_result=AlreadySubmittedError(codespace="emissions", code=78, tx_hash="", message="once per window"),
        )
        await worker._maybe_submit_impl(worker._ctx)
        assert [c.args[0] for c in use_case.submit.await_args_list] == [1000]
        assert 1000 in worker.submitted_nonces
        use_case.submit.reset_mock()
        await worker._maybe_submit_impl(worker._ctx)
        use_case.submit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_use_case_without_sequential_method_defaults_to_parallel(self):
        use_case = _UseCaseWithoutSequentialNonces(
            open_nonces={1000, 1100}, submit_result=Exception("stop after submit")
        )
        worker, use_case = _worker_for(use_case)
        await worker._maybe_submit_impl(worker._ctx, nonce=1200)
        assert use_case.submitted == [1000, 1100, 1200]

    @pytest.mark.asyncio
    async def test_typed_legacy_use_case_works_through_the_worker(self) -> None:
        legacy = _UseCaseWithoutSequentialNonces(
            open_nonces={1000, 1100}, submit_result=Exception("stop after submit")
        )
        use_case: UseCase[EventWorkerSubmissionWindowOpened, float] = legacy
        assert not isinstance(use_case, SupportsSequentialNonces)
        assert use_case_requires_sequential_nonces(use_case) is False

        client = MagicMock()
        client.network = MagicMock(faucet_url=None, forge_url=None)
        worker = AlloraWorker(use_case=use_case, client=client, address="allo1test", topic_id=69)
        worker._initialized = True
        ctx = worker._ctx = Context()

        await worker._maybe_submit(ctx)
        assert legacy.submitted == [1000, 1100]

    def test_delegating_wrapper_keeps_the_wrapped_policy(self):
        reputer = Reputer(wallet=MagicMock(), client=MagicMock(), topic_id=69, reputer_fn=lambda ctx, v: 0.0)
        assert use_case_requires_sequential_nonces(_DelegatingUseCase(reputer)) is True

    def test_reputer_declares_sequential_nonces(self):
        reputer = Reputer(wallet=MagicMock(), client=MagicMock(), topic_id=69, reputer_fn=lambda ctx, v: 0.0)
        assert reputer.requires_sequential_nonces() is True
