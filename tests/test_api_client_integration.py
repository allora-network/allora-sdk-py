"""Live smoke tests for Forge API Gateway.

Skip unless ALLORA_API_KEY is set (forge_sk_…).

Optional override:
  ALLORA_API_BASE_URL
"""

from __future__ import annotations

import logging
import os
from typing import AsyncIterator

import pytest
import pytest_asyncio

from allora_sdk.api_client import (
    AlloraAPIClient,
    DefaultAPIBaseURL,
    HistoricalInferencesPage,
    InsufficientBalanceError,
    Network,
    NetworkInference,
    Topic,
)

logger = logging.getLogger(__name__)

pytestmark = pytest.mark.integration

requires_api_key = pytest.mark.skipif(
    not os.getenv("ALLORA_API_KEY"),
    reason="ALLORA_API_KEY environment variable not set",
)


@pytest_asyncio.fixture
async def client() -> AsyncIterator[AlloraAPIClient]:
    c = AlloraAPIClient(
        os.environ["ALLORA_API_KEY"],
        base_url=os.getenv("ALLORA_API_BASE_URL", DefaultAPIBaseURL),
        network=Network.MAINNET,
    )
    try:
        yield c
    finally:
        await c.aclose()


@requires_api_key
@pytest.mark.asyncio
async def test_get_all_topics(client: AlloraAPIClient):
    topics = await client.get_all_topics()
    logger.info("get_all_topics count=%d", len(topics))
    assert isinstance(topics, list)
    assert len(topics) > 0

    topic = topics[0]
    assert isinstance(topic, Topic)
    assert isinstance(topic.id, int)
    assert isinstance(topic.metadata, str)


@requires_api_key
@pytest.mark.asyncio
async def test_get_network_inference(client: AlloraAPIClient):
    topics = await client.get_all_topics()
    assert topics
    topic_id = topics[0].id

    inference = await client.get_network_inference(topic_id)
    assert isinstance(inference, NetworkInference)
    assert isinstance(inference.network_inference_normalized, str)
    logger.info(
        "inference topic=%s normalized=%s",
        topic_id,
        inference.network_inference_normalized,
    )


@requires_api_key
@pytest.mark.asyncio
async def test_get_historical_inferences(client: AlloraAPIClient):
    """A funded key gets a page; an underfunded key gets InsufficientBalanceError."""
    topics = await client.get_all_topics()
    assert topics
    topic_id = topics[0].id

    try:
        page = await client.get_historical_inferences(topic_id, limit=5)
    except InsufficientBalanceError as exc:
        logger.info("historical topic=%s insufficient balance: %s", topic_id, exc)
        return
    assert isinstance(page, HistoricalInferencesPage)
    assert page.pagination.rows_returned == len(page.inferences)
    assert len(page.inferences) <= 5
