"""Live test of startup testnet funding against a real Forge faucet.

Opt in explicitly:
    RUN_FAUCET_E2E=1 ALLORA_API_KEY=forge_sk_... pytest tests -m faucet_e2e
"""

from __future__ import annotations

import os

import pytest
from cosmpy.aerial.wallet import LocalWallet

from allora_sdk.rpc_client.client import AlloraRPCClient
from allora_sdk.rpc_client.config import DEFAULT_FORGE_URL, AlloraNetworkConfig, AlloraWalletConfig
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import QueryBalanceRequest
from allora_sdk.worker.faucet import (
    FAUCET_POLL_TIMEOUT_SECS,
    FaucetOutcome,
    ensure_testnet_funded,
)

pytestmark = [
    pytest.mark.faucet_e2e,
    pytest.mark.skipif(not os.getenv("ALLORA_API_KEY"), reason="ALLORA_API_KEY environment variable not set"),
]


@pytest.mark.asyncio
@pytest.mark.timeout(FAUCET_POLL_TIMEOUT_SECS + 120)
async def test_ensure_testnet_funded_funds_fresh_wallet() -> None:
    forge_url = (os.getenv("FORGE_URL") or "").strip() or DEFAULT_FORGE_URL
    wallet = LocalWallet.generate(prefix="allo")
    address = str(wallet.address())
    client = AlloraRPCClient(
        wallet=AlloraWalletConfig(wallet=wallet),
        network=AlloraNetworkConfig.testnet(forge_url=forge_url),
    )

    async def get_balance() -> int:
        resp = await client.bank.query.balance(QueryBalanceRequest(address=address, denom="uallo"))
        assert resp.balance is not None
        return int(resp.balance.amount)

    try:
        chain_id = await client.raise_for_chain_id_mismatch()
        before = await get_balance()
        assert before == 0, "a freshly generated wallet should start empty"

        outcome = await ensure_testnet_funded(
            chain_id=chain_id,
            address=address,
            forge_url=forge_url,
            api_key=os.environ["ALLORA_API_KEY"],
            get_balance_uallo=get_balance,
        )
        after = await get_balance()

        assert outcome == FaucetOutcome.FUNDED, f"funding did not complete: {outcome.value}"
        assert after > before
    finally:
        await client.close()
