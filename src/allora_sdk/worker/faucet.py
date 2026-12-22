"""
One-shot async testnet funding helper for the Allora Forge faucet.

On ``allora-testnet-1``, a single Forge faucet payout (1 ALLO = 10^18 uallo)
covers billions of testnet transactions, so workers only need a single best-effort
funding check at startup rather than an ongoing top-up loop.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from enum import Enum
from typing import Optional

import httpx

from allora_sdk.api_client import FORGE_API_KEY_PREFIX
from allora_sdk.rpc_client.config import TESTNET_CHAIN_ID, validate_forge_url
from allora_sdk.utils import format_allo_from_uallo

logger = logging.getLogger("allora_sdk")

FORGE_FAUCET_PAGE_URL = "https://forge.allora.network/faucet"
DEVELOPER_PORTAL_URL = "https://developer.allora.network"

FAUCET_REQUEST_BELOW_UALLO = 100_000_000
FAUCET_HTTP_TIMEOUT_SECS = 15.0
FAUCET_POLL_INTERVAL_SECS = 10.0
FAUCET_POLL_TIMEOUT_SECS = 240.0


class FaucetOutcome(Enum):
    """Outcome of a single startup funding attempt."""

    SKIPPED = "skipped"
    FUNDED = "funded"
    PENDING = "pending"
    NO_API_KEY = "no_api_key"
    INVALID_API_KEY = "invalid_api_key"
    QUOTA_EXHAUSTED = "quota_exhausted"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"


def faucet_page_url(base_url: Optional[str] = None) -> str:
    """Return the manual Forge faucet page URL derived from ``base_url``."""
    cleaned = (base_url or "").strip().rstrip("/")
    return f"{cleaned}/faucet" if cleaned else FORGE_FAUCET_PAGE_URL


def _is_valid_api_key(api_key: str) -> bool:
    return (
        api_key.startswith(FORGE_API_KEY_PREFIX)
        and api_key.isascii()
        and not any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in api_key)
    )


def _classify_status(status_code: int) -> FaucetOutcome:
    if status_code == 202:
        return FaucetOutcome.PENDING
    if status_code == 401:
        return FaucetOutcome.INVALID_API_KEY
    if status_code == 404:
        return FaucetOutcome.DISABLED
    if status_code == 429:
        return FaucetOutcome.QUOTA_EXHAUSTED
    if status_code == 408 or status_code >= 500:
        return FaucetOutcome.UNAVAILABLE
    return FaucetOutcome.REJECTED


async def ensure_testnet_funded(
    *,
    chain_id: str,
    address: str,
    forge_url: Optional[str],
    api_key: Optional[str],
    get_balance_uallo: Callable[[], Awaitable[int]],
    min_balance_uallo: int = FAUCET_REQUEST_BELOW_UALLO,
    poll_interval_secs: float = FAUCET_POLL_INTERVAL_SECS,
    poll_timeout_secs: float = FAUCET_POLL_TIMEOUT_SECS,
    http_client: Optional[httpx.AsyncClient] = None,
) -> FaucetOutcome:
    """Best-effort one-shot funding for a low-balance testnet wallet.

    Requests a Forge faucet payout when running on ``allora-testnet-1`` with a
    balance below ``min_balance_uallo``, then polls until the balance rises or
    ``poll_timeout_secs`` elapses. Never raises on HTTP/faucet failures.
    """
    if chain_id != TESTNET_CHAIN_ID or not forge_url or not forge_url.strip():
        return FaucetOutcome.SKIPPED

    balance = await get_balance_uallo()
    if balance >= min_balance_uallo:
        return FaucetOutcome.SKIPPED

    manual_url = faucet_page_url(forge_url)
    cleaned_key = (api_key or "").strip()
    if not cleaned_key:
        logger.warning(
            "Wallet balance is low (%s) and no API key is set; pass api_key= / ALLORA_API_KEY "
            "(from %s) or fund %s manually at %s",
            format_allo_from_uallo(balance),
            DEVELOPER_PORTAL_URL,
            address,
            manual_url,
        )
        return FaucetOutcome.NO_API_KEY

    if not _is_valid_api_key(cleaned_key):
        logger.warning(
            "API key is not a valid %s key; fund %s manually at %s",
            FORGE_API_KEY_PREFIX,
            address,
            manual_url,
        )
        return FaucetOutcome.INVALID_API_KEY

    try:
        base_url = validate_forge_url(forge_url)
    except ValueError as err:
        logger.warning("Ignoring invalid Forge faucet URL (%s); fund %s manually.", err, address)
        return FaucetOutcome.DISABLED

    logger.info("Requesting testnet ALLO from Forge faucet at %s...", base_url)
    url = f"{base_url}/api/v1/faucet/requests"
    headers = {"Authorization": f"Bearer {cleaned_key}", "Accept": "application/json"}

    try:
        if http_client is not None:
            resp = await http_client.post(url, json={"address": address}, headers=headers)
        else:
            async with httpx.AsyncClient(timeout=FAUCET_HTTP_TIMEOUT_SECS) as client:
                resp = await client.post(url, json={"address": address}, headers=headers)
    except httpx.HTTPError as err:
        logger.warning(
            "Forge faucet request failed (%s); continuing — fund %s manually at %s",
            type(err).__name__,
            address,
            manual_url,
        )
        return FaucetOutcome.UNAVAILABLE

    outcome = _classify_status(resp.status_code)
    if outcome != FaucetOutcome.PENDING:
        logger.warning(
            "Forge faucet returned HTTP %d (%s); continuing — fund %s manually at %s",
            resp.status_code,
            outcome.value,
            address,
            manual_url,
        )
        return outcome

    logger.info("Faucet request accepted; waiting for payout...")
    polls = max(1, int(poll_timeout_secs // max(poll_interval_secs, 0.01)))
    for _ in range(polls):
        await asyncio.sleep(poll_interval_secs)
        try:
            current = await get_balance_uallo()
        except Exception as err:
            logger.warning("Could not check balance while waiting for faucet: %s", err)
            continue
        if current > balance:
            logger.info("Faucet payout received. Balance: %s", format_allo_from_uallo(current))
            return FaucetOutcome.FUNDED

    logger.warning(
        "Faucet payout not yet visible after %.0fs; continuing anyway.",
        poll_timeout_secs,
    )
    return FaucetOutcome.PENDING
