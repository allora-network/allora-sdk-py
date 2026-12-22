"""Behavioral tests for AlloraWorker._ensure_initialized resilience."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from allora_sdk.worker.worker import AlloraWorker, DEFAULT_POLLING_INTERVAL_SECS


class _TransientError(Exception):
    pass


def _make_worker(
    *,
    chain_id_failures: int = 0,
    topic_failures: int = 0,
    balance_fails: bool = False,
    window_blocks: int = 10,
) -> tuple[AlloraWorker, dict[str, int]]:
    counts = {"chain_id": 0, "topic": 0, "balance": 0}

    async def raise_for_chain_id_mismatch() -> str:
        counts["chain_id"] += 1
        if counts["chain_id"] <= chain_id_failures:
            raise _TransientError("chain unreachable")
        return "allora-testnet-1"

    async def get_topic(_req):
        counts["topic"] += 1
        if counts["topic"] <= topic_failures:
            raise _TransientError("topic query failed")
        return MagicMock(topic=MagicMock(metadata="test topic", worker_submission_window=window_blocks))

    async def get_balance(_req):
        counts["balance"] += 1
        if balance_fails:
            raise _TransientError("balance query failed")
        return MagicMock(balance=MagicMock(amount=str(10**18)))

    client = MagicMock()
    client.raise_for_chain_id_mismatch = raise_for_chain_id_mismatch
    client.emissions.query.get_topic = get_topic
    client.bank.query.balance = get_balance
    client.network = MagicMock(forge_url=None)

    use_case = MagicMock()
    use_case.name.return_value = "inferer"

    worker = AlloraWorker(
        use_case=use_case,
        client=client,
        address="allo1test",
        topic_id=92,
        show_banner=False,
        auto_fund=False,
    )
    return worker, counts


@pytest.mark.asyncio
async def test_failed_chain_id_check_is_retried_until_success() -> None:
    worker, counts = _make_worker(chain_id_failures=1)

    with pytest.raises(_TransientError):
        await worker._ensure_initialized()
    assert not worker._initialized

    await worker._ensure_initialized()
    assert worker._initialized
    assert counts["chain_id"] == 2
    assert worker.polling_interval == 20


@pytest.mark.asyncio
async def test_concurrent_init_runs_chain_id_check_once() -> None:
    worker, counts = _make_worker()
    await asyncio.gather(*(worker._ensure_initialized() for _ in range(5)))
    assert counts["chain_id"] == 1
    assert counts["topic"] == 1


@pytest.mark.asyncio
async def test_transient_topic_query_failure_retries_polling_derivation() -> None:
    worker, counts = _make_worker(topic_failures=1, window_blocks=10)

    await worker._ensure_initialized()
    assert worker._initialized
    assert not worker._polling_interval_derived
    assert worker.polling_interval == DEFAULT_POLLING_INTERVAL_SECS

    await worker._ensure_initialized()
    assert worker._polling_interval_derived
    assert worker.polling_interval == 20
    assert counts["chain_id"] == 1
    assert counts["topic"] >= 2


@pytest.mark.asyncio
async def test_optional_balance_failure_does_not_block_startup() -> None:
    worker, _ = _make_worker(balance_fails=True)
    await worker._ensure_initialized()
    assert worker._initialized
    assert worker._polling_interval_derived
