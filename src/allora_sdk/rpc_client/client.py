"""
Allora RPC Client

This module provides the main AlloraRPCClient class which wraps either a gRPC
or REST client and provides Allora-specific functionality for interacting with
the blockchain.

The client can make queries, submit transactions, and subscribe to websocket events
provided it is given the appropriate configuration.
"""

import asyncio
import math
import os
import logging
import time
from typing import Any, Callable, Optional, cast

from grpclib.client import Channel
from grpclib.protocol import H2Protocol
from cosmpy.aerial.client import LedgerClient
from cosmpy.aerial.urls import Protocol, parse_url
from cosmpy.aerial.wallet import LocalWallet, Wallet
from cosmpy.crypto.keypairs import PrivateKey

import allora_sdk.rpc_client.protos.cosmos.base.tendermint.v1beta1 as tendermint_v1beta1
import allora_sdk.rpc_client.protos.cosmos.tx.v1beta1 as cosmos_tx_v1beta1
import allora_sdk.rpc_client.protos.cosmos.auth.v1beta1 as cosmos_auth_v1beta1
import allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 as cosmos_bank_v1beta1
import allora_sdk.rpc_client.protos.cosmos.staking.v1beta1 as cosmos_staking_v1beta1
import allora_sdk.rpc_client.protos.emissions.v10 as emissions_v10
import allora_sdk.rpc_client.protos.feemarket.feemarket.v1 as feemarket_v1
import allora_sdk.rpc_client.protos.mint.v5 as mint_v5
import allora_sdk.rpc_client.rest as rest
from allora_sdk.rpc_client.client_auth import AuthClient
from allora_sdk.rpc_client.client_bank import BankClient
from allora_sdk.rpc_client.client_feemarket import FeemarketClient
from allora_sdk.rpc_client.client_staking import StakingClient
from allora_sdk.rpc_client.client_tx import TxClient
from allora_sdk.rpc_client.client_tendermint import TendermintClient

from .client_emissions import EmissionsClient
from .client_mint import MintClient
from .config import AlloraNetworkConfig, AlloraWalletConfig, _env_bool
from .client_websocket_events import AlloraWebsocketSubscriber
from .tx_manager import TxManager

logger = logging.getLogger("allora_sdk")


