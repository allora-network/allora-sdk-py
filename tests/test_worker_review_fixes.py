from __future__ import annotations

from unittest.mock import Mock

import pytest

from allora_sdk.worker.context import RunContext
from allora_sdk.worker.utils import make_reputer_function


@pytest.mark.asyncio
async def test_make_reputer_function_uses_single_entry_topic_nonce_cache() -> None:
    calls: list[tuple[int, int]] = []

    async def gt_fn(ctx: RunContext) -> float:
        calls.append((ctx.topic_id, ctx.nonce))
        return float(len(calls))

    rep_fn = make_reputer_function(gt_fn, lambda truth, prediction: truth + prediction, log_loss=False)
    client = Mock()

    await rep_fn(RunContext(client=client, topic_id=1, nonce=10), {"y": 1.0})
    await rep_fn(RunContext(client=client, topic_id=1, nonce=10), {"y": 2.0})
    await rep_fn(RunContext(client=client, topic_id=2, nonce=10), {"y": 3.0})
    await rep_fn(RunContext(client=client, topic_id=1, nonce=10), {"y": 4.0})

    assert calls == [(1, 10), (2, 10), (1, 10)]


