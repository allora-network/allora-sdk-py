"""
Allora Worker

Async generator runtime for submitting inferer, forecaster, and reputer
payloads to the Allora network. Supports either a dedicated client per worker
(simple single-topic scripts) or an injected shared ``AlloraRPCClient``
(multi-topic / multi-wallet fleets sharing transport and per-wallet signing).
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import sys
from textwrap import dedent, indent
from typing import Any, AsyncIterator, Generic, Optional, TypeVar

import async_timeout

from allora_sdk.logging_config import setup_sdk_logging
from allora_sdk.rpc_client.chain_errors import is_permission_denied_code
from allora_sdk.rpc_client.client import AlloraRPCClient, resolve_tx_settings_from_env
from allora_sdk.rpc_client.client_websocket_events import EventAttributeCondition
from allora_sdk.rpc_client.compat import PermissionQueryUnavailable, epoch_nonce
from allora_sdk.rpc_client.config import AlloraNetworkConfig, AlloraWalletConfig
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import QueryBalanceRequest
from allora_sdk.rpc_client.protos.emissions.v10 import (
    EventReputerSubmissionWindowClosed,
    EventReputerSubmissionWindowOpened,
    EventRewardsSettled,
    EventWorkerSubmissionWindowClosed,
    EventWorkerSubmissionWindowOpened,
    GetTopicRequest,
)
from allora_sdk.rpc_client.protos.emissions.v9 import InputValueBundle
from allora_sdk.rpc_client.tx_manager import FeeTier, TxError, TxExpiredError, TxTimeoutError
from allora_sdk.utils import Context, TimestampOrderedSet, format_allo_from_uallo
from allora_sdk.worker.autostake import AutoStakeConfig, extract_reward_amount_uallo
from allora_sdk.worker.faucet import (
    FAUCET_POLL_INTERVAL_SECS,
    FAUCET_POLL_TIMEOUT_SECS,
    FAUCET_REQUEST_BELOW_UALLO,
    ensure_testnet_funded,
)
from allora_sdk.worker.forecaster import Forecaster, TForecasterRunFn, TForecasterRunFnResult
from allora_sdk.worker.inferer import Inferer, SanityCheckConfig, TInfererRunFn, TInfererRunFnResult
from allora_sdk.worker.reputer import Reputer, ReputerFn
from allora_sdk.worker.types import (
    AlreadySubmittedError,
    StopQueue,
    SupportsAutoStake,
    TQueueItem,
    TSubmissionWindowOpenEventType,
    UseCase,
    WorkerNotWhitelistedError,
    WorkerResult,
)
from allora_sdk.worker.utils import init_worker_wallet, is_block_not_ready

logger = logging.getLogger("allora_sdk")

SubmissionWindowOpenEventType = TypeVar(
    "SubmissionWindowOpenEventType",
    bound=TSubmissionWindowOpenEventType,
)
WorkerFnReturnType = TypeVar("WorkerFnReturnType")

DEFAULT_POLLING_INTERVAL_SECS = 120
POLLS_PER_WINDOW = 3
MIN_POLLING_INTERVAL_SECS = 5
DEFAULT_BLOCK_DURATION_SECS = 6.0
DEFAULT_MAX_UNFULFILLED_WORKER_NONCES = 10
DEFAULT_MAX_UNFULFILLED_REPUTER_NONCES = 10
DEFAULT_SUBMIT_HOLD_TIMEOUT_SECS = 30 * 60


def _resolve_client_and_wallet(
    *,
    client: Optional[AlloraRPCClient],
    wallet: Optional[AlloraWalletConfig],
    network: AlloraNetworkConfig,
    debug: bool,
    fee_granter: Optional[str],
    max_fees: Optional[int],
    account_sequence_retry_delay: Optional[float],
    gas_adjustment: Optional[float],
    base_gas: Optional[int],
    simulate_gas_from_start: Optional[bool],
    max_retries: Optional[int],
) -> tuple[AlloraRPCClient, Any]:
    """Return ``(client, wallet)`` either from an injected client or newly constructed."""
    if client is not None:
        if client.wallet is None:
            raise ValueError("Injected AlloraRPCClient must have a configured wallet")
        if wallet is not None:
            resolved = init_worker_wallet(wallet)
            if str(resolved.address()) != str(client.wallet.address()):
                raise ValueError(
                    f"wallet address {resolved.address()} does not match injected client "
                    f"wallet address {client.wallet.address()}"
                )
        return client, client.wallet

    wallet_initialized = init_worker_wallet(wallet)
    new_client = AlloraRPCClient(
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
    return new_client, wallet_initialized


class AlloraWorker(Generic[SubmissionWindowOpenEventType, WorkerFnReturnType]):
    """Async generator worker submitting predictions or losses to an Allora topic."""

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
        client: Optional[AlloraRPCClient] = None,
        install_signal_handlers: bool = True,
        auto_fund: bool = True,
    ) -> "AlloraWorker[EventWorkerSubmissionWindowOpened, TInfererRunFnResult]":
        """Create an ``AlloraWorker`` configured as an inferer."""
        rpc_client, wallet_initialized = _resolve_client_and_wallet(
            client=client,
            wallet=wallet,
            network=network,
            debug=debug,
            fee_granter=fee_granter,
            max_fees=max_fees,
            account_sequence_retry_delay=account_sequence_retry_delay,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            simulate_gas_from_start=simulate_gas_from_start,
            max_retries=max_retries,
        )
        return AlloraWorker[EventWorkerSubmissionWindowOpened, TInfererRunFnResult](
            use_case=Inferer(
                topic_id=topic_id,
                wallet=wallet_initialized,
                fee_tier=fee_tier,
                run=run,
                client=rpc_client,
                autostake=autostake,
                sanity_check=sanity_check,
            ),
            address=str(wallet_initialized.address()),
            client=rpc_client,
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
            install_signal_handlers=install_signal_handlers,
            auto_fund=auto_fund,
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
        client: Optional[AlloraRPCClient] = None,
        install_signal_handlers: bool = True,
        auto_fund: bool = True,
    ) -> "AlloraWorker[EventReputerSubmissionWindowOpened, InputValueBundle]":
        """Create an ``AlloraWorker`` configured as a reputer."""
        rpc_client, wallet_initialized = _resolve_client_and_wallet(
            client=client,
            wallet=wallet,
            network=network,
            debug=debug,
            fee_granter=fee_granter,
            max_fees=max_fees,
            account_sequence_retry_delay=account_sequence_retry_delay,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            simulate_gas_from_start=simulate_gas_from_start,
            max_retries=max_retries,
        )
        return AlloraWorker[EventReputerSubmissionWindowOpened, InputValueBundle](
            use_case=Reputer(
                reputer_fn=reputer_fn,
                fee_tier=fee_tier,
                topic_id=topic_id,
                client=rpc_client,
                min_stake_uallo=min_stake_uallo,
                wallet=wallet_initialized,
            ),
            address=str(wallet_initialized.address()),
            client=rpc_client,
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
            install_signal_handlers=install_signal_handlers,
            auto_fund=auto_fund,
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
        client: Optional[AlloraRPCClient] = None,
        install_signal_handlers: bool = True,
        auto_fund: bool = True,
    ) -> "AlloraWorker[EventWorkerSubmissionWindowOpened, TForecasterRunFnResult]":
        """Create an ``AlloraWorker`` configured as a forecaster."""
        rpc_client, wallet_initialized = _resolve_client_and_wallet(
            client=client,
            wallet=wallet,
            network=network,
            debug=debug,
            fee_granter=fee_granter,
            max_fees=max_fees,
            account_sequence_retry_delay=account_sequence_retry_delay,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            simulate_gas_from_start=simulate_gas_from_start,
            max_retries=max_retries,
        )
        return AlloraWorker[EventWorkerSubmissionWindowOpened, TForecasterRunFnResult](
            use_case=Forecaster(
                topic_id=topic_id,
                wallet=wallet_initialized,
                fee_tier=fee_tier,
                run=run,
                client=rpc_client,
                autostake=autostake,
            ),
            address=str(wallet_initialized.address()),
            client=rpc_client,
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
            install_signal_handlers=install_signal_handlers,
            auto_fund=auto_fund,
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
        install_signal_handlers: bool = True,
        auto_fund: bool = True,
    ) -> None:
        if use_case is None:
            raise ValueError("no use_case provided")
        if client is None:
            raise ValueError("no client provided")

        self.use_case = use_case
        self.client = client
        self.address = address
        self.api_key = (api_key if api_key is not None else os.getenv("ALLORA_API_KEY", "")).strip() or None
        self.topic_id = topic_id
        self.fee_tier = fee_tier
        self._explicit_polling_interval = polling_interval
        self.polling_interval = (
            polling_interval if polling_interval is not None else DEFAULT_POLLING_INTERVAL_SECS
        )
        self.block_duration_secs = block_duration_secs
        self.submit_hold_timeout_secs = submit_hold_timeout_secs
        self.max_unfulfilled_nonces = max(1, max_unfulfilled_nonces)
        self.show_banner = show_banner
        self.install_signal_handlers = install_signal_handlers
        self.auto_fund = auto_fund

        self._initialized = False
        self._polling_interval_derived = False
        self._init_lock = asyncio.Lock()
        self._chain_id: str = ""
        self._shutting_down = False

        self.submitted_nonces = TimestampOrderedSet()
        self._submit_lock = lock if lock is not None else asyncio.Lock()
        self._autostake_tasks: set[asyncio.Task[None]] = set()
        self._ctx: Optional[Context] = None
        self._queue: Optional[asyncio.Queue[TQueueItem[WorkerFnReturnType]]] = None
        self._subscription_ids: list[str] = []

        setup_sdk_logging(debug=debug)

    async def _ensure_initialized(self) -> None:
        """Run one-time chain validation, polling derivation, and best-effort startup steps."""
        if self._initialized and self._polling_interval_derived:
            return

        async with self._init_lock:
            if not self._initialized:
                self._chain_id = await self.client.raise_for_chain_id_mismatch()
                topic = await self._derive_polling_interval()
                self._initialized = True
                await self._run_optional_startup(topic)
            elif not self._polling_interval_derived:
                await self._derive_polling_interval()

    async def _run_optional_startup(self, topic: Optional[Any]) -> None:
        """Best-effort banner, balance log, and one-shot testnet faucet funding."""
        try:
            await self._show_banner(topic)
        except Exception as err:
            logger.warning("Startup banner failed, continuing: %s", err)

        try:
            await self._log_balance()
        except Exception as err:
            logger.warning("Initial balance check failed, continuing: %s", err)

        if not self.auto_fund:
            return

        forge_url = getattr(self.client.network, "forge_url", None)
        try:
            await ensure_testnet_funded(
                chain_id=self._chain_id,
                address=self.address,
                forge_url=forge_url if isinstance(forge_url, str) else None,
                api_key=self.api_key,
                get_balance_uallo=self._query_balance_uallo,
                min_balance_uallo=FAUCET_REQUEST_BELOW_UALLO,
                poll_interval_secs=FAUCET_POLL_INTERVAL_SECS,
                poll_timeout_secs=FAUCET_POLL_TIMEOUT_SECS,
            )
        except Exception as err:
            logger.warning("Startup testnet funding failed, continuing: %s", err)

    async def _derive_polling_interval(self) -> Optional[Any]:
        """Derive fallback polling cadence from the topic's submission window."""
        topic = None
        try:
            resp = await self.client.emissions.query.get_topic(GetTopicRequest(topic_id=int(self.topic_id)))
            topic = resp.topic
        except Exception as err:
            logger.warning("Could not read topic %d: %s", self.topic_id, err)

        if self._explicit_polling_interval is not None:
            self._polling_interval_derived = topic is not None
            return topic

        window_blocks = int(getattr(topic, "worker_submission_window", 0) or 0) if topic else 0
        if window_blocks <= 0:
            logger.warning(
                "No usable submission window for topic %d; polling every %ds.",
                self.topic_id,
                self.polling_interval,
            )
            return topic

        window_secs = window_blocks * self.block_duration_secs
        self.polling_interval = max(
            MIN_POLLING_INTERVAL_SECS,
            min(int(window_secs / POLLS_PER_WINDOW), DEFAULT_POLLING_INTERVAL_SECS),
        )
        logger.info(
            "Polling every %ds (topic %d window %d blocks ~ %.0fs)",
            self.polling_interval,
            self.topic_id,
            window_blocks,
            window_secs,
        )
        self._polling_interval_derived = True
        return topic

    async def _show_banner(self, topic: Optional[Any] = None) -> None:
        if topic is None:
            try:
                resp = await self.client.emissions.query.get_topic(GetTopicRequest(topic_id=int(self.topic_id)))
                topic = resp.topic
            except Exception as err:
                logger.warning("Could not read topic %d for banner: %s", self.topic_id, err)

        if self.show_banner:
            print(
                indent(
                    dedent(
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
                    ),
                    "   ",
                )
            )
        else:
            print(
                f"Allora Worker - Chain: {self._chain_id}, Topic: {topic.metadata if topic else '-'} "
                f"(ID: {self.topic_id}), Address: {self.address}, Role: {self.use_case.name().upper()}"
            )

    async def _query_balance_uallo(self) -> int:
        resp = await self.client.bank.query.balance(QueryBalanceRequest(address=self.address, denom="uallo"))
        if resp.balance is None:
            raise RuntimeError(f"could not check balance for {self.address}")
        return int(resp.balance.amount)

    async def _log_balance(self) -> None:
        balance = await self._query_balance_uallo()
        logger.info("Worker wallet: %s  ||  Balance: %s", self.address, format_allo_from_uallo(balance))

    def _detect_environment(self) -> str:
        if "ipykernel" in sys.modules:
            return "jupyter"
        if "google.colab" in sys.modules:
            return "colab"
        return "shell"

    def _setup_signal_handlers(self, ctx: Context) -> None:
        if not self.install_signal_handlers or self._detect_environment() != "shell":
            return

        sigint_received = False

        def signal_handler(signum: int, _frame: Any) -> None:
            nonlocal sigint_received
            if signum == signal.SIGINT:
                if not sigint_received:
                    logger.info("Received SIGINT, initiating graceful shutdown (Ctrl-C again to force exit)")
                    sigint_received = True
                    ctx.cancel()
                else:
                    logger.warning("Force exiting due to repeated SIGINT")
                    sys.exit(1)
            else:
                logger.info("Received signal %d, initiating graceful shutdown", signum)
                ctx.cancel()

        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal_handler)

    async def run(
        self,
        timeout: Optional[float] = None,
    ) -> AsyncIterator[WorkerResult[WorkerFnReturnType] | Exception]:
        """Run the worker loop and yield submission results or errors as they occur."""
        self._shutting_down = False
        await self._ensure_initialized()

        if self._ctx and not self._ctx.is_cancelled():
            raise RuntimeError("Worker is already running")

        ctx = Context()
        self._ctx = ctx
        self._queue = asyncio.Queue()
        self._setup_signal_handlers(ctx)

        try:
            async with self._submit_lock:
                did_register = await self.use_case.initialize()
            if did_register:
                logger.info("Registered %s %s for topic %d", self.use_case.name(), self.address, self.topic_id)

            if timeout:
                try:
                    async with async_timeout.timeout(timeout):
                        async for item in self._run_with_context(ctx):
                            yield item
                except asyncio.TimeoutError:
                    logger.debug("Worker stopped after %ss timeout", timeout)
            else:
                async for item in self._run_with_context(ctx):
                    yield item
        except (asyncio.CancelledError, KeyboardInterrupt):
            ctx.cancel()
        finally:
            await self._cleanup(ctx)

    async def _run_with_context(
        self,
        ctx: Context,
    ) -> AsyncIterator[WorkerResult[WorkerFnReturnType] | Exception]:
        polling = asyncio.create_task(self._polling_worker(ctx))
        ctx.add_cleanup_task(polling)

        await self._subscribe_websocket_events()

        while not ctx.is_cancelled():
            if self._queue is None:
                break
            try:
                result = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                if isinstance(result, StopQueue):
                    break
                yield result
            except asyncio.TimeoutError:
                continue

    async def _polling_worker(self, ctx: Context) -> None:
        await self._ensure_initialized()
        while not ctx.is_cancelled():
            try:
                await self._maybe_submit(ctx)
            except asyncio.CancelledError:
                self.stop()
                break
            except asyncio.TimeoutError:
                pass
            except WorkerNotWhitelistedError:
                logger.error("Wallet %s is not permitted to submit on topic %d.", self.address, self.topic_id)
                self.stop()
                break
            except Exception as err:
                logger.error("Error in polling worker for topic %d: %s", self.topic_id, err)

            await asyncio.sleep(self.polling_interval)

    async def _subscribe_websocket_events(self) -> None:
        await self._ensure_initialized()
        topic_cond = [EventAttributeCondition("topic_id", "=", f'"{self.topic_id}"')]

        sub_id = await self.client.events.subscribe_new_block_events_typed(
            EventWorkerSubmissionWindowOpened,
            topic_cond,
            self._handle_submission_window_opened_event,
        )
        self._subscription_ids.append(sub_id)

        sub_id = await self.client.events.subscribe_new_block_events_typed(
            EventReputerSubmissionWindowOpened,
            topic_cond,
            self._handle_submission_window_opened_event,
        )
        self._subscription_ids.append(sub_id)

        if isinstance(self.use_case, SupportsAutoStake) and self.use_case.autostake is not None:
            sub_id = await self.client.events.subscribe_new_block_events_typed(
                EventRewardsSettled,
                topic_cond,
                self._handle_rewards_settled,
            )
            self._subscription_ids.append(sub_id)

        # Diagnostic close logs last so server-side subscription caps drop logs first.
        sub_id = await self.client.events.subscribe_new_block_events_typed(
            EventWorkerSubmissionWindowClosed,
            topic_cond,
            lambda evt, height: logger.debug(
                "Worker window closed topic=%d nonce=%s height=%d",
                self.topic_id,
                epoch_nonce(evt, "nonce_block_height"),
                height,
            ),
        )
        self._subscription_ids.append(sub_id)

        sub_id = await self.client.events.subscribe_new_block_events_typed(
            EventReputerSubmissionWindowClosed,
            topic_cond,
            lambda evt, height: logger.debug(
                "Reputer window closed topic=%d nonce=%s height=%d",
                self.topic_id,
                epoch_nonce(evt, "nonce_block_height"),
                height,
            ),
        )
        self._subscription_ids.append(sub_id)

    async def _handle_submission_window_opened_event(
        self,
        event: SubmissionWindowOpenEventType,
        height: int,
    ) -> None:
        if not isinstance(event, self.use_case.submission_window_event_type()):
            return
        nonce = epoch_nonce(event, "nonce_block_height")
        if nonce <= 0:
            logger.error("Refusing submission for topic %d: invalid event nonce %d", self.topic_id, nonce)
            return

        await self._ensure_initialized()
        ctx = self._ctx
        if ctx is None or ctx.is_cancelled():
            return

        try:
            await self._maybe_submit(ctx, nonce)
        except Exception as err:
            logger.error("Error handling window event for topic %d: %s", self.topic_id, err)

    async def _handle_rewards_settled(
        self,
        event: EventRewardsSettled,
        block_height: int | None = None,
    ) -> None:
        if not isinstance(self.use_case, SupportsAutoStake) or self.use_case.autostake is None:
            return
        if getattr(event, "topic_id", None) != self.topic_id:
            return
        reward_uallo = extract_reward_amount_uallo(event, self.address)
        if reward_uallo is None or reward_uallo <= 0 or self._shutting_down:
            return

        task = asyncio.create_task(
            self._run_autostake(event, block_height),
            name=f"autostake-topic-{self.topic_id}",
        )
        self._autostake_tasks.add(task)
        task.add_done_callback(self._autostake_task_done)

    async def _run_autostake(self, event: EventRewardsSettled, block_height: int | None) -> None:
        if not isinstance(self.use_case, SupportsAutoStake):
            return
        async with self._submit_lock:
            if self._shutting_down:
                return
            hold = async_timeout.timeout(self.submit_hold_timeout_secs)
            try:
                async with hold:
                    await self.use_case.handle_rewards_settled(event, block_height)
            except asyncio.TimeoutError:
                if not hold.expired:
                    raise
                logger.error("Autostake for topic %d exceeded %ss; abandoned", self.topic_id, self.submit_hold_timeout_secs)

    def _autostake_task_done(self, task: asyncio.Task[None]) -> None:
        self._autostake_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("Autostake task failed for topic %d: %s", self.topic_id, exc, exc_info=exc)

    async def _maybe_submit(self, ctx: Context, nonce: Optional[int] = None) -> None:
        await self._ensure_initialized()
        if ctx.is_cancelled():
            return

        async with self._submit_lock:
            hold = async_timeout.timeout(self.submit_hold_timeout_secs)
            try:
                async with hold:
                    await self._maybe_submit_impl(ctx, nonce)
            except asyncio.TimeoutError:
                if not hold.expired:
                    raise
                logger.error(
                    "Submission for topic %d exceeded %ss; abandoned",
                    self.topic_id,
                    self.submit_hold_timeout_secs,
                )

    async def _maybe_submit_impl(self, ctx: Context, nonce: Optional[int] = None) -> None:
        """Core submission pass; called while holding ``_submit_lock``."""
        if ctx.is_cancelled():
            return

        if not await self.use_case.worker_is_whitelisted():
            logger.error(
                "Wallet %s is not permitted to submit as %s on topic %d.",
                self.address,
                self.use_case.name(),
                self.topic_id,
            )
            self.stop()
            return

        sequential = self.use_case.requires_sequential_nonces()
        try:
            nonces = await self.use_case.get_unfulfilled_nonces()
        except Exception as err:
            logger.warning("Failed querying unfulfilled nonces for topic %d: %s", self.topic_id, err)
            if sequential:
                return
            nonces = set()

        if sequential:
            new_nonces = self._select_sequential_nonce(nonces, nonce)
        else:
            new_nonces = {n for n in nonces if n not in self.submitted_nonces}
            if nonce is not None and nonce not in self.submitted_nonces:
                new_nonces.add(nonce)

        ordered = sorted(new_nonces)
        if len(ordered) > self.max_unfulfilled_nonces:
            ordered = ordered[-self.max_unfulfilled_nonces:]

        for target_nonce in ordered:
            if not self._ctx or self._ctx.is_cancelled():
                break
            await self._submit_nonce(ctx, target_nonce)

    async def _submit_nonce(self, ctx: Context, nonce: int) -> None:
        """Submit a single nonce, record terminal outcomes, and publish to the output queue."""
        result: Any = None
        try:
            result = await self.use_case.submit(nonce, None)
            if isinstance(result, AlreadySubmittedError):
                logger.info("Already submitted: topic=%d nonce=%d code=%s", self.topic_id, nonce, result.code)
                self.submitted_nonces.add(nonce)
            elif isinstance(result, TxExpiredError):
                logger.warning(
                    "Submission window closed before the payload landed: topic_id=%d nonce=%d %s",
                    self.topic_id,
                    nonce,
                    result,
                )
                self.submitted_nonces.add(nonce)
            elif isinstance(result, TxError):
                if is_permission_denied_code(result.code):
                    logger.error(
                        "Permission denied submitting for this epoch: topic_id=%d nonce=%d codespace=%s code=%s %s",
                        self.topic_id,
                        nonce,
                        result.codespace,
                        result.code,
                        result,
                    )
                else:
                    logger.error(
                        "Error submitting for this epoch: topic_id=%d nonce=%d %s",
                        self.topic_id,
                        nonce,
                        result,
                    )
                self.submitted_nonces.add(nonce)
            elif isinstance(result, TxTimeoutError):
                logger.error("Transaction timed out: topic_id=%d nonce=%d", self.topic_id, nonce)
            elif isinstance(result, Exception) and is_block_not_ready(result):
                logger.warning("Block for nonce %d is not produced yet; retrying: %s", nonce, result)
            elif isinstance(result, PermissionQueryUnavailable):
                logger.warning(
                    "Permission query unavailable for topic %d nonce %d; retrying: %s",
                    self.topic_id,
                    nonce,
                    result,
                )
            elif isinstance(result, Exception):
                logger.error(
                    "Error submitting for nonce %d: %s: %s",
                    nonce,
                    type(result).__name__,
                    result,
                    exc_info=(type(result), result, result.__traceback__),
                )
                self.submitted_nonces.add(nonce)
            elif isinstance(result, WorkerResult):
                logger.info(
                    "Submitted topic=%d nonce=%d tx=%s",
                    self.topic_id,
                    nonce,
                    result.tx_result.txhash,
                )
                self.submitted_nonces.add(nonce)
        except Exception as err:
            logger.error("Unexpected error submitting topic=%d nonce=%d: %s", self.topic_id, nonce, err)
        finally:
            self.submitted_nonces.prune_older_than(24 * 60 * 60)
            if not ctx.is_cancelled() and self._queue is not None and isinstance(result, (WorkerResult, Exception)):
                await self._queue.put(result)

    def _select_sequential_nonce(self, open_nonces: set[int], event_nonce: Optional[int]) -> set[int]:
        """Return only the oldest open nonce when sequential submission is required."""
        candidates = set(open_nonces)
        if event_nonce is not None:
            candidates.add(event_nonce)
        if not candidates:
            return set()
        oldest = min(candidates)
        if oldest in self.submitted_nonces:
            return set()
        return {oldest}

    async def _cleanup(self, ctx: Context) -> None:
        self._shutting_down = True

        autostake_tasks = [t for t in list(self._autostake_tasks) if not t.done()]
        for task in autostake_tasks:
            task.cancel()
        if autostake_tasks:
            await asyncio.gather(*autostake_tasks, return_exceptions=True)
        self._autostake_tasks.clear()

        for sub_id in self._subscription_ids:
            try:
                await self.client.events.unsubscribe(sub_id)
            except Exception as err:
                logger.warning("Error during unsubscribe: %s", err)
        self._subscription_ids.clear()

        await ctx.cleanup()
        self._queue = None
        self._ctx = None

    def stop(self) -> None:
        """Stop the worker cleanly."""
        if self._ctx:
            self._ctx.cancel()
        if self._queue is not None:
            try:
                self._queue.put_nowait(StopQueue())
            except asyncio.QueueFull:
                pass
