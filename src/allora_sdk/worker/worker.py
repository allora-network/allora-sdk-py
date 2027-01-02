"""
Allora Worker

This module provides an easy-to-use interface for ML developers to submit predictions to the
Allora network. It handles WebSocket subscriptions, signal handling, and resource cleanup
across different execution environments (shell, Jupyter, CoLab).
"""

import asyncio
import contextvars
import os
import random
import signal
import sys
import time
from textwrap import dedent, indent
import traceback
from dataclasses import dataclass, field
from contextlib import asynccontextmanager
import logging
from typing import Any, Generic, Optional, AsyncIterator, TypeVar
from weakref import WeakKeyDictionary

from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import QueryBalanceRequest
from allora_sdk.rpc_client.protos.cosmos.base.tendermint.v1beta1 import GetLatestBlockRequest
import async_timeout

from allora_sdk.rpc_client.protos.emissions.v10 import (
    GetTopicRequest,
    EventReputerSubmissionWindowClosed,
    EventReputerSubmissionWindowOpened,
    EventRewardsSettled,
    EventWorkerSubmissionWindowClosed,
    EventWorkerSubmissionWindowOpened,
)
from allora_sdk.rpc_client.protos.emissions.v9 import InputValueBundle
from allora_sdk.rpc_client.client import (
    AlloraRPCClient,
    resolve_tx_settings_from_env,
)
from allora_sdk.rpc_client.client_websocket_events import EventAttributeCondition
from allora_sdk.rpc_client.compat import epoch_nonce
from allora_sdk.rpc_client.config import TESTNET_CHAIN_ID, AlloraNetworkConfig, AlloraWalletConfig
from allora_sdk.rpc_client.chain_errors import is_permission_denied_code
from allora_sdk.rpc_client.tx_manager import FeeTier, TxError, TxExpiredError, TxTimeoutError
from allora_sdk.utils import Context, TimestampOrderedSet, format_allo_from_uallo
from allora_sdk.logging_config import setup_sdk_logging
from allora_sdk.worker.forecaster import Forecaster, TForecasterRunFn, TForecasterRunFnResult
from allora_sdk.worker.inferer import Inferer, SanityCheckConfig, TInfererRunFn, TInfererRunFnResult
from allora_sdk.worker.reputer import Reputer, ReputerFn
from allora_sdk.worker.autostake import AutoStakeConfig
from allora_sdk.worker.config import resolve_submission_jitter_from_env
from allora_sdk.worker.faucet import (
    DEVELOPER_PORTAL_URL,
    FORGE_API_KEY_PREFIX,
    FaucetOutcome,
    FaucetResponse,
    ForgeFaucet,
    faucet_page_url,
    is_valid_api_key_chars,
)
from allora_sdk.worker.types import (
    AlreadySubmittedError,
    StopQueue,
    SupportsAutoStake,
    SupportsSubmissionDeadline,
    TQueueItem,
    TSubmissionWindowOpenEventType,
    UseCase,
    WorkerNotWhitelistedError,
    WorkerResult,
)
from allora_sdk.rpc_client.compat import PermissionQueryUnavailable
from allora_sdk.worker.sequence import SharedAccountSequence
from allora_sdk.worker.utils import init_worker_wallet, is_block_not_ready

logger = logging.getLogger("allora_sdk")

SubmissionWindowOpenEventType = TypeVar("SubmissionWindowOpenEventType", bound=TSubmissionWindowOpenEventType)
WorkerFnReturnType = TypeVar("WorkerFnReturnType")

# Polling is the fallback path for discovering an open submission window when
# the websocket event was not delivered. It must therefore fire several times
# within a window, or a dropped event becomes a missed submission rather than a
# late one. Derived from the topic's own window unless the caller is explicit.
DEFAULT_POLLING_INTERVAL_SECS = 120
POLLS_PER_WINDOW = 3
MIN_POLLING_INTERVAL_SECS = 5
# Wall-clock seconds per block, used only to turn the topic's window (in
# blocks) into a polling cadence. An estimate is sufficient here: it selects a
# polling rate, it does not gate any submission.
DEFAULT_BLOCK_DURATION_SECS = 6.0

# Blocks kept free between the end of a jitter sleep and the submission
# deadline: one to build and broadcast the payload, one for its inclusion.
SUBMISSION_JITTER_HEADROOM_BLOCKS = 2
# Interval between latest-height reads while waiting out a jitter draw.
SUBMISSION_JITTER_POLL_SECS = 0.5
# Conservative lower bound on block time. A deadline that stays out of reach
# during the delay even at this rate needs no height reads.
SUBMISSION_JITTER_MIN_BLOCK_SECS = 0.25

# Default per-cycle cap for inferer/forecaster unfulfilled nonce processing.
DEFAULT_MAX_UNFULFILLED_WORKER_NONCES = 10
# Default per-cycle cap for reputer unfulfilled nonce processing.
DEFAULT_MAX_UNFULFILLED_REPUTER_NONCES = 10
# Every RPC has its own deadline; this bounds the whole lock hold, so one stuck
# await cannot freeze every topic sharing the lock. User predict/loss code for
# every nonce in the cycle counts against it.
DEFAULT_SUBMIT_HOLD_TIMEOUT_SECS = 30 * 60

# Testnet auto-funding. A wallet below this balance asks the Forge faucet for a
# payout. 1e8 uallo (1e-10 ALLO; ALLO has 18 decimals) covers ~30 submissions
# at STANDARD (~12 at PRIORITY) at testnet's default fee settings, so the request goes out
# while the worker can still submit. A faucet payout (1 ALLO = 1e18 uallo at the
# time of writing) lifts the wallet far past it, so polling stops as soon as the
# balance rises rather than waiting for any particular level.
FAUCET_REQUEST_BELOW_UALLO = 100_000_000
# The dispenser pays queued requests every ~15 s, and a failed batch is retried
# after 2 minutes, so a payout can take a few minutes to land.
FAUCET_POLL_INTERVAL_SECS = 10
FAUCET_POLL_TIMEOUT_SECS = 240
# How long to wait before asking again after an outcome that may clear by itself.
FAUCET_RETRY_AFTER_UNAVAILABLE_SECS = 15 * 60
FAUCET_RETRY_AFTER_DISABLED_SECS = 60 * 60
FAUCET_RETRY_AFTER_QUOTA_UNKNOWN_SECS = 60 * 60
FAUCET_DRAIN_TIMEOUT_SECS = 5.0


@dataclass
class _SharedTopicNonces:
    """In-flight claims, completed jitter, and submitted nonces shared by workers on one submit lock."""

    claimed: set[int] = field(default_factory=set)
    jittered: TimestampOrderedSet = field(default_factory=TimestampOrderedSet)
    submitted: TimestampOrderedSet = field(default_factory=TimestampOrderedSet)


_SHARED_LOCK_NONCES: WeakKeyDictionary[
    asyncio.Lock, dict[tuple[Optional[str], str, str, int], _SharedTopicNonces]
] = WeakKeyDictionary()


@dataclass(frozen=True)
class JitterPlan:
    """One nonce's jitter draw and the chain state it was based on.

    ``latest_start_height`` is the deadline less the reserved headroom. It is
    None when the deadline is unknown, and ``height`` is None when the latest
    block could not be read.
    """

    delay: float
    latest_start_height: Optional[int] = None
    height: Optional[int] = None

    def deadline_reachable_during_delay(self) -> bool:
        """Whether blocks could reach ``latest_start_height`` within ``delay``.

        Assumes blocks as fast as ``SUBMISSION_JITTER_MIN_BLOCK_SECS``. An
        unknown height counts as reachable.
        """
        if self.latest_start_height is None:
            return False
        if self.height is None:
            return True
        spare_blocks = self.latest_start_height - self.height
        return spare_blocks * SUBMISSION_JITTER_MIN_BLOCK_SECS <= self.delay


