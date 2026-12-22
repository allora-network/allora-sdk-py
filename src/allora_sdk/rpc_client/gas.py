"""Gas estimation, dynamic feemarket pricing, and fee calculation."""

from __future__ import annotations

import logging
import math
from datetime import datetime
from decimal import Decimal
from typing import Optional

from cosmpy.aerial.coins import Coin

from allora_sdk.rpc_client.config import AlloraNetworkConfig
from allora_sdk.rpc_client.interfaces import FeemarketFeemarketV1QueryLike
from allora_sdk.rpc_client.protos.feemarket.feemarket.v1 import (
    GasPriceRequest,
    ParamsRequest,
    StateRequest,
)
from allora_sdk.rpc_client.tx_errors import FeeTier, MaxFeesExceededError

logger = logging.getLogger("allora_sdk")

DEFAULT_GAS_LIMITS: dict[str, int] = {
    "/emissions.v10.InsertWorkerPayloadRequest": 220000,
    "/emissions.v10.CreateNewTopicRequest": 300000,
    "/emissions.v10.FundTopicRequest": 150000,
    "/emissions.v10.BulkAddToTopicWorkerWhitelistRequest": 200000,
    "/emissions.v10.BulkAddToTopicReputerWhitelistRequest": 200000,
    "/emissions.v10.BulkAddToTopicForecasterWhitelistRequest": 200000,
    "/emissions.v10.BulkRemoveFromTopicForecasterWhitelistRequest": 200000,
    "/cosmos.bank.v1beta1.MsgSend": 250000,
    "/cosmos.staking.v1beta1.MsgDelegate": 100000,
    "/cosmos.staking.v1beta1.MsgUndelegate": 100000,
}

FEE_TIER_MULTIPLIERS: dict[FeeTier, float] = {
    FeeTier.ECO: 1.0,
    FeeTier.STANDARD: 1.5,
    FeeTier.PRIORITY: 2.5,
}


class GasEstimator:
    """Single owner of gas defaults, feemarket price caching, and fee caps."""

    def __init__(
        self,
        *,
        config: AlloraNetworkConfig,
        feemarket_client: Optional[FeemarketFeemarketV1QueryLike],
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        max_fees: Optional[int] = None,
    ) -> None:
        if max_fees is not None and max_fees <= 0:
            raise ValueError(f"max_fees must be a positive integer, got {max_fees}")
        if gas_adjustment is not None and (not math.isfinite(gas_adjustment) or gas_adjustment <= 0):
            raise ValueError(f"gas_adjustment must be a finite value > 0, got {gas_adjustment}")
        if gas_adjustment is not None and gas_adjustment < 1.0:
            logger.warning(
                "gas_adjustment=%s is below 1.0; transactions will be sized below "
                "the simulated estimate and may run out of gas.",
                gas_adjustment,
            )
        if base_gas is not None and base_gas <= 0:
            raise ValueError(f"base_gas must be a positive integer, got {base_gas}")

        self.config = config
        self.feemarket_client = feemarket_client
        self.gas_adjustment: float = gas_adjustment if gas_adjustment is not None else 1.2
        self.base_gas = base_gas
        self.max_fees = max_fees

        self._cached_gas_price: Optional[Decimal] = None
        self._gas_price_cache_time: Optional[datetime] = None
        self._gas_price_cache_ttl_secs: int = config.gas_price_cache_ttl_secs

    def invalidate_price_cache(self) -> None:
        """Clear the cached dynamic gas price so the next query refreshes."""
        self._cached_gas_price = None
        self._gas_price_cache_time = None

    def default_gas_limit(self, type_url: str) -> int:
        """Return the adjusted fallback gas limit for ``type_url``."""
        base = self.base_gas if self.base_gas is not None else DEFAULT_GAS_LIMITS.get(type_url, 200000)
        return int(base * self.gas_adjustment)

    async def get_gas_price(self) -> float:
        """Return the current gas price in base denom units per gas unit."""
        if self._cached_gas_price is not None and self._gas_price_cache_time is not None:
            age = (datetime.now() - self._gas_price_cache_time).total_seconds()
            if age < self._gas_price_cache_ttl_secs:
                return float(self._cached_gas_price)

        if self.config.use_dynamic_gas_price and self.feemarket_client is not None:
            try:
                response = await self.feemarket_client.gas_price(
                    GasPriceRequest(denom=self.config.fee_denom)
                )
                if response.price is not None:
                    price = Decimal(response.price.amount) / Decimal(10**18)
                    adjusted = price * Decimal(str(self.config.dynamic_gas_price_default_multiplier))
                    self._cached_gas_price = adjusted
                    self._gas_price_cache_time = datetime.now()
                    return float(adjusted)
            except Exception as err:
                logger.debug("Failed to query dynamic gas price, using static: %s", err)

        return self.config.fee_minimum_gas_price

    async def check_network_congestion(self) -> Optional[float]:
        """Return a congestion multiplier (>1.0 when congested) if enabled."""
        if not self.config.congestion_aware_fees or self.feemarket_client is None:
            return None

        try:
            state_resp = await self.feemarket_client.state(StateRequest())
            if state_resp.state is None or not state_resp.state.window:
                return None
            params_resp = await self.feemarket_client.params(ParamsRequest())
            if params_resp.params is None or params_resp.params.max_block_utilization == 0:
                return None

            avg_util = sum(state_resp.state.window) / len(state_resp.state.window)
            ratio = avg_util / params_resp.params.max_block_utilization
            if ratio > 0.9:
                return 2.0
            if ratio > 0.8:
                return 1.5
            return 1.0
        except Exception as err:
            logger.debug("Failed to check network congestion: %s", err)
            return None

    async def calculate_fee(self, gas_limit: int, fee_multiplier: float) -> Coin:
        """Compute the transaction fee Coin and enforce ``max_fees``."""
        price = await self.get_gas_price() * fee_multiplier
        congestion = await self.check_network_congestion()
        if congestion is not None and congestion > 1.0:
            price *= congestion

        fee_amount = int(gas_limit * price)
        if self.max_fees is not None and fee_amount > self.max_fees:
            raise MaxFeesExceededError(
                f"Computed fee {fee_amount}{self.config.fee_denom} exceeds max_fees cap "
                f"{self.max_fees}{self.config.fee_denom} (gas_limit={gas_limit})"
            )
        return Coin(amount=fee_amount, denom=self.config.fee_denom)
