"""Behavioral tests for one-shot async testnet funding via the Forge faucet."""

from __future__ import annotations

import httpx
import pytest

from allora_sdk.rpc_client.config import DEFAULT_FORGE_URL, TESTNET_CHAIN_ID
from allora_sdk.worker.faucet import (
    FaucetOutcome,
    ensure_testnet_funded,
    faucet_page_url,
)

TEST_ADDR = "allo1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqas6usy"
VALID_KEY = "forge_sk_testkey123"


def _make_client(status_code: int, *, raise_exc: Exception | None = None) -> tuple[httpx.AsyncClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if raise_exc is not None:
            raise raise_exc
        return httpx.Response(status_code, json={"id": "req-1"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def test_faucet_page_url_derives_from_base_url() -> None:
    assert faucet_page_url("https://forge.dev.allora.network/") == "https://forge.dev.allora.network/faucet"
    assert faucet_page_url(None) == "https://forge.allora.network/faucet"


@pytest.mark.asyncio
async def test_skips_non_testnet_or_sufficient_balance() -> None:
    client, seen = _make_client(202)
    async with client:
        out_mainnet = await ensure_testnet_funded(
            chain_id="allora-mainnet-1",
            address=TEST_ADDR,
            forge_url=DEFAULT_FORGE_URL,
            api_key=VALID_KEY,
            get_balance_uallo=lambda: _const(0),
            http_client=client,
        )
        out_funded = await ensure_testnet_funded(
            chain_id=TESTNET_CHAIN_ID,
            address=TEST_ADDR,
            forge_url=DEFAULT_FORGE_URL,
            api_key=VALID_KEY,
            get_balance_uallo=lambda: _const(500_000_000),
            http_client=client,
        )
    assert out_mainnet == FaucetOutcome.SKIPPED
    assert out_funded == FaucetOutcome.SKIPPED
    assert seen == []


@pytest.mark.asyncio
async def test_rejects_missing_or_malformed_api_key_without_network() -> None:
    client, seen = _make_client(202)
    async with client:
        assert (
            await ensure_testnet_funded(
                chain_id=TESTNET_CHAIN_ID,
                address=TEST_ADDR,
                forge_url=DEFAULT_FORGE_URL,
                api_key=None,
                get_balance_uallo=lambda: _const(0),
                http_client=client,
            )
            == FaucetOutcome.NO_API_KEY
        )
        assert (
            await ensure_testnet_funded(
                chain_id=TESTNET_CHAIN_ID,
                address=TEST_ADDR,
                forge_url=DEFAULT_FORGE_URL,
                api_key="not_a_forge_key",
                get_balance_uallo=lambda: _const(0),
                http_client=client,
            )
            == FaucetOutcome.INVALID_API_KEY
        )
        assert (
            await ensure_testnet_funded(
                chain_id=TESTNET_CHAIN_ID,
                address=TEST_ADDR,
                forge_url=DEFAULT_FORGE_URL,
                api_key="forge_sk_bad\nheader",
                get_balance_uallo=lambda: _const(0),
                http_client=client,
            )
            == FaucetOutcome.INVALID_API_KEY
        )
    assert seen == []


@pytest.mark.asyncio
async def test_funds_wallet_when_202_and_balance_rises() -> None:
    balances = iter([0, 0, 10**18])
    client, seen = _make_client(202)

    async def get_bal() -> int:
        return next(balances)

    async with client:
        outcome = await ensure_testnet_funded(
            chain_id=TESTNET_CHAIN_ID,
            address=TEST_ADDR,
            forge_url=DEFAULT_FORGE_URL,
            api_key=VALID_KEY,
            get_balance_uallo=get_bal,
            poll_interval_secs=0.01,
            poll_timeout_secs=0.1,
            http_client=client,
        )

    assert outcome == FaucetOutcome.FUNDED
    assert len(seen) == 1
    assert seen[0].url == httpx.URL(f"{DEFAULT_FORGE_URL}/api/v1/faucet/requests")
    assert seen[0].headers["Authorization"] == f"Bearer {VALID_KEY}"


@pytest.mark.asyncio
async def test_returns_pending_when_payout_does_not_arrive_in_time() -> None:
    client, _ = _make_client(202)
    async with client:
        outcome = await ensure_testnet_funded(
            chain_id=TESTNET_CHAIN_ID,
            address=TEST_ADDR,
            forge_url=DEFAULT_FORGE_URL,
            api_key=VALID_KEY,
            get_balance_uallo=lambda: _const(0),
            poll_interval_secs=0.01,
            poll_timeout_secs=0.03,
            http_client=client,
        )
    assert outcome == FaucetOutcome.PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "expected"),
    [
        (401, FaucetOutcome.INVALID_API_KEY),
        (404, FaucetOutcome.DISABLED),
        (429, FaucetOutcome.QUOTA_EXHAUSTED),
        (408, FaucetOutcome.UNAVAILABLE),
        (503, FaucetOutcome.UNAVAILABLE),
        (400, FaucetOutcome.REJECTED),
    ],
)
async def test_maps_http_status_codes(status_code: int, expected: FaucetOutcome) -> None:
    client, _ = _make_client(status_code)
    async with client:
        outcome = await ensure_testnet_funded(
            chain_id=TESTNET_CHAIN_ID,
            address=TEST_ADDR,
            forge_url=DEFAULT_FORGE_URL,
            api_key=VALID_KEY,
            get_balance_uallo=lambda: _const(0),
            http_client=client,
        )
    assert outcome == expected


@pytest.mark.asyncio
async def test_network_error_returns_unavailable() -> None:
    client, _ = _make_client(202, raise_exc=httpx.ConnectError("offline"))
    async with client:
        outcome = await ensure_testnet_funded(
            chain_id=TESTNET_CHAIN_ID,
            address=TEST_ADDR,
            forge_url=DEFAULT_FORGE_URL,
            api_key=VALID_KEY,
            get_balance_uallo=lambda: _const(0),
            http_client=client,
        )
    assert outcome == FaucetOutcome.UNAVAILABLE


async def _const(value: int) -> int:
    return value
