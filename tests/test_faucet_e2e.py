"""Live test of the worker's testnet funding step against a real Forge faucet.

Each run generates a fresh wallet and spends one testnet faucet payout, so it is
deselected by default (see conftest.py). Run it explicitly:

    ALLORA_API_KEY=forge_sk_... pytest tests -m faucet_e2e

Environment:
  ALLORA_API_KEY  A forge_sk_ Developer Portal key. Keys are scoped to one Forge
                  environment, so it must come from the same environment as FORGE_URL.
  FORGE_URL       Forge base URL (default https://forge.allora.network).
"""

from __future__ import annotations

import os

import pytest
from cosmpy.aerial.wallet import LocalWallet

from allora_sdk.rpc_client.config import DEFAULT_FORGE_URL, AlloraNetworkConfig, AlloraWalletConfig
from allora_sdk.worker.faucet import FaucetOutcome
from allora_sdk.worker.worker import FAUCET_POLL_TIMEOUT_SECS, AlloraWorker

pytestmark = [
    pytest.mark.faucet_e2e,
    pytest.mark.skipif(not os.getenv("ALLORA_API_KEY"), reason="ALLORA_API_KEY environment variable not set"),
]


@pytest.mark.asyncio
@pytest.mark.timeout(FAUCET_POLL_TIMEOUT_SECS + 120)
async def test_worker_funds_a_fresh_wallet_from_the_forge_faucet() -> None:
    forge_url = (os.getenv("FORGE_URL") or "").strip() or DEFAULT_FORGE_URL
    wallet = LocalWallet.generate(prefix="allo")
    worker = AlloraWorker.inferer(
        run=lambda _ctx: 0.0,
        wallet=AlloraWalletConfig(wallet=wallet),
        network=AlloraNetworkConfig.testnet(forge_url=forge_url),
        api_key=os.environ["ALLORA_API_KEY"],
        show_banner=False,
    )
    try:
        # Only the funding step: resolve the chain id the way startup does,
        # then skip the rest of startup (topic lookup, banner, subscriptions).
        worker._chain_id = await worker.client.raise_for_chain_id_mismatch()
        worker._initialized = True

        before = await worker._query_balance_uallo()
        assert before == 0, "a freshly generated wallet should start empty"

        outcome = await worker._maybe_faucet_request()
        after = await worker._query_balance_uallo()

        assert outcome == FaucetOutcome.FUNDED, f"funding did not complete: {outcome.value}"
        assert after > before
    finally:
        await worker.client.close()