class AlloraWorker(Generic[SubmissionWindowOpenEventType, WorkerFnReturnType]):
    """
    Allora network worker with async generator interface.

    Provides automatic WebSocket subscription management, environment-aware signal handling,
    transaction/submission handling, and graceful resource cleanup for submitting predictions
    to Allora network topics.
    """

    @classmethod
    def inferer(
        cls,
        run: TInfererRunFn,
        wallet: Optional[AlloraWalletConfig] = None,
        network: AlloraNetworkConfig = AlloraNetworkConfig.testnet(),
        api_key: Optional[str] = None,
        topic_id: int = 69,
        fee_tier: FeeTier = FeeTier.STANDARD,
        polling_interval: Optional[int] = None,
        max_unfulfilled_nonces: int = DEFAULT_MAX_UNFULFILLED_WORKER_NONCES,
        lock: Optional[asyncio.Lock] = None,
        autostake: AutoStakeConfig | None = None,
        sanity_check: SanityCheckConfig | None = None,
        debug: bool = False,
        show_banner: bool = True,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        block_duration_secs: float = DEFAULT_BLOCK_DURATION_SECS,
        submit_hold_timeout_secs: float = DEFAULT_SUBMIT_HOLD_TIMEOUT_SECS,
        max_retries: Optional[int] = None,
        shared_sequence: Optional[SharedAccountSequence] = None,
        submission_jitter_secs: Optional[float] = None,
    ):
        """
        Create an AlloraWorker configured as an inferer.

        Args:
            run: A function that returns prediction values (str/float/Decimal/int)
            wallet: Wallet configuration (private key, mnemonic, or file)
            network: Allora network configuration (testnet/mainnet/custom)
            api_key: Developer Portal key (``forge_sk_…``, the same key ``AlloraAPIClient`` uses;
                get one at https://developer.allora.network). Used only to fund a low-balance
                testnet wallet from the Forge faucet. Defaults to $ALLORA_API_KEY.
            topic_id: The Allora network topic ID to submit predictions to
            fee_tier: Transaction fee tier (ECO/STANDARD/PRIORITY)
            polling_interval: Interval in seconds to poll for new submission
                windows. If None (the default), set to the topic's submission
                window length / POLLS_PER_WINDOW, clamped to
                [MIN_POLLING_INTERVAL_SECS, DEFAULT_POLLING_INTERVAL_SECS].
            max_unfulfilled_nonces: if more than this many open nonces, skip the oldest ones
            autostake: Optional autostake config to stake this worker's rewards to a reputer or validator
            sanity_check: Optional sanity check config; defaults to enabled with 60s throttle interval
            lock: asyncio.Lock to share with other AlloraWorker instances using the same wallet
            debug: Enable debug logging
            show_banner: Set to false to replace startup banner by one-line message
            fee_granter: Optional bech32 `allo` address that pays transaction fees via an on-chain fee grant
                (defaults to $FEE_GRANTER; the other tx settings below likewise fall back to their env vars)
            max_fees: Optional hard cap on the fee of a single transaction (in uallo)
            account_sequence_retry_delay: Optional delay in seconds before retrying after an account sequence mismatch
            gas_adjustment: Safety multiplier applied to gas estimates (default 1.2)
            base_gas: Optional gas limit used when gas is not simulated
            simulate_gas_from_start: Simulate gas before the first submission attempt (default True)
            submission_jitter_secs: Optional random delay in seconds before the first
                submission for each nonce (defaults to $SUBMISSION_JITTER, else 0/off).
                The Allora off-chain node defaults to 5s; the SDK stays opt-in.

        Returns:
            An instance of AlloraWorker configured as an inferer
        """
        wallet_initialized = init_worker_wallet(wallet)
        client = AlloraRPCClient(
            wallet=AlloraWalletConfig(wallet=wallet_initialized),
            network=network,
            debug=debug,
            **resolve_tx_settings_from_env(
                fee_granter=fee_granter,
                max_fees=max_fees,
                account_sequence_retry_delay=account_sequence_retry_delay,
                gas_adjustment=gas_adjustment,
                base_gas=base_gas,
                simulate_gas_from_start=simulate_gas_from_start,
                max_retries=max_retries,
            ),
        )
        return AlloraWorker[EventWorkerSubmissionWindowOpened, TInfererRunFnResult](
            use_case=Inferer(
                topic_id=topic_id,
                wallet=wallet_initialized,
                fee_tier=fee_tier,
                run=run,
                client=client,
                autostake=autostake,
                sanity_check=sanity_check,
            ),
            address=str(wallet_initialized.address()),
            client=client,
            api_key=api_key,
            topic_id=topic_id,
            fee_tier=fee_tier,
            polling_interval=polling_interval,
            block_duration_secs=block_duration_secs,
            submit_hold_timeout_secs=submit_hold_timeout_secs,
            max_unfulfilled_nonces=max_unfulfilled_nonces,
            lock=lock,
            debug=debug,
            show_banner=show_banner,
            shared_sequence=shared_sequence,
            submission_jitter_secs=submission_jitter_secs,
        )

    @classmethod
    def reputer(
        cls,
        reputer_fn: ReputerFn,
        wallet: Optional[AlloraWalletConfig] = None,
        network: AlloraNetworkConfig = AlloraNetworkConfig.testnet(),
        api_key: Optional[str] = None,
        topic_id: int = 69,
        fee_tier: FeeTier = FeeTier.STANDARD,
        polling_interval: Optional[int] = None,
        min_stake_uallo: Optional[int] = None,
        max_unfulfilled_nonces: int = DEFAULT_MAX_UNFULFILLED_REPUTER_NONCES,
        lock: Optional[asyncio.Lock] = None,
        debug: bool = False,
        show_banner: bool = True,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        block_duration_secs: float = DEFAULT_BLOCK_DURATION_SECS,
        submit_hold_timeout_secs: float = DEFAULT_SUBMIT_HOLD_TIMEOUT_SECS,
        max_retries: Optional[int] = None,
        shared_sequence: Optional[SharedAccountSequence] = None,
        submission_jitter_secs: Optional[float] = None,
    ) -> "AlloraWorker[EventReputerSubmissionWindowOpened, InputValueBundle]":
        """
        Create an AlloraWorker configured as a reputer.

        Args:
            reputer_fn: Function that takes an inference value and returns a loss
            wallet: Wallet configuration (private key, mnemonic, or file)
            network: Allora network configuration (testnet/mainnet/custom)
            api_key: Developer Portal key (``forge_sk_…``, the same key ``AlloraAPIClient`` uses;
                get one at https://developer.allora.network). Used only to fund a low-balance
                testnet wallet from the Forge faucet. Defaults to $ALLORA_API_KEY.
            topic_id: The Allora network topic ID to submit reputer payloads to
            fee_tier: Transaction fee tier (ECO/STANDARD/PRIORITY)
            polling_interval: Interval in seconds to poll for new submission
                windows. If None (the default), set to the topic's submission
                window length / POLLS_PER_WINDOW, clamped to
                [MIN_POLLING_INTERVAL_SECS, DEFAULT_POLLING_INTERVAL_SECS].
            min_stake_uallo: Minimum stake in uallo to top-up to (used for dynamic staking)
            max_unfulfilled_nonces: if more than this many open nonces, skip the oldest ones
            lock: asyncio.Lock to share with other AlloraWorker instances using the same wallet
            debug: Enable debug logging
            show_banner: Set to false to replace startup banner by one-line message
            fee_granter: Optional bech32 `allo` address that pays transaction fees via an on-chain fee grant
                (defaults to $FEE_GRANTER; the other tx settings below likewise fall back to their env vars)
            max_fees: Optional hard cap on the fee of a single transaction (in uallo)
            account_sequence_retry_delay: Optional delay in seconds before retrying after an account sequence mismatch
            gas_adjustment: Safety multiplier applied to gas estimates (default 1.2)
            base_gas: Optional gas limit used when gas is not simulated
            simulate_gas_from_start: Simulate gas before the first submission attempt (default True)
            submission_jitter_secs: Optional random delay in seconds before the first
                submission for each nonce (defaults to $SUBMISSION_JITTER, else 0/off).
                The Allora off-chain node defaults to 5s; the SDK stays opt-in.

        Returns:
            An instance of AlloraWorker configured as a reputer

        Raises:
            UnsupportedLossMethodError: If loss_fn is None and the topic's loss_method
                                        is not supported by the SDK's default implementations.
        """
        wallet_initialized = init_worker_wallet(wallet)
        client = AlloraRPCClient(
            wallet=AlloraWalletConfig(wallet=wallet_initialized),
            network=network,
            debug=debug,
            **resolve_tx_settings_from_env(
                fee_granter=fee_granter,
                max_fees=max_fees,
                account_sequence_retry_delay=account_sequence_retry_delay,
                gas_adjustment=gas_adjustment,
                base_gas=base_gas,
                simulate_gas_from_start=simulate_gas_from_start,
                max_retries=max_retries,
            ),
        )
        return AlloraWorker[EventReputerSubmissionWindowOpened, InputValueBundle](
            use_case=Reputer(
                reputer_fn=reputer_fn,
                fee_tier=fee_tier,
                topic_id=topic_id,
                client=client,
                min_stake_uallo=min_stake_uallo,
                wallet=wallet_initialized,
            ),
            address=str(wallet_initialized.address()),
            client=client,
            api_key=api_key,
            topic_id=topic_id,
            fee_tier=fee_tier,
            polling_interval=polling_interval,
            block_duration_secs=block_duration_secs,
            submit_hold_timeout_secs=submit_hold_timeout_secs,
            max_unfulfilled_nonces=max_unfulfilled_nonces,
            lock=lock,
            debug=debug,
            show_banner=show_banner,
            shared_sequence=shared_sequence,
            submission_jitter_secs=submission_jitter_secs,
        )

    @classmethod
    def forecaster(
        cls,
        run: TForecasterRunFn,
        wallet: Optional[AlloraWalletConfig] = None,
        network: AlloraNetworkConfig = AlloraNetworkConfig.testnet(),
        api_key: Optional[str] = None,
        topic_id: int = 69,
        fee_tier: FeeTier = FeeTier.STANDARD,
        polling_interval: Optional[int] = None,
        max_unfulfilled_nonces: int = DEFAULT_MAX_UNFULFILLED_WORKER_NONCES,
        lock: Optional[asyncio.Lock] = None,
        autostake: AutoStakeConfig | None = None,
        debug: bool = False,
        show_banner: bool = True,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        block_duration_secs: float = DEFAULT_BLOCK_DURATION_SECS,
        submit_hold_timeout_secs: float = DEFAULT_SUBMIT_HOLD_TIMEOUT_SECS,
        max_retries: Optional[int] = None,
        shared_sequence: Optional[SharedAccountSequence] = None,
        submission_jitter_secs: Optional[float] = None,
    ) -> "AlloraWorker[EventWorkerSubmissionWindowOpened, TForecasterRunFnResult]":
        """
        Create an AlloraWorker configured as a forecaster.

        Forecasters submit forecasts for multiple inferers in a single transaction.

        Args:
            run: A function that returns a dict mapping `{inferer_address: predicted_value}`
            wallet: Wallet configuration (private key, mnemonic, or file)
            network: Allora network configuration (testnet/mainnet/custom)
            api_key: Developer Portal key (``forge_sk_…``, the same key ``AlloraAPIClient`` uses;
                get one at https://developer.allora.network). Used only to fund a low-balance
                testnet wallet from the Forge faucet. Defaults to $ALLORA_API_KEY.
            topic_id: The Allora network topic ID to submit forecasts to
            fee_tier: Transaction fee tier (ECO/STANDARD/PRIORITY)
            polling_interval: Interval in seconds to poll for new submission
                windows. If None (the default), set to the topic's submission
                window length / POLLS_PER_WINDOW, clamped to
                [MIN_POLLING_INTERVAL_SECS, DEFAULT_POLLING_INTERVAL_SECS].
            max_unfulfilled_nonces: if more than this many open nonces, skip the oldest ones
            lock: asyncio.Lock to share with other AlloraWorker instances using the same wallet
            autostake: Optional autostake config to stake this worker's rewards to a reputer or validator
            debug: Enable debug logging
            show_banner: Set to false to replace startup banner by one-line message
            fee_granter: Optional bech32 `allo` address that pays transaction fees via an on-chain fee grant
                (defaults to $FEE_GRANTER; the other tx settings below likewise fall back to their env vars)
            max_fees: Optional hard cap on the fee of a single transaction (in uallo)
            account_sequence_retry_delay: Optional delay in seconds before retrying after an account sequence mismatch
            gas_adjustment: Safety multiplier applied to gas estimates (default 1.2)
            base_gas: Optional gas limit used when gas is not simulated
            simulate_gas_from_start: Simulate gas before the first submission attempt (default True)
            submission_jitter_secs: Optional random delay in seconds before the first
                submission for each nonce (defaults to $SUBMISSION_JITTER, else 0/off).
                The Allora off-chain node defaults to 5s; the SDK stays opt-in.

        Returns:
            An instance of AlloraWorker configured as a forecaster
        """
        wallet_initialized = init_worker_wallet(wallet)
        client = AlloraRPCClient(
            wallet=AlloraWalletConfig(wallet=wallet_initialized),
            network=network,
            debug=debug,
            **resolve_tx_settings_from_env(
                fee_granter=fee_granter,
                max_fees=max_fees,
                account_sequence_retry_delay=account_sequence_retry_delay,
                gas_adjustment=gas_adjustment,
                base_gas=base_gas,
                simulate_gas_from_start=simulate_gas_from_start,
                max_retries=max_retries,
            ),
        )
        return AlloraWorker[EventWorkerSubmissionWindowOpened, TForecasterRunFnResult](
            use_case=Forecaster(
                topic_id=topic_id,
                wallet=wallet_initialized,
                fee_tier=fee_tier,
                run=run,
                client=client,
                autostake=autostake,
            ),
            address=str(wallet_initialized.address()),
            client=client,
            api_key=api_key,
            topic_id=topic_id,
            fee_tier=fee_tier,
            polling_interval=polling_interval,
            block_duration_secs=block_duration_secs,
            submit_hold_timeout_secs=submit_hold_timeout_secs,
            max_unfulfilled_nonces=max_unfulfilled_nonces,
            lock=lock,
            debug=debug,
            show_banner=show_banner,
            shared_sequence=shared_sequence,
            submission_jitter_secs=submission_jitter_secs,
        )


    def __init__(
        self,
        use_case: UseCase[SubmissionWindowOpenEventType, WorkerFnReturnType],
        client: AlloraRPCClient,
        address: str,
        api_key: Optional[str] = None,
        topic_id: int = 69,
        fee_tier: FeeTier = FeeTier.STANDARD,
        polling_interval: Optional[int] = None,
        max_unfulfilled_nonces: int = DEFAULT_MAX_UNFULFILLED_WORKER_NONCES,
        lock: Optional[asyncio.Lock] = None,
        debug: bool = False,
        show_banner: bool = True,
        block_duration_secs: float = DEFAULT_BLOCK_DURATION_SECS,
        submit_hold_timeout_secs: float = DEFAULT_SUBMIT_HOLD_TIMEOUT_SECS,
        shared_sequence: Optional[SharedAccountSequence] = None,
        submission_jitter_secs: Optional[float] = None,
    ) -> None:
        """
        Initialize the Allora worker.

        Args:
            use_case: The use case instance (e.g. Inferer)
            client: An initialized AlloraRPCClient
            address: Wallet address string
            api_key: Developer Portal key (``forge_sk_…``, the same key ``AlloraAPIClient`` uses;
                get one at https://developer.allora.network). Used only to fund a low-balance
                testnet wallet from the Forge faucet. Defaults to $ALLORA_API_KEY.
            topic_id: The Allora network topic ID to submit predictions to
            fee_tier: Transaction fee tier (ECO/STANDARD/PRIORITY)
            polling_interval: Interval in seconds to poll for new submission
                windows. If None (the default), set to the topic's submission
                window length / POLLS_PER_WINDOW, clamped to
                [MIN_POLLING_INTERVAL_SECS, DEFAULT_POLLING_INTERVAL_SECS].
            max_unfulfilled_nonces: Maximum number of nonces to process per cycle
            lock: if multiple AlloraWorkers are using the same address, pass the same asyncio.Lock to all of them to avoid account sequence issues
            shared_sequence: Optional shared next-sequence hint bound onto each worker's TxManager (requires the same ``lock``; same object for all same-wallet workers)
            submit_hold_timeout_secs: Cap on one submission cycle while holding the lock, including user predict/loss code
            submission_jitter_secs: Optional random delay in seconds before the first
                submission for each nonce. Explicit argument wins, then
                $SUBMISSION_JITTER, else 0 (off). The draw is capped at the
                remaining submission window, less two blocks for broadcast
                and inclusion. The wait ends early if the chain reaches that
                point sooner than estimated, and is aborted on shutdown.
                Chain lookups count against the delay, so the whole step takes
                at most this long.
            debug: Enable debug logging
        """
        if use_case is None:
            raise ValueError("no use_case provided")
        if client is None:
            raise ValueError('no client provided')
        if shared_sequence is not None:
            if lock is None:
                raise ValueError(
                    "shared_sequence requires a shared asyncio.Lock; "
                    "pass the same lock to every same-wallet worker"
                )
            tx_manager = getattr(client, "tx_manager", None)
            if tx_manager is None:
                raise ValueError("shared_sequence requires a client with a tx_manager")
            existing = getattr(tx_manager, "shared_sequence", None)
            if existing is not None and existing is not shared_sequence:
                raise ValueError(
                    "client.tx_manager is already bound to a different shared_sequence"
                )
            # Bind to the signer, not the caller-supplied address string.
            shared_sequence.bind(str(tx_manager.wallet.address()))
            tx_manager.shared_sequence = shared_sequence

        self._initialized = False
        # Set by _resolve_chain_essentials; None until then so pre-init
        # callers of _shared_topic_nonces use its chain-id fallback.
        self._chain_id: Optional[str] = None
        self._init_lock = asyncio.Lock()
        self._startup_tasks = set()
        self._optional_steps_completed: set[str] = set()
        self._optional_steps_attempted = False
        self._startup_retry_task: Optional[asyncio.Task] = None
        self._shutting_down = False
        self._optional_steps_done = False
        self._optional_steps_running = False
        self._polling_interval_derived = False
        self.use_case = use_case
        self.client = client
        self.address = address
        self.api_key = (api_key if api_key is not None else os.getenv("ALLORA_API_KEY", "")).strip() or None
        # Testnet funding state. A wall-clock time because the faucet reports
        # when the next request is allowed as a timestamp.
        self._faucet_not_before = 0.0
        self._faucet_disabled = False
        self._faucet_waiting_cooldown = False
        self._faucet_lock = asyncio.Lock()
        self._faucet_io_futures: set[asyncio.Future[Any]] = set()
        self._faucet_task: Optional[asyncio.Task] = None
        self.topic_id = topic_id
        self.fee_tier = fee_tier
        # None means "derive from the topic window once the chain is reachable";
        # until then fall back to the historical default so nothing polls at 0.
        self._explicit_polling_interval = polling_interval
        self.polling_interval = (
            polling_interval if polling_interval is not None else DEFAULT_POLLING_INTERVAL_SECS
        )
        self.block_duration_secs = block_duration_secs
        self.submit_hold_timeout_secs = submit_hold_timeout_secs
        self.submission_jitter_secs = resolve_submission_jitter_from_env(submission_jitter_secs)
        self.max_unfulfilled_nonces = max(1, max_unfulfilled_nonces)
        self.show_banner = show_banner

        self.submitted_nonces = TimestampOrderedSet()
        # Nonces that have already taken their one jitter sleep. Separate from
        # submitted_nonces because a nonce can stay open after a timeout and
        # must not sleep again on the recovery path.
        self._jittered_nonces = TimestampOrderedSet()
        # Nonces a jittered cycle is waiting on or submitting. The wait does not
        # hold the submit lock, so an overlapping cycle can select the same
        # nonce; it leaves it to the owner rather than submitting it early.
        self._claimed_nonces: set[int] = set()
        # True when the caller supplied a lock (multi-worker same-wallet). A
        # private per-worker lock does not need to serialize autostake.
        self._external_submit_lock = lock is not None
        self._submit_lock = lock if lock is not None else asyncio.Lock()
        self._autostake_tasks: set[asyncio.Task] = set()
        # Window-event submissions detached from the websocket reader because
        # they wait out a jitter first.
        self._jitter_tasks: set[asyncio.Task] = set()

        setup_sdk_logging(debug=debug)

        self._ctx: Optional[Context] = None
        self._queue: Optional[asyncio.Queue[TQueueItem[WorkerFnReturnType]]] = None
        self._subscription_ids: list[str] = []


    async def _ensure_initialized(self):
        """Run one-time startup, in two phases with different failure rules.

        Essential (chain id, polling cadence): every caller needs it before it
        can submit, so it is serialised and its failures propagate.

        Startup steps (banner, balance, faucet): best-effort. A failure is
        logged and the worker carries on.
        """
        me = asyncio.current_task()
        if me in self._startup_tasks:
            # _log_balance and _maybe_faucet_request call back into this method.
            # From inside the startup steps that is a no-op, not a second pass.
            return
        if self._initialized and self._optional_steps_done and self._polling_interval_derived:
            return

        self._startup_tasks.add(me)
        try:
            topic = await self._resolve_chain_essentials()
            await self._run_startup_steps_once(topic)
        finally:
            self._startup_tasks.discard(me)


    async def _resolve_chain_essentials(self):
        """Chain id and polling cadence. Returns the topic when one was
        fetched, so the banner can reuse it instead of querying again."""
        if not self._initialized:
            async with self._init_lock:
                if not self._initialized:
                    self._chain_id = await self.client.raise_for_chain_id_mismatch()
                    topic = await self._derive_polling_interval()
                    self._initialized = True
                    return topic
        elif not self._polling_interval_derived:
            # A transient topic query at startup leaves the interval on the
            # default; without this retry the worker keeps that for its lifetime
            # and polls straight past a short submission window. Serialised so
            # concurrent callers do not each fire their own duplicate lookup.
            async with self._init_lock:
                if not self._polling_interval_derived:
                    return await self._derive_polling_interval()
        return None


    async def _run_startup_steps_once(self, topic):
        """Banner, balance and faucet request.

        Completion is tracked separately from `_initialized` so a run cancelled
        midway -- the faucet can poll for minutes -- is retried by the next
        caller rather than skipped for the process lifetime.
        """
        if self._optional_steps_done or self._optional_steps_running:
            return

        # The first pass is awaited: it runs at startup, before there is any
        # submission to delay, and the banner should print before work begins.
        #
        # Every pass after that is detached. `_ensure_initialized` runs on the
        # submission path -- `_maybe_submit` awaits it on every poll and every
        # window event -- and these steps can block for minutes: an accepted
        # faucet request polls the balance until the payout lands.
        # Awaiting a retry there would push submissions past short windows.
        # Funding is not a precondition for submitting anyway; a fee-granted
        # worker submits unfunded.
        if self._optional_steps_attempted:
            self._spawn_startup_step_retry(topic)
            return
        self._optional_steps_attempted = True
        await self._run_startup_steps(topic)


    def _spawn_startup_step_retry(self, topic) -> None:
        """Retry the incomplete startup steps off the submission path."""
        # A poller or window event can reach here while _cleanup is running;
        # without this the replacement outlives the cancellation that just
        # happened.
        if self._shutting_down:
            return
        if self._startup_retry_task is not None and not self._startup_retry_task.done():
            return
        self._startup_retry_task = asyncio.create_task(self._run_startup_steps(topic))
        # Retries are best-effort; surface a crash rather than an unretrieved
        # exception warning at interpreter shutdown.
        self._startup_retry_task.add_done_callback(self._log_startup_retry_result)


    @staticmethod
    def _log_startup_retry_result(task: "asyncio.Task") -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"Startup step retry failed: {exc}")


    async def _run_startup_steps(self, topic):
        """Run whichever startup steps have not yet succeeded."""
        if self._optional_steps_done or self._optional_steps_running:
            return
        # A flag rather than the lock: a second caller arriving mid-faucet
        # returns immediately instead of queueing behind minutes of polling.
        self._optional_steps_running = True
        try:
            steps = (
                ("banner", lambda: self._show_banner(topic)),
                ("balance", self._log_balance),
                ("faucet", self._maybe_faucet_request),
            )
            for name, step in steps:
                if name in self._optional_steps_completed:
                    continue
                try:
                    result = await step()
                except Exception as e:
                    logger.warning(f"Optional startup step {name!r} failed, continuing: {e}")
                    continue
                if self._startup_step_completed(name, result):
                    self._optional_steps_completed.add(name)
            self._optional_steps_done = all(
                name in self._optional_steps_completed for name, _ in steps
            )
        finally:
            self._optional_steps_running = False

    def _startup_step_completed(self, name: str, result: Any) -> bool:
        """Whether a startup step is finished rather than awaiting a faucet retry/cooldown."""
        if name != "faucet" or result is None:
            return True
        if self._faucet_disabled or result == FaucetOutcome.FUNDED:
            return True
        if result == FaucetOutcome.SKIPPED:
            return not self._faucet_waiting_cooldown
        return False


    async def _derive_polling_interval(self) -> Optional[Any]:
        """Size the fallback poll against the topic's submission window.

        The poll is what finds an open window when its websocket event was not
        delivered. A cadence longer than the window means such a nonce is found
        only after it has expired, so the interval has to come from the window
        rather than from a fixed default.
        """
        topic = None
        try:
            resp = await self.client.emissions.query.get_topic(
                GetTopicRequest(topic_id=int(self.topic_id))
            )
            topic = resp.topic
        except Exception as e:
            logger.warning(f"Could not read topic {self.topic_id}: {e}")


        if self._explicit_polling_interval is not None:
            logger.info(
                f"Polling every {self.polling_interval}s for topic {self.topic_id} "
                f"(explicitly configured; not derived from the submission window)"
            )
            # Only mark the step done once the topic actually loaded; otherwise
            # _ensure_initialized returns early and never retries the fetch.
            self._polling_interval_derived = topic is not None
            return topic

        window_blocks = int(getattr(topic, "worker_submission_window", 0) or 0) if topic else 0

        if window_blocks <= 0:
            logger.warning(
                f"No usable submission window for topic {self.topic_id}; "
                f"polling every {self.polling_interval}s. A dropped event will not "
                f"be recovered inside a window shorter than that."
            )
            return topic

        window_secs = window_blocks * self.block_duration_secs
        self.polling_interval = max(
            MIN_POLLING_INTERVAL_SECS,
            min(int(window_secs / POLLS_PER_WINDOW), DEFAULT_POLLING_INTERVAL_SECS),
        )
        logger.info(
            f"Polling every {self.polling_interval}s "
            f"(topic {self.topic_id} window {window_blocks} blocks ~ {window_secs:.0f}s)"
        )
        self._polling_interval_derived = True
        return topic

    async def _show_banner(self, topic: Optional[Any] = None) -> None:
        if topic is None:
            # The banner is cosmetic, so a chain blip must not take down startup.
            try:
                resp = await self.client.emissions.query.get_topic(
                    GetTopicRequest(topic_id=int(self.topic_id))
                )
                topic = resp.topic
            except Exception as e:
                logger.warning(f"Could not read topic {self.topic_id} for the banner: {e}")

        if self.show_banner:
            print(indent(dedent(
                rf"""
                     _    _     _     ___  ____      _
                    / \  | |   | |   / _ \|  _ \    / \
                   / _ \ | |   | |  | | | | |_) |  / _ \
                  / ___ \| |___| |__| |_| |  _ <  / ___ \        Chain:   {self._chain_id}
                 /_/   \_\_____|_____\___/|_| \_\/_/   \_\       Topic:   {topic.metadata if topic else '-'} (ID: {self.topic_id})
                 __        _____  ____  _  _______ ____          Address: {self.address}
                 \ \      / / _ \|  _ \| |/ / ____|  _ \         Role:    {self.use_case.name().upper()}
                  \ \ /\ / / | | | |_) | ' /|  _| | |_) |
                   \ V  V /| |_| |  _ <| . \| |___|  _ <
                    \_/\_/  \___/|_| \_\_|\_\_____|_| \_\
                """
            ), "   "))
        else:
            print(f"Allora Worker - Chain: {self._chain_id}, Topic: {topic.metadata if topic else '-'} (ID: {self.topic_id}), Address: {self.address}, Role: {self.use_case.name().upper()}")


    async def _log_balance(self):
        if not self._initialized:
            await self._ensure_initialized()

        resp = await self.client.bank.query.balance(QueryBalanceRequest(address=self.address, denom="uallo"))
        if resp.balance is None:
            logger.error(f"Could not check balance for {self.address}")
            return
        balance = int(resp.balance.amount)
        balance_formatted = format_allo_from_uallo(balance)
        logger.info(f"   Worker wallet: {self.address}  ||  Balance: {balance_formatted}")
        return


    async def _maybe_faucet_request(self) -> FaucetOutcome:
        """Fund a low-balance testnet wallet from the Forge faucet.

        Only runs on allora-testnet-1, with a Forge URL configured, when the
        balance is below FAUCET_REQUEST_BELOW_UALLO. A refused or failed request
        is logged and the worker carries on; outcomes that may clear by
        themselves (spent quota, faucet unavailable or disabled, payout still
        pending) set a cooldown, and a missing or rejected key turns funding off
        for this process. Never exits the process.

        Raises:
            RuntimeError: the balance could not be read.
        """
        if not self._initialized:
            await self._ensure_initialized()

        async with self._faucet_lock:
            return await self._maybe_faucet_request_locked()

    async def _maybe_faucet_request_locked(self) -> FaucetOutcome:
        self._faucet_waiting_cooldown = False
        if self._chain_id != TESTNET_CHAIN_ID:
            return FaucetOutcome.SKIPPED
        forge_url = getattr(self.client.network, "forge_url", None)
        if not isinstance(forge_url, str) or not forge_url.strip() or self._faucet_disabled:
            return FaucetOutcome.SKIPPED
        if time.time() < self._faucet_not_before:
            self._faucet_waiting_cooldown = True
            return FaucetOutcome.SKIPPED

        balance = await self._query_balance_uallo()
        if balance >= FAUCET_REQUEST_BELOW_UALLO:
            return FaucetOutcome.SKIPPED

        manual_url = faucet_page_url(forge_url)
        if not self.api_key:
            self._faucet_disabled = True
            logger.warning(
                f"    Wallet balance is low ({format_allo_from_uallo(balance)}) and no API key is set, so the worker "
                f"cannot request testnet ALLO. Pass api_key= or set ALLORA_API_KEY to a forge_sk_ key from "
                f"{DEVELOPER_PORTAL_URL}, or fund {self.address} manually at {manual_url}"
            )
            return FaucetOutcome.NO_API_KEY
        if not self.api_key.startswith(FORGE_API_KEY_PREFIX):
            self._faucet_disabled = True
            logger.warning(
                f"    The API key is not a {FORGE_API_KEY_PREFIX} key, so the Forge faucet will not accept it. "
                f"Get a key at {DEVELOPER_PORTAL_URL}, or fund {self.address} manually at {manual_url}"
            )
            return FaucetOutcome.INVALID_API_KEY
        if not is_valid_api_key_chars(self.api_key):
            self._faucet_disabled = True
            logger.warning(
                f"    The API key contains invalid characters (whitespace or control characters), so the Forge faucet "
                f"cannot use it. Get a valid key at {DEVELOPER_PORTAL_URL}, or fund {self.address} manually at "
                f"{manual_url}"
            )
            return FaucetOutcome.INVALID_API_KEY

        try:
            faucet = ForgeFaucet(forge_url, self.api_key)
        except ValueError as err:
            self._faucet_disabled = True
            logger.warning(f"    Refusing Forge faucet URL ({err}); fund {self.address} manually.")
            return FaucetOutcome.DISABLED
        logger.info(f"    Requesting testnet ALLO from the Forge faucet at {faucet.base_url}...")
        resp = await self._run_faucet_io(faucet.request_funds, self.address)
        if resp.outcome == FaucetOutcome.PENDING:
            return await self._await_faucet_payout(faucet, resp, balance)
        return await self._handle_faucet_refusal(faucet, resp)




    def _discard_faucet_io_future(self, fut: "asyncio.Future[Any]") -> None:
        self._faucet_io_futures.discard(fut)
        if not fut.cancelled():
            try:
                fut.exception()
            except BaseException:
                pass

    async def _run_faucet_io(self, fn: Any, *args: Any) -> Any:
        """Run a blocking ForgeFaucet call in an executor and track its future for shutdown drain."""
        if self._shutting_down:
            raise asyncio.CancelledError
        loop = asyncio.get_running_loop()
        ctx = contextvars.copy_context()

        def _invoke() -> Any:
            if self._shutting_down:
                return None
            return ctx.run(fn, *args)

        fut = loop.run_in_executor(None, _invoke)
        self._faucet_io_futures.add(fut)
        fut.add_done_callback(self._discard_faucet_io_future)
        result = await asyncio.shield(fut)
        if self._shutting_down:
            raise asyncio.CancelledError
        return result


    async def _query_balance_uallo(self) -> int:
        """Current uallo balance of the worker wallet."""
        resp = await self.client.bank.query.balance(QueryBalanceRequest(address=self.address, denom="uallo"))
        if resp.balance is None:
            raise RuntimeError(f"could not check balance for {self.address}")
        return int(resp.balance.amount)


    async def _await_faucet_payout(self, faucet: ForgeFaucet, resp: FaucetResponse, balance_before: int) -> FaucetOutcome:
        """Poll the balance after an accepted request until the payout lands or FAUCET_POLL_TIMEOUT_SECS passes."""
        logger.info("    Faucet request accepted; waiting for the payout...")
        for _ in range(max(1, FAUCET_POLL_TIMEOUT_SECS // FAUCET_POLL_INTERVAL_SECS)):
            await asyncio.sleep(FAUCET_POLL_INTERVAL_SECS)
            try:
                balance = await self._query_balance_uallo()
            except Exception as err:
                logger.warning(f"    Could not check balance while waiting for the faucet: {err}")
                continue
            if balance > balance_before:
                logger.info(f"    Faucet payout received. Balance: {format_allo_from_uallo(balance)}")
                return FaucetOutcome.FUNDED

        # The request is queued and counts against the quota, so asking again
        # now would only be refused; check back later instead.
        self._faucet_not_before = time.time() + FAUCET_RETRY_AFTER_UNAVAILABLE_SECS
        record = await self._run_faucet_io(faucet.find_request, resp.request_id) if resp.request_id else None
        detail = f" (request status: {record.status}{', ' + record.error if record and record.error else ''})" if record else ""
        logger.warning(
            f"    The faucet accepted the request but the payout had not arrived after "
            f"{FAUCET_POLL_TIMEOUT_SECS}s{detail}. The worker will continue and check again later."
        )
        return FaucetOutcome.PENDING


    async def _handle_faucet_refusal(self, faucet: ForgeFaucet, resp: FaucetResponse) -> FaucetOutcome:
        """Log a refused faucet request and decide when, if ever, to ask again."""
        now = time.time()
        manual = f"fund {self.address} manually at {faucet_page_url(faucet.base_url)}"

        if resp.outcome == FaucetOutcome.INVALID_API_KEY:
            self._faucet_disabled = True
            logger.warning(
                f"    The Forge faucet rejected the API key (HTTP {resp.status_code}: {resp.message}). "
                f"Check the key at {DEVELOPER_PORTAL_URL} (it must come from the same environment as "
                f"{faucet.base_url}), or {manual}"
            )
        elif resp.outcome == FaucetOutcome.QUOTA_EXHAUSTED:
            next_at = resp.next_available_at or await self._run_faucet_io(faucet.next_available_at)
            if next_at is not None:
                self._faucet_not_before = next_at.timestamp()
                when = f"next request allowed at {next_at.isoformat()}"
            elif resp.retry_after_secs is not None:
                self._faucet_not_before = now + resp.retry_after_secs
                when = f"retry after {resp.retry_after_secs:.0f}s"
            else:
                self._faucet_not_before = now + FAUCET_RETRY_AFTER_QUOTA_UNKNOWN_SECS
                when = f"retrying in {FAUCET_RETRY_AFTER_QUOTA_UNKNOWN_SECS // 60} min"
            logger.warning(f"    Faucet allowance used up ({resp.message}); {when}. Meanwhile, {manual}")
        elif resp.outcome == FaucetOutcome.DISABLED:
            self._faucet_not_before = now + FAUCET_RETRY_AFTER_DISABLED_SECS
            logger.warning(
                f"    The faucet is not enabled at {faucet.base_url} (HTTP 404). Check forge_url / FORGE_URL, "
                f"or {manual}"
            )
        elif resp.outcome == FaucetOutcome.UNAVAILABLE:
            self._faucet_not_before = now + FAUCET_RETRY_AFTER_UNAVAILABLE_SECS
            status = f"HTTP {resp.status_code}: " if resp.status_code else ""
            logger.warning(
                f"    The faucet is unavailable ({status}{resp.message}); retrying in "
                f"{FAUCET_RETRY_AFTER_UNAVAILABLE_SECS // 60} min. Meanwhile, {manual}"
            )
        else:
            self._faucet_not_before = now + FAUCET_RETRY_AFTER_DISABLED_SECS
            logger.warning(
                f"    The faucet refused the request (HTTP {resp.status_code}: {resp.message}); retrying in "
                f"{FAUCET_RETRY_AFTER_DISABLED_SECS // 60} min. Meanwhile, {manual}"
            )
        return resp.outcome


    def _spawn_faucet_top_up(self) -> None:
        """Run the funding check off the submission path, at most one at a time."""
        if self._shutting_down:
            return
        if self._faucet_task is not None and not self._faucet_task.done():
            return
        if self._faucet_lock.locked():
            return
        self._faucet_task = asyncio.create_task(self._maybe_faucet_request())
        self._faucet_task.add_done_callback(self._log_faucet_task_result)


    @staticmethod
    def _log_faucet_task_result(task: "asyncio.Task") -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"Faucet check failed: {type(exc).__name__}: {exc}")


    def _detect_environment(self) -> str:
        if "ipykernel" in sys.modules:
            return "jupyter"
        elif "google.colab" in sys.modules:
            return "colab"
        else:
            return "shell"


    def _setup_signal_handlers(self, ctx: Context):
        env = self._detect_environment()

        if env == "shell":
            # Track if we've already received a SIGINT
            sigint_received = False

            def signal_handler(signum, frame):
                nonlocal sigint_received

                if signum == signal.SIGINT:
                    if not sigint_received:
                        # First Ctrl-C: graceful shutdown
                        logger.info("Received SIGINT, initiating graceful shutdown (Ctrl-C again to force exit)")
                        sigint_received = True
                        ctx.cancel()
                    else:
                        # Second Ctrl-C: force exit
                        logger.warning("Force exiting due to repeated SIGINT")
                        import sys
                        sys.exit(1)
                else:
                    # SIGTERM: always graceful
                    logger.info(f"Received signal {signum}, initiating graceful shutdown")
                    ctx.cancel()

            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, signal_handler)

        elif env in ("jupyter", "colab"):
            logger.debug(f"Running in {env} environment, using manual stop mechanisms")


    async def run(self, timeout: Optional[float] = None) -> AsyncIterator[WorkerResult[WorkerFnReturnType] |  Exception]:
        """
        Run the worker and yield predictions as they're submitted.

        This is the main entry point for network actors. It returns an async
        generator that yields submission results as they happen.

        Args:
            timeout: Optional timeout for the entire run (useful in notebooks)

        Yields:
            str: Prediction submission results with transaction links

        Example:
            >>> worker = AlloraWorker(topic_id=13, _user_callback=my_model.predict)
            >>> async for result in worker.run():
            ...     print(f"Submitted: {result}")
        """
        # Cleared before initialization: a worker that was stopped and is now
        # being run again must be able to retry its startup steps.
        self._shutting_down = False

        await self._ensure_initialized()

        if self._ctx and not self._ctx.is_cancelled():
            raise RuntimeError("Worker is already running")

        ctx = Context()
        self._ctx = ctx
        self._queue = asyncio.Queue()

        self._setup_signal_handlers(ctx)

        logger.debug(f"Starting Allora {self.use_case.name()} for topic {self.topic_id}")

        try:
            # use_case.initialize() may send txs, so guard it with _submit_lock to avoid account sequence issues
            async with self._submit_lock:
                did_register = await self.use_case.initialize()
            if did_register:
                logger.info(f"✅ Registered {self.use_case.name()} {self.address} for topic {self.topic_id}")

            if timeout:
                try:
                    async with async_timeout.timeout(timeout):
                        async for prediction in self._run_with_context(ctx):
                            yield prediction
                except asyncio.TimeoutError:
                    logger.debug(f"Worker stopped after {timeout}s timeout")
            else:
                async for prediction in self._run_with_context(ctx):
                    yield prediction

        except (asyncio.CancelledError, KeyboardInterrupt):
            logger.debug("Worker stopped by cancellation")
            ctx.cancel()
        finally:
            await self._cleanup(ctx)


    async def _run_with_context(self, ctx: Context) -> AsyncIterator[WorkerResult | Exception]:
        await self._ensure_initialized()

        polling = asyncio.create_task(self._polling_worker(ctx))
        ctx.add_cleanup_task(polling)

        await self._subscribe_websocket_events()

        cleanup_task = asyncio.create_task(self._monitor_cancellation(ctx))
        ctx.add_cleanup_task(cleanup_task)

        try:
            while not ctx.is_cancelled():
                if self._queue is None:
                    break
                try:
                    # use short timeout to allow cancellation checks
                    result = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                    if isinstance(result, StopQueue):  # Sentinel value for shutdown
                        break
                    yield result
                except asyncio.TimeoutError:
                    continue  # check cancellation and try again

        except asyncio.CancelledError:
            # propagate ctx cancellation
            raise

    async def _monitor_cancellation(self, ctx: Context):
        await self._ensure_initialized()

        await ctx.wait_for_cancellation()
        if self._queue is not None:
            try:
                self._queue.put_nowait(StopQueue())
            except asyncio.QueueFull:
                pass

    async def _polling_worker(self, ctx: Context):
        await self._ensure_initialized()

        logger.info("🔄 Starting polling worker")

        while not ctx.is_cancelled():
            try:
                await self._maybe_submit(ctx)
            except asyncio.CancelledError:
                self.stop()
                break
            except asyncio.TimeoutError:
                pass
            except WorkerNotWhitelistedError:
                logger.error(
                    f"The wallet {self.address} is not permitted to submit on topic "
                    f"{self.topic_id}. Permission is a three-gate check (topic list, "
                    f"global role list, global actor list); a gate that is off allows "
                    f"everyone. Topic worker membership does not grant forecast permission."
                )
                self.stop()
                break
            except Exception as e:
                logger.error(f"Error in polling worker: {e}")
                traceback.print_exc()
                pass

            await asyncio.sleep(self.polling_interval)

        logger.info(f"🔄 Polling worker stopped for topic {self.topic_id}")


    async def _subscribe_websocket_events(self):
        await self._ensure_initialized()

        id = await self.client.events.subscribe_new_block_events_typed(
            EventWorkerSubmissionWindowOpened,
            [ EventAttributeCondition("topic_id", "=", f'"{str(self.topic_id)}"') ],
            self._handle_submission_window_opened_event,
        )
        self._subscription_ids.append(id)
        id = await self.client.events.subscribe_new_block_events_typed(
            EventReputerSubmissionWindowOpened,
            [ EventAttributeCondition("topic_id", "=", f'"{str(self.topic_id)}"') ],
            self._handle_submission_window_opened_event,
        )
        self._subscription_ids.append(id)

        # Before the diagnostics below: this one drives autostaking, so it must
        # not be the subscription a capped server rejects.
        if isinstance(self.use_case, SupportsAutoStake) and self.use_case.autostake is not None:
            id = await self.client.events.subscribe_new_block_events_typed(
                EventRewardsSettled,
                [EventAttributeCondition("topic_id", "=", f'"{str(self.topic_id)}"')],
                self._handle_rewards_settled,
            )
            self._subscription_ids.append(id)
            logger.info(
                f"   Auto-stake enabled: subscribed to rewards events for topic {self.topic_id}"
            )

        # Diagnostics only -- these callbacks log and drive nothing, so they go
        # last. Under a server-side max_subscriptions_per_client the trailing
        # subscription is the one rejected, and losing a log line is the
        # cheapest thing to lose: the heartbeat is sent first in _connect, and
        # the functional rewards subscription above precedes these.
        id = await self.client.events.subscribe_new_block_events_typed(
            EventWorkerSubmissionWindowClosed,
            [ EventAttributeCondition("topic_id", "=", f'"{str(self.topic_id)}"') ],
            lambda evt, height: logger.info(
                f"✨ Worker submission window closed "
                f"(topic={self.topic_id} nonce={epoch_nonce(evt, 'nonce_block_height')} height={height})"
            ),
        )
        self._subscription_ids.append(id)
        id = await self.client.events.subscribe_new_block_events_typed(
            EventReputerSubmissionWindowClosed,
            [ EventAttributeCondition("topic_id", "=", f'"{str(self.topic_id)}"') ],
            lambda evt, height: logger.info(
                f"✨ Reputer submission window closed "
                f"(topic={self.topic_id} nonce={epoch_nonce(evt, 'nonce_block_height')} height={height})"
            ),
        )
        self._subscription_ids.append(id)


    async def _handle_submission_window_opened_event(self, event: SubmissionWindowOpenEventType, height: int):
        """Submit for a newly opened window of this worker's role.

        The websocket event dispatcher ``await``s this callback, so a jittered
        submission runs on a detached task: its wait must not stall the reader
        (and every other subscription on that client).
        """
        nonce = epoch_nonce(event, "nonce_block_height")
        if isinstance(event, EventWorkerSubmissionWindowOpened):
            logger.info(
                f"🚀 Worker submission window opened "
                f"(topic={self.topic_id} nonce={nonce} height={height})"
            )
        elif isinstance(event, EventReputerSubmissionWindowOpened):
            logger.info(
                f"🚀 Reputer submission window opened "
                f"(topic={self.topic_id} nonce={nonce} height={height})"
            )

        if not isinstance(event, self.use_case.submission_window_event_type()):
            # wrong type of window (worker/reputer)
            return

        if nonce <= 0:
            logger.error(
                f"Refusing submission for topic {self.topic_id}: window event nonce "
                f"resolved to {nonce}"
            )
            return

        await self._ensure_initialized()

        ctx = self._ctx
        if ctx is None or ctx.is_cancelled():
            return

        if self.submission_jitter_secs > 0:
            task = asyncio.create_task(
                self._maybe_submit(ctx, nonce),
                name=f"jitter-topic-{self.topic_id}-nonce-{nonce}",
            )
            self._jitter_tasks.add(task)
            task.add_done_callback(self._jitter_task_done)
            return

        try:
            await self._maybe_submit(ctx, nonce)
        except Exception as e:
            logger.error(f"Error handling event: {e}")

    def _jitter_task_done(self, task: asyncio.Task) -> None:
        """Untrack a finished jittered submission and log its failure, if any."""
        self._jitter_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                f"❌ Jittered submission failed for topic {self.topic_id}: {exc}",
                exc_info=exc,
            )

    async def _handle_rewards_settled(self, event: EventRewardsSettled, block_height: int | None = None) -> None:
        """Serialize autostake submits with payload submits under the shared lock.

        Autostake txs go through the same TxManager / shared_sequence as window
        submissions; without the lock they can resolve and advance the hint
        concurrently with a lock-held payload cycle.

        Cheap no-op filters run before the lock. The hold is capped with
        ``submit_hold_timeout_secs`` like ``_maybe_submit``. The lock is
        non-reentrant: a custom use case must not call back into a lock-taking
        worker method from ``handle_rewards_settled`` (deadlock).

        Locking runs only when the caller supplied a shared ``lock`` (with or
        without ``shared_sequence``). Single-worker setups keep the private
        lock and skip serialization so timing is unchanged.

        The websocket event dispatcher ``await``s this callback, so the locked
        work is scheduled on a detached task: holding the submit lock must not
        stall the reader (and every other subscription on that client).
        """
        from allora_sdk.worker.autostake import extract_reward_amount_uallo

        if not isinstance(self.use_case, SupportsAutoStake) or self.use_case.autostake is None:
            return
        if getattr(event, "topic_id", None) != self.topic_id:
            return
        reward_uallo = extract_reward_amount_uallo(event, self.address)
        if reward_uallo is None or reward_uallo <= 0:
            return

        if not self._external_submit_lock:
            await self.use_case.handle_rewards_settled(event, block_height)
            return

        # Avoid scheduling work that outlives shutdown. The real race is after
        # the lock is acquired (see `_autostake_under_submit_lock`); cleanup and
        # this callback share one event loop, so nothing can interleave between
        # this flag read and create_task.
        if self._shutting_down:
            return
        task = asyncio.create_task(
            self._autostake_under_submit_lock(event, block_height),
            name=f"autostake-topic-{self.topic_id}",
        )
        self._autostake_tasks.add(task)
        task.add_done_callback(self._autostake_task_done)

    def _autostake_task_done(self, task: asyncio.Task) -> None:
        self._autostake_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                f"❌ Autostake task failed for topic {self.topic_id}: {exc}",
                exc_info=exc,
            )

    async def _autostake_under_submit_lock(
        self,
        event: EventRewardsSettled,
        block_height: int | None = None,
    ) -> None:
        async with self._submit_lock:
            # Cleanup cancels startup/faucet tasks before autostake tasks, so a
            # waiter already queued on this lock can acquire it mid-shutdown.
            if self._shutting_down:
                return
            hold = async_timeout.timeout(self.submit_hold_timeout_secs)
            try:
                async with hold:
                    await self.use_case.handle_rewards_settled(event, block_height)
            except asyncio.TimeoutError:
                if not hold.expired:
                    raise
                logger.error(
                    f"❌ Autostake for topic {self.topic_id} exceeded "
                    f"{self.submit_hold_timeout_secs}s while holding submit lock; abandoned"
                )

    async def _current_block_height(self) -> Optional[int]:
        """Latest committed block height, or None when it cannot be read."""
        try:
            resp = await self.client.tendermint.query.get_latest_block(GetLatestBlockRequest())
            block = resp.sdk_block or resp.block
            if block is None or block.header is None:
                return None
            return int(block.header.height)
        except Exception as exc:
            logger.debug(f"Could not read latest block height for submission jitter: {exc}")
            return None

    async def _submission_timeout_height(self, nonce: int) -> Optional[int]:
        """Last block at which this role's payload for ``nonce`` is accepted.

        Worker and reputer windows differ, so the use case owns the
        calculation. ``SupportsSubmissionDeadline`` is optional on custom use
        cases; None means the deadline is unknown. Use cases handle their own
        query failures, so an exception here is a bug and propagates.
        """
        if isinstance(self.use_case, SupportsSubmissionDeadline):
            return await self.use_case.submission_timeout_height(nonce)

        # From Python 3.12 the protocol check ignores __getattr__, so a wrapper
        # delegating to a supporting use case fails it.
        resolve = getattr(self.use_case, "submission_timeout_height", None)
        if resolve is None:
            return None
        return await resolve(nonce)

    async def _plan_submission_jitter(self, nonce: int, budget: float) -> JitterPlan:
        """Resolve the deadline and height once, and draw one jitter delay.

        ``budget`` is the time in seconds for the lookups and the delay
        together. The draw is capped at what the lookups leave of it: a larger
        draw would be cut off at the end of the budget, so workers with slow
        lookups would all submit at that same moment.

        ``SUBMISSION_JITTER_HEADROOM_BLOCKS`` are held back from the remaining
        window so the payload can still be built, broadcast and included.

        The height is read here rather than taken from the window event: time
        spent on earlier nonces or waiting for the submit lock would make the
        event height stale and overstate the time left.

        The delay is 0 when no time is left beyond that headroom, so the caller
        submits immediately.
        When the deadline or current height is unknown the draw has no window
        cap, only the budget, rather than refusing to jitter.
        """
        loop = asyncio.get_running_loop()
        budget_ends_at = loop.time() + budget
        latest_start_height: Optional[int] = None
        height: Optional[int] = None

        timeout_height = await self._submission_timeout_height(nonce)
        if timeout_height is not None:
            latest_start_height = timeout_height - SUBMISSION_JITTER_HEADROOM_BLOCKS
            height = await self._current_block_height()

        cap = min(self.submission_jitter_secs, max(0.0, budget_ends_at - loop.time()))
        if latest_start_height is not None and height is not None:
            cap = min(cap, max(0, latest_start_height - height) * self.block_duration_secs)

        return JitterPlan(
            delay=random.uniform(0.0, cap) if cap > 0 else 0.0,
            latest_start_height=latest_start_height,
            height=height,
        )

    async def _sleep_for_jitter(self, ctx: Context, delay: float) -> bool:
        """Sleep ``delay`` seconds; False if ``ctx`` was cancelled meanwhile.

        ``_apply_submission_jitter`` cancels this sleep on shutdown.
        """
        await asyncio.sleep(delay)
        return not ctx.is_cancelled()

    async def _wait_for_jitter_window(self, ctx: Context, plan: JitterPlan) -> bool:
        """Wait out the planned delay, or less if the chain nears the deadline.

        The delay was capped using an estimated block duration, so blocks that
        arrive faster than estimated could use up the window mid-wait. When
        that is possible, polling the height ends the wait once only the
        reserved headroom is left.

        Returns True when it is time to submit, False when cancelled.
        ``_apply_submission_jitter`` interrupts the wait on shutdown.
        """
        if plan.latest_start_height is None or not plan.deadline_reachable_during_delay():
            return await self._sleep_for_jitter(ctx, plan.delay)

        loop = asyncio.get_running_loop()
        wait_until = loop.time() + plan.delay
        while (remaining := wait_until - loop.time()) > 0:
            await asyncio.sleep(min(SUBMISSION_JITTER_POLL_SECS, remaining))
            height = await self._height_within(wait_until - loop.time())
            if height is not None and height >= plan.latest_start_height:
                break
        return not ctx.is_cancelled()

    async def _height_within(self, timeout: float) -> Optional[int]:
        """Latest block height, or None if it cannot be read within ``timeout`` seconds."""
        if timeout <= 0:
            return None
        try:
            return await asyncio.wait_for(self._current_block_height(), timeout=timeout)
        except asyncio.TimeoutError:
            return None

    async def _draw_and_wait_jitter(self, ctx: Context, nonce: int, budget: float) -> bool:
        """Plan this nonce's jitter within ``budget`` seconds and wait it out; False when cancelled."""
        plan = await self._plan_submission_jitter(nonce, budget)
        if plan.delay <= 0:
            return not ctx.is_cancelled()

        logger.info(
            f"   Submission jitter: sleeping {plan.delay:.2f}s before nonce {nonce} "
            f"(topic={self.topic_id})"
        )
        return await self._wait_for_jitter_window(ctx, plan)

    async def _apply_submission_jitter(self, ctx: Context, nonce: int) -> bool:
        """Take this nonce's one jitter sleep before payload construction.

        Whichever submission path (window event or polling) reaches a nonce
        first takes the sleep; later cycles see the nonce in
        ``_jittered_nonces`` (or the shared ``jittered`` set, for siblings on
        the same submit lock) and submit without sleeping again. Returns False
        when the worker is cancelled, in which case the caller must not submit.

        Chain lookups count against the jitter: the whole operation gets
        ``submission_jitter_secs``, after which the nonce is ready to submit.
        The operation is always drained before returning, so a stalled RPC
        cannot outlive the caller's claim on the nonce or hold up shutdown.

        The nonce is recorded once its jitter is complete or the budget is
        spent. A cancelled wait or a failed deadline lookup is not recorded, so
        the next cycle retries it. Until then ``_claimed_nonces`` keeps
        overlapping cycles away.

        Must not be called while holding ``_submit_lock``: same-wallet workers
        share it, and a sleeping worker would block all of them.
        """
        if self.submission_jitter_secs <= 0:
            return True

        shared = self._shared_topic_nonces()
        if nonce in self._jittered_nonces or (
            shared is not None and nonce in shared.jittered
        ):
            return True

        budget = self.submission_jitter_secs
        operation = asyncio.create_task(self._draw_and_wait_jitter(ctx, nonce, budget))
        cancellation = asyncio.create_task(ctx.wait_for_cancellation())
        try:
            done, _ = await asyncio.wait(
                {operation, cancellation},
                timeout=budget,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            operation.cancel()
            cancellation.cancel()
            await asyncio.gather(operation, cancellation, return_exceptions=True)

        if ctx.is_cancelled():
            return False
        if operation in done and not operation.result():
            return False

        self._jittered_nonces.add(nonce)
        if shared is not None:
            shared.jittered.add(nonce)
        return True

    @asynccontextmanager
    async def _submit_hold(self) -> AsyncIterator[async_timeout.Timeout]:
        """Hold ``_submit_lock`` for at most ``submit_hold_timeout_secs``.

        Exceeding the hold is logged and swallowed; callers check ``expired``
        on the yielded timeout to tell that the work was abandoned.
        """
        async with self._submit_lock:
            hold = async_timeout.timeout(self.submit_hold_timeout_secs)
            try:
                async with hold:
                    yield hold
            except asyncio.TimeoutError:
                # gRPC deadlines are also TimeoutError; only swallow our own.
                if not hold.expired:
                    raise
                logger.error(
                    f"❌ Submission for topic {self.topic_id} exceeded {self.submit_hold_timeout_secs}s; abandoned"
                )

    async def _maybe_submit(self, ctx: Context, nonce: Optional[int] = None):
        """Submit every eligible open nonce, including ``nonce`` if given.

        Without jitter, selection and submission share one lock hold. With
        jitter, each phase takes its own hold and the waits happen between
        them, so same-wallet workers can submit while this one sleeps.
        """
        await self._ensure_initialized()

        if ctx.is_cancelled():
            return

        if self.submission_jitter_secs > 0:
            await self._submit_with_jitter(ctx, nonce)
            return

        async with self._submit_hold():
            await self._maybe_submit_impl(ctx, nonce)

    def _shared_topic_nonces(self) -> Optional[_SharedTopicNonces]:
        """Lock-scoped coordination state for workers sharing an external submit lock."""
        if not self._external_submit_lock:
            return None
        by_topic = _SHARED_LOCK_NONCES.setdefault(self._submit_lock, {})
        chain_id = self._chain_id
        if chain_id is None:
            net = getattr(self.client, "network", None)
            chain_id = getattr(net, "chain_id", None)
        key = (chain_id, self.address, str(self.use_case.name()), self.topic_id)
        return by_topic.setdefault(key, _SharedTopicNonces())

    def _is_nonce_submitted(self, nonce: int) -> bool:
        """Whether this worker or a sibling on the shared submit lock already submitted ``nonce``."""
        if nonce in self.submitted_nonces:
            return True
        shared = self._shared_topic_nonces()
        return shared is not None and nonce in shared.submitted

    def _is_nonce_claimed(self, nonce: int) -> bool:
        """Whether this worker or a sibling on the shared submit lock is handling ``nonce``."""
        if nonce in self._claimed_nonces:
            return True
        shared = self._shared_topic_nonces()
        return shared is not None and nonce in shared.claimed

    def _claim_nonce(self, nonce: int) -> bool:
        """Claim ``nonce`` for this cycle, returning False if it is claimed or already submitted."""
        if self._is_nonce_claimed(nonce) or self._is_nonce_submitted(nonce):
            return False
        self._claimed_nonces.add(nonce)
        shared = self._shared_topic_nonces()
        if shared is not None:
            shared.claimed.add(nonce)
        return True

    def _release_nonce_claim(self, nonce: int) -> None:
        """Release this worker's claim on ``nonce`` and clear it from the shared set."""
        self._claimed_nonces.discard(nonce)
        shared = self._shared_topic_nonces()
        if shared is not None:
            shared.claimed.discard(nonce)

    def _record_submitted_nonce(self, nonce: int) -> None:
        """Record ``nonce`` as submitted locally and for siblings on the shared submit lock."""
        self.submitted_nonces.add(nonce)
        shared = self._shared_topic_nonces()
        if shared is not None:
            shared.submitted.add(nonce)

    async def _submit_with_jitter(self, ctx: Context, nonce: Optional[int]) -> None:
        """Select nonces, then wait out each one's jitter with the lock released."""
        claimed: list[int] = []
        async with self._submit_hold():
            selected = await self._select_submission_nonces(ctx, nonce)
            for selected_nonce in selected:
                if self._claim_nonce(selected_nonce):
                    claimed.append(selected_nonce)

        try:
            for selected_nonce in claimed:
                try:
                    if ctx.is_cancelled() or not await self._apply_submission_jitter(ctx, selected_nonce):
                        return
                    async with self._submit_hold() as hold:
                        # All of these can change while waiting for the lock.
                        if ctx.is_cancelled() or self._shutting_down:
                            return
                        if self._is_nonce_submitted(selected_nonce):
                            continue
                        await self._submit_nonce(ctx, selected_nonce)
                    if hold.expired:
                        return
                finally:
                    self._release_nonce_claim(selected_nonce)
        finally:
            for remaining in claimed:
                self._release_nonce_claim(remaining)

    async def _maybe_submit_impl(self, ctx: Context, nonce: Optional[int] = None):
        """Select and submit without jitter; must be called while holding _submit_lock."""
        for selected_nonce in await self._select_submission_nonces(ctx, nonce):
            if not self._ctx or self._ctx.is_cancelled():
                break
            await self._submit_nonce(ctx, selected_nonce)

    async def _select_submission_nonces(self, ctx: Context, nonce: Optional[int] = None) -> list[int]:
        """Pick this cycle's nonces, oldest first, without submitting; requires _submit_lock."""
        if ctx.is_cancelled():
            return []

        self._jittered_nonces.prune_older_than(24 * 60 * 60)
        shared = self._shared_topic_nonces()
        if shared is not None:
            shared.jittered.prune_older_than(24 * 60 * 60)

        can_submit = await self.use_case.worker_is_whitelisted()
        if not can_submit:
            logger.error(
                f"❌ The wallet {self.address} is not permitted to submit as "
                f"{self.use_case.name()} on topic {self.topic_id}. Permission is a "
                f"three-gate check (topic list, global role list, global actor list); "
                f"a gate that is off allows everyone. Topic worker membership does not "
                f"grant forecast permission."
            )
            self.stop()
            return []

        sequential = self.use_case.requires_sequential_nonces()

        # catch errors so that `nonce` is still processed if query fails
        try:
            nonces = await self.use_case.get_unfulfilled_nonces()
        except Exception as err:
            logger.warning(f"   Failed querying unfulfilled nonces for topic {self.topic_id}: {err}")
            if sequential:
                # Without the full set of open nonces it is unknown whether an
                # older one is still open, and submitting a newer nonce past
                # an open older one loses the submission. Wait for the next cycle.
                logger.warning(f"   Skipping this cycle for topic {self.topic_id}: open nonces unknown")
                return []
            nonces = set()

        if sequential:
            new_nonces = self._select_sequential_nonce(nonces, nonce)
        else:
            new_nonces = {n for n in nonces if not self._is_nonce_submitted(n)}
            if nonce is not None and not self._is_nonce_submitted(nonce):
                new_nonces.add(nonce)

        nonces_str     = f"{nonces}" if len(nonces) > 0 else "-"
        new_nonces_str = f"{new_nonces}" if len(new_nonces) > 0 else "-"
        logger.info(f"   Topic {self.topic_id}: unfulfilled nonces: {nonces_str}")
        logger.info(f"   Our unfulfilled nonces: {new_nonces_str}")

        selected = sorted(new_nonces)
        if len(selected) > self.max_unfulfilled_nonces:
            skipped = len(selected) - self.max_unfulfilled_nonces
            logger.warning(
                f"   {skipped} old unfulfilled nonces skipped, submitting the latest {self.max_unfulfilled_nonces}"
            )
            selected = selected[-self.max_unfulfilled_nonces:]
        return selected

    async def _submit_nonce(self, ctx: Context, nonce: int) -> None:
        """Submit one nonce and record the outcome; requires _submit_lock."""
        # TxManager resolves the account sequence at build time (and
        # re-resolves it on its retries), applying any shared sequence hint
        # there. Precomputing base_sequence + i here goes stale whenever an
        # earlier submission ends without consuming a sequence.
        logger.info(f"👉 Found new nonce {nonce} for topic {self.topic_id}, submitting...")
        result = None
        try:
            # Each use case resolves its own topic and sizes its payload
            # timeout from it, so the worker no longer carries the topic.
            # Account sequence (including any shared hint) is owned by TxManager.
            result = await self.use_case.submit(nonce, None)
            if isinstance(result, AlreadySubmittedError):
                logger.info(f"⚠️ Already submitted for this epoch: topic_id={self.topic_id} nonce={nonce} code={result.code}")
                self._record_submitted_nonce(nonce)

            elif isinstance(result, TxExpiredError):
                # No broadcast is still outstanding: the window closed
                # before one could land, and the chain rejects expired txs.
                # The nonce is dead, so record it and stop re-processing it.
                # A broadcast whose inclusion is still unknown arrives as
                # TxTimeoutError and stays open.
                logger.warning(f"⚠️ Submission window closed before the payload landed: topic_id={self.topic_id} nonce={nonce} {str(result)}")
                self._record_submitted_nonce(nonce)

            elif isinstance(result, TxError):
                if is_permission_denied_code(result.code):
                    logger.error(
                        f"❌ Permission denied submitting for this epoch: "
                        f"topic_id={self.topic_id} nonce={nonce} "
                        f"codespace={result.codespace} code={result.code} {str(result)}"
                    )
                else:
                    logger.error(
                        f"❌ Error submitting for this epoch: "
                        f"topic_id={self.topic_id} nonce={nonce} {str(result)}"
                    )
                self._record_submitted_nonce(nonce)

            elif isinstance(result, TxTimeoutError):
                logger.error(f"⚠️ Transaction timed out: topic_id={self.topic_id} nonce={nonce}")

            elif isinstance(result, BaseException) and is_block_not_ready(result):
                # Transient: the node answering queries has not produced
                # this nonce's block yet. Deliberately do not record the
                # nonce -- the existing polling / window-event cycle
                # retries it, exactly like TxTimeoutError.
                logger.warning(
                    f"⚠️ Block for nonce {nonce} is not produced yet; retrying: {result}"
                )

            elif isinstance(result, PermissionQueryUnavailable):
                # Only the pre-broadcast permission query. A callback
                # TimeoutError is a normal Exception and records the nonce.
                logger.warning(
                    f"⚠️ Permission query unavailable for topic {self.topic_id} "
                    f"nonce {nonce}; retrying: {result}"
                )

            elif isinstance(result, Exception):
                # Errors are returned, not raised: pass the traceback
                # explicitly (the only trace for custom use cases).
                logger.error(
                    f"❌ Error submitting for nonce {nonce}: {type(result).__name__}: {result}",
                    exc_info=(type(result), result, result.__traceback__),
                )
                self._record_submitted_nonce(nonce)

            elif result:
                if self._chain_id == "allora-mainnet-1":
                    explorer_url = f"https://explorer.allora.network/explorer/transactions/{result.tx_result.txhash}"
                elif self._chain_id == "allora-testnet-1":
                    explorer_url = f"https://testnet.explorer.allora.network/explorer/transactions/{result.tx_result.txhash}"
                else:
                    explorer_url = f"unknown (chain ID: {self._chain_id})"

                logger.info(f"✅ Successfully submitted: topic={self.topic_id} nonce={nonce}")
                logger.info(f"     - Transaction hash: {result.tx_result.txhash}")
                logger.info(f"     - View on explorer: {explorer_url}")
                self._record_submitted_nonce(nonce)

            resp = await self.client.bank.query.balance(QueryBalanceRequest(address=self.address, denom="uallo"))
            if resp.balance is None:
                logger.error(f"❌ Could not check balance for {self.address}")
                return

            await self._log_balance()
            # Detached: an accepted request polls for minutes, and this
            # runs while holding the submit lock.
            self._spawn_faucet_top_up()

        except Exception as e:
            logger.error(f"❌ Error submitting for nonce {nonce}: {e}")

        finally:
            # disallow unbounded growth of the nonce tracking set with a reasonable default
            self.submitted_nonces.prune_older_than(24 * 60 * 60)
            shared = self._shared_topic_nonces()
            if shared is not None:
                shared.submitted.prune_older_than(24 * 60 * 60)

            # inform whatever is listening about the result
            if (
                not ctx.is_cancelled() and
                self._queue is not None and
                result is not None
            ):
                await self._queue.put(result)

    def _select_sequential_nonce(self, open_nonces: set[int], event_nonce: Optional[int]) -> set[int]:
        """Pick the single nonce to submit when nonces must be handled in order.

        Only the oldest open nonce is eligible. If it was already submitted
        (or given up on) nothing is submitted until it closes, even when newer
        windows are open, because a newer submission made while an older nonce
        is open is consumed and discarded by the older nonce's close.
        """
        candidates = set(open_nonces)
        if event_nonce is not None:
            candidates.add(event_nonce)
        if not candidates:
            return set()
        oldest = min(candidates)
        if self._is_nonce_submitted(oldest):
            newer = sorted(n for n in candidates if n > oldest)
            if newer:
                logger.info(
                    f"   Topic {self.topic_id}: waiting for nonce {oldest} to close before submitting {newer}"
                )
            return set()
        return {oldest}


    async def _cleanup(self, ctx: Context):
        logger.debug("Cleaning up worker resources")

        # Set before cancelling: a concurrent poller reaching
        # _spawn_startup_step_retry between the cancel and ctx.cleanup() would
        # otherwise start a replacement that survives shutdown.
        self._shutting_down = True

        # run(timeout=...) reaches cleanup without cancelling the context.
        # Cancelling it also stops window events from starting new jitter tasks.
        ctx.cancel()

        jitter_tasks = list(self._jitter_tasks)
        for jitter_task in jitter_tasks:
            jitter_task.cancel()
        await asyncio.gather(*jitter_tasks, return_exceptions=True)
        self._jitter_tasks.clear()

        # A detached startup retry outlives the worker otherwise: the faucet
        # step polls balance for minutes, so it would keep issuing network
        # requests after shutdown.
        task = self._startup_retry_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._startup_retry_task = None

        task = self._faucet_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        self._faucet_task = None

        tasks_set = getattr(self, "_autostake_tasks", None)
        if tasks_set:
            autostake_tasks = [t for t in list(tasks_set) if not t.done()]
            for t in autostake_tasks:
                t.cancel()
            if autostake_tasks:
                await asyncio.gather(*autostake_tasks, return_exceptions=True)
            tasks_set.clear()

        still_running = [fut for fut in getattr(self, "_faucet_io_futures", ()) if not fut.done()]
        if still_running:
            await asyncio.wait(still_running, timeout=FAUCET_DRAIN_TIMEOUT_SECS)

        for id in self._subscription_ids:
            try:
                await self.client.events.unsubscribe(id)
                logger.debug("WebSocket subscription cancelled")
            except Exception as e:
                logger.warning(f"Error during unsubscribe: {e}")
        self._subscription_ids.clear()

        await ctx.cleanup()
        self._queue = None
        self._ctx = None

        logger.debug("Worker cleanup completed")


    def stop(self):
        """Manually stop the worker (useful in notebook environments)."""
        if self._ctx:
            logger.debug("Manually stopping worker")
            self._ctx.cancel()
