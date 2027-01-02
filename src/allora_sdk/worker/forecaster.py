import logging
from typing import Any, Dict, Optional
from cosmpy.aerial.wallet import Wallet
from allora_sdk.rpc_client.client import AlloraRPCClient
from allora_sdk.rpc_client.compat import can_submit_forecast
from allora_sdk.rpc_client.protos.emissions.v10 import (
    EventWorkerSubmissionWindowOpened,
    EventRewardsSettled,
    GetUnfulfilledWorkerNoncesRequest,
    IsWorkerRegisteredInTopicIdRequest,
)
from allora_sdk.rpc_client.chain_errors import is_already_submitted_code
from allora_sdk.rpc_client.dec_canonical import canonicalize_dec
from allora_sdk.rpc_client.tx_manager import FeeTier, TxError
from allora_sdk.worker.context import RunContext
from allora_sdk.worker.types import AlreadySubmittedError, SupportsSubmissionDeadline, TRunFn, UseCase, WorkerResult
from allora_sdk.worker.utils import is_block_not_ready, resolve_maybe_awaitable, resolve_topic, worker_submission_timeout_height
from allora_sdk.worker.autostake import AutoStakeConfig, AutoStakeRole, process_autostake_rewards_settled, validate_autostake_config

logger = logging.getLogger("allora_sdk")


# (epoch/nonce) -> {inferer_address: predicted_value}
TForecasterRunFnResult = Dict[str, float]
TForecasterRunFn = TRunFn[TForecasterRunFnResult]


class Forecaster:
    """
    Forecasters submit predictions for multiple inferers in a single transaction.

    The user-provided `forecast_fn` returns a dict mapping `inferer_address -> predicted_value`.
    The SDK converts this to the chain's `forecast_elements` format and submits it using
    `InsertWorkerPayloadRequest` (via `client.emissions.tx.insert_worker_payload`).
    """

    def __init__(
        self,
        wallet: Wallet,
        client: AlloraRPCClient,
        topic_id: int,
        run: TForecasterRunFn,
        fee_tier: FeeTier,
        autostake: AutoStakeConfig | None = None,
    ):
        self.wallet = wallet
        self.client = client
        self.topic_id = topic_id
        self.forecast_fn = run
        self.fee_tier = fee_tier
        self.autostake = autostake

        # Simple in-memory idempotence for rewards events
        self._last_autostake_key: tuple[int, int] | None = None

        # Topic metadata cache; resolved lazily so a failed lookup is retried
        # on the next submission instead of disabling expiry for the process.
        self._topic_cache: Any = None

    def name(self) -> str:
        return "forecaster"

    def submission_window_event_type(self):
        return EventWorkerSubmissionWindowOpened

    def requires_sequential_nonces(self) -> bool:
        # Worker nonces are independent: inferences are stored per nonce, so
        # several open nonces can be submitted in the same cycle.
        return False

    async def initialize(self) -> bool:
        # Validate autostake config early to fail fast
        await validate_autostake_config(
            autostake=self.autostake,
            topic_id=self.topic_id,
            client=self.client,
        )

        resp = await self.client.emissions.query.is_worker_registered_in_topic_id(
            IsWorkerRegisteredInTopicIdRequest(
                topic_id=self.topic_id,
                address=str(self.wallet.address()),
            ),
        )
        if resp.is_registered:
            return False

        logger.debug(f"Registering forecaster {str(self.wallet.address())} for topic {self.topic_id}")
        tx = await self.client.emissions.tx.register(
            topic_id=self.topic_id,
            owner_addr=str(self.wallet.address()),
            sender_addr=str(self.wallet.address()),
            is_reputer=False,
            fee_tier=FeeTier.PRIORITY,
        )
        await tx.wait()
        return True

    async def worker_is_whitelisted(self) -> bool:
        return await can_submit_forecast(
            self.client.emissions.query,
            str(self.wallet.address()),
            self.topic_id,
        )

    async def get_unfulfilled_nonces(self) -> set[int]:
        resp = await self.client.emissions.query.get_unfulfilled_worker_nonces(
            GetUnfulfilledWorkerNoncesRequest(topic_id=self.topic_id)
        )
        nonces = {x.block_height for x in resp.nonces.nonces} if resp.nonces is not None else set()
        return nonces

    async def handle_rewards_settled(self, event: EventRewardsSettled, block_height: int | None = None) -> None:
        """
        Handle EventRewardsSettled and auto-stake this worker's reward amount.
        """
        new_key = await process_autostake_rewards_settled(
            role=AutoStakeRole.FORECASTER,
            event=event,
            topic_id=self.topic_id,
            wallet_addr=str(self.wallet.address()),
            client=self.client,
            autostake=self.autostake,
            default_fee_tier=self.fee_tier,
            last_autostake_key=self._last_autostake_key,
        )
        if new_key is not None:
            self._last_autostake_key = new_key

    async def _cached_topic(self) -> Any:
        """Return the topic metadata, fetching it once and retrying on failure."""
        if self._topic_cache is None:
            self._topic_cache = await resolve_topic(self.client, self.topic_id)
        return self._topic_cache

    async def submission_timeout_height(self, nonce: int) -> int | None:
        """Last block at which a payload for ``nonce`` is accepted, or None if unknown."""
        topic = await self._cached_topic()
        if topic is None:
            return None
        return worker_submission_timeout_height(
            nonce, int(getattr(topic, "worker_submission_window", 0) or 0)
        )

    async def submit(self, nonce: int, account_seq: Optional[int]) -> WorkerResult[TForecasterRunFnResult] | TxError | Exception:
        try:
            if self.forecast_fn is None:
                return Exception("no forecast fn configured")

            run_context = RunContext(
                nonce = nonce,
                client = self.client,
                topic_id = self.topic_id
            )

            forecasts_raw = await resolve_maybe_awaitable(self.forecast_fn, run_context)
        except Exception as err:
            # Transient: the worker logs the retry and keeps the nonce open.
            if is_block_not_ready(err):
                return err
            # A bug in the user's forecast_fn: keep the traceback.
            logger.error(f"Forecast function failed for nonce {nonce}: {err}", exc_info=True)
            return err

        try:
            if not forecasts_raw:
                logger.warning("Empty forecasts dict provided, skipping submission")
                return Exception("Empty forecasts dict")

            # Convert to forecast_elements format: [{"inferer": addr, "value": str}, ...]
            forecast_elements = [
                {"inferer": addr, "value": canonicalize_dec(pred)}
                for addr, pred in sorted(forecasts_raw.items(), key=lambda kv: kv[0])
            ]

            timeout_height = await self.submission_timeout_height(nonce)

            pending = await self.client.emissions.tx.insert_worker_payload(
                topic_id=self.topic_id,
                inference_value=None,
                nonce=nonce,
                forecast_elements=forecast_elements,
                fee_tier=self.fee_tier,
                account_seq=account_seq,
                timeout_height=timeout_height,
            )
            resp = await pending.wait()

            return WorkerResult(submission=forecasts_raw, tx_result=resp)

        except TxError as err:
            already_submitted = False
            if is_already_submitted_code(err.code):
                already_submitted = True
            elif "already submitted" in (err.message or "").lower():
                already_submitted = True

            if already_submitted:
                return AlreadySubmittedError(
                    codespace=err.codespace,
                    code=err.code,
                    tx_hash=err.tx_hash,
                    message=err.message,
                )
            return err

        except Exception as err:
            return err


_implements: type[UseCase[EventWorkerSubmissionWindowOpened, TForecasterRunFnResult]] = Forecaster
_supports_deadline: type[SupportsSubmissionDeadline] = Forecaster