class ReconnectingGRPCChannel(Channel):
    """Channel subclass that forces a reconnect after a configurable max age.

    When the connection exceeds max_age_secs, the old connection is replaced
    immediately so new RPCs use a fresh connection. The old connection is closed
    after a short delay (drain_window_secs) to allow in-flight RPCs to complete.
    """

    def __init__(self, *args: Any, max_age_secs: int = 1800, drain_window_secs: int = 5, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self._max_age_secs = max_age_secs
        self._drain_window_secs = drain_window_secs
        self._connected_at: Optional[float] = None
        self._cleanup_task: Optional[asyncio.Task[None]] = None

    async def _close_old_protocol(self, old_protocol: H2Protocol) -> None:
        """Wait briefly for in-flight RPCs, then close the old connection."""
        await asyncio.sleep(self._drain_window_secs)
        try:
            old_protocol.processor.close()
        except Exception as e:
            logger.warning(f"Error closing old gRPC connection: {e}")

    async def __connect__(self) -> H2Protocol:
        if (
            self._connected_at is not None
            and self._connected
            and time.monotonic() - self._connected_at > self._max_age_secs
        ):
            logger.info("gRPC connection exceeded max age, reconnecting")
            old_protocol = self._protocol
            self._protocol = None  # this also sets self._connected = False
            self._connected_at = None
            self._cleanup_task = asyncio.create_task(self._close_old_protocol(old_protocol))

        was_connected = self._connected
        protocol = await super().__connect__()
        if not was_connected:
            self._connected_at = time.monotonic()
        return protocol


def _env_number(name: str, cast: Callable[[str], Any]) -> Optional[Any]:
    """Parse an optional numeric environment variable, naming it on failure.

    A bare int()/float() reports only the offending literal, which in a
    container with a dozen tuning knobs set does not say which one is wrong.
    """
    value = os.getenv(name)
    if not value:
        return None
    try:
        return cast(value)
    except ValueError as exc:
        raise ValueError(f"environment variable {name} must be {cast.__name__}, got {value!r}") from exc


def resolve_submission_jitter_from_env(value: Optional[float] = None) -> float:
    """Resolve the worker's opt-in submission jitter in seconds.

    Explicit argument wins, then ``SUBMISSION_JITTER``, then 0 (off). The SDK
    deliberately defaults to 0 so existing deployments keep their timing; the
    Allora off-chain node defaults to 5 seconds. Non-finite and negative values
    are rejected because either would make the sleep meaningless or, for a
    negative timeout, fire immediately.
    """
    if value is None:
        value = _env_number("SUBMISSION_JITTER", float)
    if value is None:
        return 0.0
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(
            f"submission_jitter_secs must be a finite, non-negative number of seconds, got {value!r}"
        )
    return value


def resolve_tx_settings_from_env(
    fee_granter: Optional[str] = None,
    max_fees: Optional[int] = None,
    account_sequence_retry_delay: Optional[float] = None,
    gas_adjustment: Optional[float] = None,
    base_gas: Optional[int] = None,
    simulate_gas_from_start: Optional[bool] = None,
    max_retries: Optional[int] = None,
    submission_jitter_secs: Optional[float] = None,
) -> dict[str, Any]:
    """Fill any unset tx setting from the environment.

    Shared by from_env and the AlloraWorker constructors so that a deployment
    which sets FEE_GRANTER (or any other knob) in the environment gets it
    honoured no matter which entry point built the client. Explicit arguments
    always win; only None is looked up.

    For retries: prefer ``ALLORA_MAX_RETRIES``. Bare ``MAX_RETRIES`` is an
    automatic legacy fallback read only when the namespaced var (and the
    explicit argument) are unset. Prefer the namespaced form in shared
    containers — another component's ``MAX_RETRIES`` (e.g. ``unlimited``) would
    otherwise fail client startup or silently change this SDK's retry budget.

    ``submission_jitter_secs`` is worker-only (it is not an AlloraRPCClient
    setting), but it is resolved here so the worker factories get the same
    explicit-argument-over-env semantics as the tx knobs.
    """
    if fee_granter is None:
        # Blank is unset, matching _env_number/_env_bool: a k8s manifest that
        # renders `value: ""` for an unconfigured granter must not fail bech32
        # validation and block startup entirely.
        fee_granter = os.getenv("FEE_GRANTER", "").strip() or None
    if max_fees is None:
        max_fees = _env_number("MAX_FEES", int)
    if account_sequence_retry_delay is None:
        account_sequence_retry_delay = _env_number("ACCOUNT_SEQUENCE_RETRY_DELAY", float)
    if gas_adjustment is None:
        gas_adjustment = _env_number("GAS_ADJUSTMENT", float)
    if base_gas is None:
        base_gas = _env_number("BASE_GAS", int)
    if simulate_gas_from_start is None:
        simulate_gas_from_start = _env_bool("SIMULATE_GAS_FROM_START")
    if max_retries is None:
        # Namespaced ALLORA_MAX_RETRIES takes precedence; bare MAX_RETRIES is an
        # automatic legacy fallback for older deployments.
        max_retries = _env_number("ALLORA_MAX_RETRIES", int)
        if max_retries is None:
            max_retries = _env_number("MAX_RETRIES", int)
    submission_jitter_secs = resolve_submission_jitter_from_env(submission_jitter_secs)
    return {
        "fee_granter": fee_granter,
        "max_fees": max_fees,
        "account_sequence_retry_delay": account_sequence_retry_delay,
        "gas_adjustment": gas_adjustment,
        "base_gas": base_gas,
        "simulate_gas_from_start": simulate_gas_from_start,
        "max_retries": max_retries,
        "submission_jitter_secs": submission_jitter_secs,
    }


class AlloraRPCClient:
    """
    Main client for interacting with the Allora blockchain.

    This class provides a high-level interface for blockchain operations
    including queries, transactions, and event subscriptions.
    """

    wallet: Optional[Wallet] = None
    tx_manager: Optional[TxManager] = None

    def __init__(
        self,
        wallet: Optional[AlloraWalletConfig] = None,
        network: AlloraNetworkConfig = AlloraNetworkConfig.testnet(),
        debug: bool = False,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        max_retries: Optional[int] = None,
    ):
        """
        Initialize the Allora blockchain client.

        Args:
            config: Network configuration. If None, uses testnet config.
            private_key: Hex-encoded private key for signing transactions.
            mnemonic: Mnemonic phrase for generating wallet.
            debug: Enable debug logging.
            fee_granter: Optional bech32 `allo` address that pays transaction fees
                via an on-chain fee grant. When unset, the wallet pays its own fees.
            max_fees: Optional hard cap on the fee of a single transaction (in the fee denom);
                a computed fee above this raises MaxFeesExceededError instead of submitting.
            account_sequence_retry_delay: Optional delay in seconds before retrying after an
                account sequence mismatch.
            gas_adjustment: Safety multiplier applied to gas estimates (default 1.2).
            base_gas: Fixed gas limit used instead of the per-message-type defaults when
                gas cannot be (or is not) simulated. gas_adjustment is applied on top of it,
                so base_gas=500000 with the default 1.2 adjustment yields gasWanted 600000.
            simulate_gas_from_start: Simulate gas before the first submission attempt (default True);
                set False to start from base_gas / defaults and only rely on retry adjustments.
            max_retries: Optional default TxManager retry budget for retryable submit
                failures (ASM, out-of-gas, insufficient fees, query-deadline /
                broadcast timeouts, and landed-retryable errors). Defaults to 2
                when unset.
        """
        if debug:
            logging.basicConfig(level=logging.DEBUG)

        self.network = network
        self.ledger_client = LedgerClient(cfg=self.network.to_cosmpy_config())
        self._initialize_wallet(wallet)

        parsed_url = parse_url(self.network.url)

        if parsed_url.protocol == Protocol.GRPC:
            self.grpc_client = ReconnectingGRPCChannel(
                host=parsed_url.hostname,
                port=parsed_url.port,
                ssl=parsed_url.secure,
                max_age_secs=self.network.grpc_max_connection_age_secs,
                drain_window_secs=self.network.grpc_drain_window_secs,
            )

            # Set up gRPC services. The default deadline bounds every unary call;
            # without it a stream that never gets headers waits forever.
            timeout = self.network.query_timeout_secs
            auth_query = cast(rest.CosmosAuthV1Beta1QueryLike, cosmos_auth_v1beta1.QueryStub(self.grpc_client, timeout=timeout))
            bank_query = cast(rest.CosmosBankV1Beta1QueryLike, cosmos_bank_v1beta1.QueryStub(self.grpc_client, timeout=timeout))
            tendermint_query = cast(
                rest.CosmosBaseTendermintV1Beta1ServiceLike,
                tendermint_v1beta1.ServiceStub(self.grpc_client, timeout=timeout),
            )
            tx_query = cast(rest.CosmosTxV1Beta1ServiceLike, cosmos_tx_v1beta1.ServiceStub(self.grpc_client, timeout=timeout))
            emissions_query = cast(rest.EmissionsV10QueryServiceLike, emissions_v10.QueryServiceStub(self.grpc_client, timeout=timeout))
            mint_query = cast(rest.MintV5QueryServiceLike, mint_v5.QueryServiceStub(self.grpc_client, timeout=timeout))
            feemarket_query = cast(rest.FeemarketFeemarketV1QueryLike, feemarket_v1.QueryStub(self.grpc_client, timeout=timeout))
            staking_query = cosmos_staking_v1beta1.QueryStub(self.grpc_client, timeout=timeout)
        else:
            # Set up REST (Cosmos-LCD) services
            auth_query: rest.CosmosAuthV1Beta1QueryLike = rest.CosmosAuthV1Beta1RestQueryClient(parsed_url.rest_url)
            bank_query: rest.CosmosBankV1Beta1QueryLike = rest.CosmosBankV1Beta1RestQueryClient(parsed_url.rest_url)
            tendermint_query: rest.CosmosBaseTendermintV1Beta1ServiceLike = rest.CosmosBaseTendermintV1Beta1RestServiceClient(parsed_url.rest_url)
            tx_query: rest.CosmosTxV1Beta1ServiceLike = rest.CosmosTxV1Beta1RestServiceClient(parsed_url.rest_url)
            emissions_query: rest.EmissionsV10QueryServiceLike = rest.EmissionsV10RestQueryServiceClient(parsed_url.rest_url)
            mint_query: rest.MintV5QueryServiceLike = rest.MintV5RestQueryServiceClient(parsed_url.rest_url)
            feemarket_query: rest.FeemarketFeemarketV1QueryLike = rest.FeemarketFeemarketV1RestQueryClient(parsed_url.rest_url)
            staking_query = None

        if self.wallet is not None:
            self.tx_manager = TxManager(
                wallet=self.wallet,
                tx_client=tx_query,
                auth_client=auth_query,
                bank_client=bank_query,
                feemarket_client=feemarket_query,
                config=self.network,
                query_timeout_secs=self.network.query_timeout_secs,
                fee_granter=fee_granter,
                max_fees=max_fees,
                account_sequence_retry_delay=account_sequence_retry_delay,
                gas_adjustment=gas_adjustment,
                base_gas=base_gas,
                simulate_gas_from_start=simulate_gas_from_start,
                tendermint_client=tendermint_query,
                max_retries=max_retries,
            )

        self.auth       = AuthClient(query_client=auth_query, tx_manager=self.tx_manager)
        self.bank       = BankClient(query_client=bank_query, tx_manager=self.tx_manager)
        self.staking    = StakingClient(query_client=staking_query, tx_manager=self.tx_manager)
        self.tendermint = TendermintClient(query_client=tendermint_query, tx_manager=self.tx_manager)
        self.tx         = TxClient(query_client=tx_query, tx_manager=self.tx_manager)
        self.emissions  = EmissionsClient(query_client=emissions_query, tx_manager=self.tx_manager)
        self.mint       = MintClient(query_client=mint_query)
        self.feemarket  = FeemarketClient(query_client=feemarket_query)

        if self.network.websocket_url is not None:
            self.events = AlloraWebsocketSubscriber(
                self.network.websocket_url,
                event_recv_timeout_secs=self.network.event_recv_timeout_secs,
                max_event_silence_secs=self.network.max_event_silence_secs,
                heartbeat=self.network.websocket_heartbeat,
            )

        logger.debug(f"Initialized Allora client for {self.network.chain_id}")


    def _initialize_wallet(self, wallet: Optional[AlloraWalletConfig]):
        """Initialize wallet from private key or mnemonic."""
        if not wallet:
            return

        try:
            if wallet.wallet is not None:
                self.wallet = wallet.wallet
                logger.debug("Wallet initialized from injected Wallet instance (%s)", type(self.wallet).__name__)
            elif wallet.private_key:
                pk = PrivateKey(bytes.fromhex(wallet.private_key))
                self.wallet = LocalWallet(pk, prefix="allo")
                logger.debug("Wallet initialized from private key")
            elif wallet.mnemonic:
                self.wallet = LocalWallet.from_mnemonic(wallet.mnemonic, prefix="allo")
                logger.debug("Wallet initialized from mnemonic")
            elif wallet.mnemonic_file:
                with open(wallet.mnemonic_file) as f:
                    mnemonic = f.read()
                self.wallet = LocalWallet.from_mnemonic(mnemonic, prefix="allo")
                logger.debug("Wallet initialized from mnemonic file")
        except Exception as e:
            logger.error(f"Failed to initialize wallet: {e}")
            raise ValueError(f"Invalid wallet credentials: {e}")


    async def raise_for_chain_id_mismatch(self):
        chain_id = await self.chain_id()
        if self.network.chain_id != chain_id:
            raise ValueError(f"Configuration specifies chain id '{self.network.chain_id}' which conflicts with network-reported chain ID '{chain_id}'")
        return chain_id


    async def chain_id(self):
        node_info_resp = await self.tendermint.query.get_node_info(tendermint_v1beta1.GetNodeInfoRequest())
        return node_info_resp.default_node_info.network if node_info_resp.default_node_info else ""


    @property
    def address(self) -> Optional[str]:
        """Get the wallet address if wallet is initialized."""
        return str(self.wallet.address()) if self.wallet else None


    @property
    def public_key(self) -> Optional[str]:
        """Get the wallet public key if wallet is initialized."""
        if self.wallet:
            return self.wallet.public_key().public_key_hex
        return None


    async def close(self):
        """Close client and cleanup resources."""
        logger.debug("Closing Allora client")
        if hasattr(self, "events") and self.events:
            await self.events.stop()
        if hasattr(self, "tx_manager") and self.tx_manager:
            await self.tx_manager.close()
        if hasattr(self, "grpc_client") and self.grpc_client:
            self.grpc_client.close()


    @classmethod
    def testnet(
        cls,
        wallet: Optional[AlloraWalletConfig] = None,
        network: Optional[AlloraNetworkConfig] = None,
        debug: bool = False,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        max_retries: Optional[int] = None,
    ) -> 'AlloraRPCClient':
        """Create client for testnet."""
        return cls(
            network=network or AlloraNetworkConfig.testnet(),
            wallet=wallet,
            debug=debug,
            fee_granter=fee_granter,
            max_fees=max_fees,
            account_sequence_retry_delay=account_sequence_retry_delay,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            simulate_gas_from_start=simulate_gas_from_start,
            max_retries=max_retries,
        )


    @classmethod
    def mainnet(
        cls,
        wallet: Optional[AlloraWalletConfig] = None,
        network: Optional[AlloraNetworkConfig] = None,
        debug: bool = False,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        max_retries: Optional[int] = None,
    ) -> 'AlloraRPCClient':
        """Create client for mainnet."""
        return cls(
            network=network or AlloraNetworkConfig.mainnet(),
            wallet=wallet,
            debug=debug,
            fee_granter=fee_granter,
            max_fees=max_fees,
            account_sequence_retry_delay=account_sequence_retry_delay,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            simulate_gas_from_start=simulate_gas_from_start,
            max_retries=max_retries,
        )

    @classmethod
    def local(
        cls,
        wallet: Optional[AlloraWalletConfig] = None,
        network: Optional[AlloraNetworkConfig] = None,
        debug: bool = False,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        max_retries: Optional[int] = None,
    ) -> 'AlloraRPCClient':
        """Create client for local development."""
        return cls(
            network=network or AlloraNetworkConfig.local(),
            wallet=wallet,
            debug=debug,
            fee_granter=fee_granter,
            max_fees=max_fees,
            account_sequence_retry_delay=account_sequence_retry_delay,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            simulate_gas_from_start=simulate_gas_from_start,
            max_retries=max_retries,
        )

    @classmethod
    def from_env(
        cls,
        network: Optional[AlloraNetworkConfig] = None,
        wallet: Optional[AlloraWalletConfig] = None,
        debug: bool = False,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        max_retries: Optional[int] = None,
    ) -> 'AlloraRPCClient':
        """Create client using environment variables."""
        if network is None:
            network = AlloraNetworkConfig.from_env()
        if wallet is None:
            wallet = AlloraWalletConfig.from_env()
        tx_settings = resolve_tx_settings_from_env(
            fee_granter=fee_granter,
            max_fees=max_fees,
            account_sequence_retry_delay=account_sequence_retry_delay,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            simulate_gas_from_start=simulate_gas_from_start,
            max_retries=max_retries,
        )
        # Submission jitter belongs to AlloraWorker, not the RPC client. The
        # resolver includes it for the worker factories' env semantics; drop it
        # here so it is not passed to the client constructor.
        tx_settings.pop("submission_jitter_secs", None)
        return cls(
            network=network,
            wallet=wallet,
            debug=debug,
            **tx_settings,
        )
