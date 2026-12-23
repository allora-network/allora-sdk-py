import asyncio
import hashlib
import math
from enum import Enum
import bech32
import traceback
from grpclib.const import Status
from grpclib.exceptions import GRPCError
from datetime import datetime, timedelta
from decimal import Decimal
import logging
from typing import Any, Optional, Union, Dict, cast
from google.protobuf.message import Message

from cosmpy.aerial.wallet import Wallet
from cosmpy.crypto.address import Address
from cosmpy.aerial.tx import SigningCfg, Transaction, TxFee
from cosmpy.aerial.coins import Coin
from cosmpy.aerial.client.utils import ensure_timedelta
from cosmpy.protos.cosmos.tx.v1beta1.tx_pb2 import TxRaw as CosmpyTxRaw

from allora_sdk.rpc_client.chain_errors import (
    SDK_CODESPACE,
    SDK_ERR_TX_TIMEOUT_HEIGHT,
    is_mempool_full,
    is_tx_timeout_height,
    parse_abci_codespace_code,
)
from allora_sdk.rpc_client.config import AlloraNetworkConfig
from allora_sdk.rpc_client.sequence import SharedAccountSequence
from allora_sdk.rpc_client.protos.cosmos.auth.v1beta1 import QueryAccountInfoRequest, QueryAccountRequest
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import QueryBalanceRequest
from allora_sdk.rpc_client.protos.cosmos.base.abci.v1beta1 import TxResponse
from allora_sdk.rpc_client.protos.cosmos.base.tendermint.v1beta1 import GetLatestBlockRequest
from allora_sdk.rpc_client.protos.cosmos.tx.v1beta1 import BroadcastMode, BroadcastTxRequest, GetTxRequest, SimulateRequest
from allora_sdk.rpc_client.protos.feemarket.feemarket.v1 import GasPriceRequest, StateRequest, ParamsRequest
from allora_sdk.rpc_client.interfaces import (
    CosmosAuthV1Beta1QueryLike,
    CosmosBankV1Beta1QueryLike,
    CosmosBaseTendermintV1Beta1ServiceLike,
    CosmosTxV1Beta1ServiceLike,
    FeemarketFeemarketV1QueryLike,
)

# gRPC statuses that mean the Simulate RPC itself failed (deadline, peer down,
# cancelled). These are not message-handler rejects and must fall back to the
# static gas table rather than surface as TxError.
_SIMULATION_TRANSPORT_STATUSES = frozenset(
    {
        Status.CANCELLED,
        Status.DEADLINE_EXCEEDED,
        Status.RESOURCE_EXHAUSTED,
        Status.ABORTED,
        Status.UNAVAILABLE,
    }
)

logger = logging.getLogger("allora_sdk")

# Per-attempt gas escalation step for the submission retry ladder. Each attempt
# scales the *original* estimate, never the previous attempt's (already
# escalated) limit, so the ladder is 1.0x / 1.15x / 1.30x instead of
# compounding to 1.0x / 1.3x / 2.08x.
GAS_RETRY_STEP = 0.15

# Defaults for waiting out a full mempool (sdk code 20) before giving up.
# A full mempool is a burst that drains as blocks are committed, so a short
# fixed delay is enough; the waits are capped separately from max_retries.
DEFAULT_MEMPOOL_FULL_RETRY_DELAY = 3.0
DEFAULT_MEMPOOL_FULL_MAX_WAITS = 10


class PendingTx:
    def __init__(
        self,
        manager: "TxManager",
        *,
        parent_tx_id: int,
        type_url: str,
        msgs: Any,
        fee_tier: "FeeTier",
        max_retries: int,
        timeout: Optional[timedelta],
        timeout_height: Optional[int] = None,
    ):
        self.manager = manager
        self.parent_tx_id = parent_tx_id
        self.created_at = datetime.now()
        self.type_url = type_url
        self.msgs = msgs
        self.fee_tier = fee_tier
        self.max_retries = max_retries

        # These get populated during processing
        self.last_tx_hash: Optional[str] = None
        self.last_gas_limit: Optional[int] = None
        self.last_fee: Optional[Coin] = None
        # Sequence used for the last accepted broadcast (for shared-hint updates
        # when inclusion is confirmed via _bail_if_landed rather than wait_for_tx).
        self.last_sequence: Optional[int] = None
        # Classified error of the last confirmed-landed tx, valid only when the
        # most recent _bail_if_landed call returned RETRY_NEW_SEQUENCE — lets the
        # retry handler reuse details (e.g. gas_wanted) without re-querying the
        # hash. Cleared at the start of every _bail_if_landed call and after
        # being consumed, so it can never be mistaken for a fresh result.
        self.last_landed_error: Optional[Exception] = None
        self.start = datetime.now()
        self.timeout = timeout
        # Block height after which the chain rejects the tx (0/None = no expiry);
        # Cosmos' TxTimeoutHeightDecorator drops it at CheckTx once passed.
        self.timeout_height = timeout_height
        self.attempt: int = 0

        # Final outcome future: resolves to TxResponse or raises
        self._final_future: asyncio.Future[TxResponse] = asyncio.get_running_loop().create_future()
        # The detached submission task driving this tx (set by submit_transaction),
        # kept so TxManager.close() can cancel it and resolve the future.
        self._task: Optional["asyncio.Task"] = None
        # Set by the TxTimeoutError handler when it retries WITHOUT resetting the
        # account sequence (a deliberate same-sequence idempotency re-broadcast).
        # An AccountSequenceMismatchError rejection of such a re-broadcast is
        # near-certain proof the original tx landed — see that handler.
        self._same_seq_rebroadcast: bool = False

    async def wait(self) -> TxResponse:
        try:
            return await self._final_future
        except asyncio.CancelledError:
            # Nobody can receive the outcome any more; stop the orphaned submission.
            if self._task is not None:
                self._task.cancel()
            raise

    def _set_result(self, resp: TxResponse) -> None:
        if not self._final_future.done():
            self._final_future.set_result(resp)

    def _set_exception(self, err: BaseException) -> None:
        if not self._final_future.done():
            self._final_future.set_exception(err)

    def __await__(self):
        return self.wait().__await__()

class FeeTier(Enum):
    ECO      = "eco"
    STANDARD = "standard"
    PRIORITY = "priority"

class TxError(Exception):
    """Base exception for transaction errors."""
    def __init__(self, codespace: str, code: int, message: str, tx_hash: Optional[str] = None):
        super().__init__(message)
        self.codespace = codespace
        self.code = code
        self.message = message
        self.tx_hash = tx_hash

    def __str__(self):
        tx_info = f"tx_hash={self.tx_hash}" if self.tx_hash else "simulation"
        return f"TxError: codespace={self.codespace} code={self.code} {tx_info} {self.message}"

class InsufficientBalanceError(Exception):
    """Raised when account doesn't have enough balance for fees."""
    pass

class OutOfGasError(Exception):
    """Raised when transaction runs out of gas."""
    def __init__(self, message: str, gas_wanted: Optional[int] = None, gas_used: Optional[int] = None):
        super().__init__(message)
        self.gas_wanted = gas_wanted
        self.gas_used = gas_used

class InsufficientFeesError(Exception):
    pass

class AccountSequenceMismatchError(Exception):
    """Raised when account sequence is out of sync."""
    pass

class WalletNotConfiguredError(Exception):
    """Raised when a transaction method is called without a configured wallet."""
    pass

class MaxFeesExceededError(Exception):
    """Raised when a computed transaction fee exceeds the configured max_fees cap."""
    pass

class TxNotFoundError(Exception):
    pass

class TxTimeoutError(Exception):
    """Raised when a tx's inclusion was not confirmed.

    ``tx_hash`` is set when a transaction was already broadcast and its
    outcome is still unknown, including when a later attempt finds the
    submission window closed. It is absent when nothing was sent.
    """

    def __init__(self, message: str = "", tx_hash: Optional[str] = None):
        super().__init__(message)
        self.tx_hash = tx_hash


class TxExpiredError(TxError):
    """Raised when a tx's timeout_height has passed (chain codespace ``sdk``, code 30).

    The chain's TxTimeoutHeightDecorator rejects such a tx at CheckTx before
    sequence verification and fee deduction, so it can never land and no retry
    can change that. Subclasses TxError so role-level ``except TxError``
    handling keeps working unchanged.

    An earlier broadcast whose inclusion is still unknown is ``TxTimeoutError``
    and keeps that hash. This error means no such broadcast is outstanding.
    """


class MempoolFullError(TxError):
    """Raised when CheckTx rejects a broadcast because the mempool is full
    (chain codespace ``sdk``, code 20).

    The tx was never admitted, so its account sequence is unspent and the same
    operation can be re-broadcast once the mempool drains. ``TxManager`` waits
    and re-broadcasts on its own; this only surfaces after that budget is spent.
    Subclasses TxError so role-level ``except TxError`` handling keeps working.
    """


class SimulationUnavailableError(Exception):
    """Simulate RPC failed for a transport / deadline reason.

    Not a message-handler rejection. ``submit_transaction`` falls back to the
    static gas table when this is raised, same as out-of-gas simulation.
    """


# Errors the submission loop recovers from by re-attempting (fresh sequence /
# higher gas / refreshed fee). A tx that *landed* with one of these should be
# retried, not finalized — see TxManager._bail_if_landed.
_RETRYABLE_TX_ERRORS = (OutOfGasError, AccountSequenceMismatchError, InsufficientFeesError)

# Simulation outcomes that are not proof the message is invalid: fall back to
# the static gas table instead of refusing to broadcast.
_SIMULATION_FALLBACK_ERRORS = (
    OutOfGasError,
    AccountSequenceMismatchError,
    InsufficientFeesError,
    SimulationUnavailableError,
)


class LandedOutcome(Enum):
    """Result of checking whether the last broadcast already landed."""
    FINALIZED = "finalized"                    # future resolved; caller must return
    RETRY_NEW_SEQUENCE = "retry_new_sequence"  # landed retryably; retry with a fresh sequence
    NOT_LANDED = "not_landed"                  # not landed / unconfirmed; caller's normal path


# Backwards-compatible alias for the previously-private name.
_LandedOutcome = LandedOutcome

def _parse_fee_granter(fee_granter: Optional[str]) -> Optional[Address]:
    """Validate an optional bech32 fee-granter address with the `allo` prefix."""
    if fee_granter is None:
        return None

    if fee_granter != fee_granter.lower():
        raise ValueError(f"fee_granter must be lowercase bech32 (the chain's prefix check is case-sensitive): {fee_granter!r}")

    hrp, data = bech32.bech32_decode(fee_granter)
    if data is None:
        raise ValueError(f"fee_granter is not a valid bech32 address: {fee_granter!r}")
    if hrp != "allo":
        raise ValueError(f"fee_granter must have the 'allo' bech32 prefix, got {hrp!r}: {fee_granter!r}")

    # bech32_decode only verifies the checksum, so a well-formed but
    # wrong-length payload (including an empty one) gets this far. Cosmos
    # addresses are 20 bytes (secp256k1 account) or 32 bytes (module/
    # multisig). Catching it here beats an opaque fee error at broadcast.
    payload = bech32.convertbits(data, 5, 8, False)
    if payload is None or len(payload) not in (20, 32):
        length = "undecodable" if payload is None else f"{len(payload)} bytes"
        raise ValueError(f"fee_granter must decode to 20 or 32 bytes, got {length}: {fee_granter!r}")

    return Address(fee_granter)


class TxManager:
    def __init__(
        self,
        # Abstract cosmpy Wallet, not only LocalWallet, so a custodial/remote
        # signer (e.g. a Privy-backed wallet) can be injected and used here.
        wallet: Wallet,
        tx_client: CosmosTxV1Beta1ServiceLike,
        auth_client: CosmosAuthV1Beta1QueryLike,
        bank_client: CosmosBankV1Beta1QueryLike,
        feemarket_client: Optional[FeemarketFeemarketV1QueryLike],
        config: AlloraNetworkConfig,
        query_interval_secs: int = 2,
        query_timeout_secs: int = 10,
        fee_granter: Optional[str] = None,
        max_fees: Optional[int] = None,
        account_sequence_retry_delay: Optional[float] = None,
        gas_adjustment: Optional[float] = None,
        base_gas: Optional[int] = None,
        simulate_gas_from_start: Optional[bool] = None,
        tendermint_client: Optional[CosmosBaseTendermintV1Beta1ServiceLike] = None,
        max_retries: Optional[int] = None,
        shared_sequence: Optional[SharedAccountSequence] = None,
        mempool_full_retry_delay: Optional[float] = None,
        mempool_full_max_waits: Optional[int] = None,
    ):
        if max_fees is not None and max_fees <= 0:
            raise ValueError(f"max_fees must be a positive integer, got {max_fees}")
        # isfinite before the comparison: NaN fails every ordering test, so a
        # bare `< 0` / `<= 0` waves it through to blow up later inside int()
        # or asyncio.sleep(). inf gets the same treatment.
        if account_sequence_retry_delay is not None and (
            not math.isfinite(account_sequence_retry_delay) or account_sequence_retry_delay < 0
        ):
            raise ValueError(f"account_sequence_retry_delay must be a finite value >= 0, got {account_sequence_retry_delay}")
        if max_retries is not None and (not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0):
            raise ValueError(f"max_retries must be an int >= 0, got {max_retries!r}")
        if mempool_full_retry_delay is not None and (
            not math.isfinite(mempool_full_retry_delay) or mempool_full_retry_delay < 0
        ):
            raise ValueError(f"mempool_full_retry_delay must be a finite value >= 0, got {mempool_full_retry_delay}")
        if mempool_full_max_waits is not None and (
            not isinstance(mempool_full_max_waits, int)
            or isinstance(mempool_full_max_waits, bool)
            or mempool_full_max_waits < 0
        ):
            raise ValueError(f"mempool_full_max_waits must be an int >= 0, got {mempool_full_max_waits!r}")
        if gas_adjustment is not None and (not math.isfinite(gas_adjustment) or gas_adjustment <= 0):
            raise ValueError(f"gas_adjustment must be a finite value > 0, got {gas_adjustment}")
        if gas_adjustment is not None and gas_adjustment < 1.0:
            # Allowed, but it sizes the broadcast below the simulated estimate,
            # which is a reliable way to run out of gas.
            logger.warning(
                "gas_adjustment=%s is below 1.0; transactions will be sized below "
                "the simulated estimate and may run out of gas.",
                gas_adjustment,
            )
        if base_gas is not None and base_gas <= 0:
            raise ValueError(f"base_gas must be a positive integer, got {base_gas}")

        self.wallet = wallet
        self.fee_granter: Optional[Address] = _parse_fee_granter(fee_granter)
        self.max_fees = max_fees
        self.account_sequence_retry_delay = account_sequence_retry_delay
        # Waiting out a full mempool (sdk code 20). These waits re-broadcast the
        # same attempt, so they neither consume max_retries nor climb the gas
        # ladder: raising gas_wanted under block-gas congestion only adds to it.
        self.mempool_full_retry_delay: float = (
            DEFAULT_MEMPOOL_FULL_RETRY_DELAY if mempool_full_retry_delay is None else mempool_full_retry_delay
        )
        self.mempool_full_max_waits: int = (
            DEFAULT_MEMPOOL_FULL_MAX_WAITS if mempool_full_max_waits is None else mempool_full_max_waits
        )
        # The single gas multiplier in the SDK. It sizes the gas estimate, and
        # nothing else multiplies on top of it: the retry ladder in
        # _attempt_submissions is 1.0 + attempt*GAS_RETRY_STEP (non-compounding),
        # so attempt 0 broadcasts exactly this estimate and later attempts only
        # add the modest per-attempt escalation.
        self.gas_adjustment: float = gas_adjustment if gas_adjustment is not None else 1.2
        # gas_adjustment is applied on top of this too, so BASE_GAS=500000
        # with the default 1.2 adjustment yields gasWanted 600000.
        self.base_gas = base_gas
        self.simulate_gas_from_start: bool = simulate_gas_from_start if simulate_gas_from_start is not None else True
        self.tx_client = tx_client
        self.auth_client = auth_client
        self.bank_client = bank_client
        self.feemarket_client = feemarket_client
        # Used to read the chain tip for the pre-broadcast expiry check; when
        # absent, expiry is left to the chain's own CheckTx rejection.
        self.tendermint_client = tendermint_client
        # Default retry budget for submit_transaction when the caller omits
        # max_retries. 2 preserves historical behaviour; deployments can raise
        # it (e.g. ALLORA_MAX_RETRIES=8) for multi-topic same-wallet ASM noise.
        self.default_max_retries = 2 if max_retries is None else max_retries
        # Optional in-process next-seq hint shared across TxManagers on one wallet.
        # Advance when the sequence was consumed (code 0 or post-ante failure).
        self.shared_sequence = shared_sequence
        if shared_sequence is not None:
            shared_sequence.bind(str(wallet.address()))
        self.config = config
        self.query_interval_secs = query_interval_secs
        self.query_timeout_secs = query_timeout_secs
        self.parent_tx_id = 0
        self._parent_tx_id_lock = asyncio.Lock()

        self._default_gas_limits = {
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

        self._fee_multipliers = {
            FeeTier.ECO: 1.0,        # Minimum fees
            FeeTier.STANDARD: 1.5,   # 50% higher than minimum
            FeeTier.PRIORITY: 2.5,   # 150% higher than minimum
        }

        # Strong references to in-flight submission tasks (see submit()) so the
        # event loop can't garbage-collect them mid-flight.
        self._inflight: set[PendingTx] = set()

        # Pending tx hash watchers monitored by a background task
        self._pending_attempts: Dict[str, Dict[str, Any]] = {}
        self._monitor_task: Optional[asyncio.Task] = None
        self._monitor_cond = asyncio.Condition()

        # Gas price caching
        self._cached_gas_price: Optional[Decimal] = None
        self._gas_price_cache_time: Optional[datetime] = None
        self._gas_price_cache_ttl_secs: int = config.gas_price_cache_ttl_secs

    async def submit_transaction(
        self,
        type_url: str,
        msgs: list[Any],
        fee_tier: FeeTier = FeeTier.STANDARD,
        max_retries: Optional[int] = None,
        timeout: Optional[timedelta] = None,
        account_seq: Optional[int] = None,
        timeout_height: Optional[int] = None,
    ) -> "PendingTx":
        if self.wallet is None:
            raise Exception('No wallet configured. Initialize client with private key or mnemonic.')

        retries = self.default_max_retries if max_retries is None else max_retries
        if not isinstance(retries, int) or isinstance(retries, bool) or retries < 0:
            raise ValueError(f"max_retries must be an int >= 0, got {retries!r}")

        estimated_gas_limit: Optional[int] = None
        if self.simulate_gas_from_start:
            try:
                estimated_gas_limit = await self.simulate_transaction(type_url, msgs)
                logger.debug(f"Simulated gas requirement for {type_url}: {estimated_gas_limit}")
                fee_preview = await self._calculate_optimal_fee(
                    estimated_gas_limit,
                    self._fee_multipliers[fee_tier],
                )
                logger.debug(f"Estimated fee for {type_url}: {fee_preview.amount} {fee_preview.denom}")
            except MaxFeesExceededError:
                raise
            except TxError:
                # The message handler rejected the tx in simulation. Broadcasting
                # would only spend fees on the same rejection; surface it instead.
                raise
            except _SIMULATION_FALLBACK_ERRORS as e:
                # OOG / sequence / fee / transport: not proof the message is
                # invalid. Fall back to the static gas table.
                logger.debug(
                    f"Unable to simulate transaction for gas estimate, falling back to defaults: {e}"
                )
                estimated_gas_limit = None
            except Exception as e:
                # Unexpected errors: keep the previous fallback so a flaky
                # simulate path does not block submission.
                logger.debug(
                    f"Unable to simulate transaction for gas estimate, falling back to defaults: {e}"
                )
                estimated_gas_limit = None

        async with self._parent_tx_id_lock:
            next_parent_tx_id = self.parent_tx_id
            self.parent_tx_id += 1

        pending = PendingTx(
            manager=self,
            parent_tx_id=next_parent_tx_id,
            type_url=type_url,
            msgs=msgs,
            fee_tier=fee_tier,
            max_retries=retries,
            timeout=timeout,
            timeout_height=timeout_height,
        )

        # Kick off processing as a background task; caller can await the PendingTx.
        # Keep a strong reference until it finishes — asyncio holds only a weak
        # reference to bare tasks, so an unreferenced one can be garbage-collected
        # mid-flight, leaving pending._final_future unresolved forever.
        task = asyncio.create_task(
            self._attempt_submissions(pending, estimated_gas_limit, account_seq=account_seq)
        )
        pending._task = task
        self._inflight.add(pending)
        task.add_done_callback(lambda _: self._inflight.discard(pending))

        return pending

    async def close(self) -> None:
        """Cancel any in-flight submission tasks and wait for them to unwind.

        Gives the manager the same shutdown discipline the websocket subscriber
        has: if the client is dropped without awaiting pending transactions, the
        detached submission tasks would otherwise keep running. Idempotent.
        """
        pendings = list(self._inflight)
        tasks = [ p._task for p in pendings if p._task is not None ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        # Cancelling a submission task raises CancelledError inside
        # _attempt_submissions; being BaseException it bypasses the result-setting
        # handlers, so _final_future would be left unresolved and any caller
        # awaiting the PendingTx would hang forever. Resolve them explicitly so
        # awaiters get a CancelledError instead.
        for pending in pendings:
            if not pending._final_future.done():
                pending._final_future.cancel()
        self._inflight.clear()

    async def stop(self) -> None:
        """Alias for close() — matches the websocket subscriber's lifecycle name."""
        await self.close()

    async def simulate_transaction(
        self,
        type_url: str,
        msgs: list[Any],
    ) -> int:
        """
        Simulate a transaction to estimate gas usage.
        
        This creates a transaction with the user's actual wallet but doesn't sign or broadcast it.
        The simulation happens server-side with empty signatures.
        
        Args:
            type_url: The message type URL (e.g., "/cosmos.bank.v1beta1.MsgSend")
            msgs: List of protobuf messages to include in the transaction
            memo: Optional transaction memo
            
        Returns:
            Estimated gas units required for the transaction (with 20% safety margin)
            
        Raises:
            Exception: If simulation fails or account info cannot be retrieved
        """
        if self.wallet is None:
            raise Exception('No wallet configured. Initialize client with private key or mnemonic.')
        
        logger.debug(f"Simulating transaction for {type_url}")
        
        resp = await self.auth_client.account_info(QueryAccountInfoRequest(address=str(self.wallet.address())))
        if resp.info is None:
            raise Exception('account_info query response is none')
        info = resp.info

        any_messages = [self._create_any_message(msg, type_url) for msg in msgs]

        # Start with the configured default as the lower bound
        base_gas_limit = await self._estimate_gas(type_url)
        current_gas_limit = max(base_gas_limit, 200000)
        # Don't allow runaway retry loops during simulation
        max_simulation_gas = max(int(current_gas_limit * 5), 2_000_000)

        attempt = 0
        while True:
            attempt += 1
            tx = Transaction()
            for msg in any_messages:
                tx.add_message(msg)

            dummy_fee = Coin(amount=1, denom=self.config.fee_denom)

            tx.seal(
                signing_cfgs=[SigningCfg.direct(self.wallet.public_key(), sequence_num=info.sequence)],
                fee=TxFee(amount=[dummy_fee], gas_limit=current_gas_limit, granter=self.fee_granter),
            )

            tx.complete()

            assert tx.tx is not None

            tx_raw = CosmpyTxRaw(
                body_bytes=cast(Message, tx.tx.body).SerializeToString(),
                auth_info_bytes=cast(Message, tx.tx.auth_info).SerializeToString(),
                signatures=[b''],
            )

            tx_bytes = tx_raw.SerializeToString()

            sim_request = SimulateRequest(tx_bytes=tx_bytes)

            try:
                sim_response = await self.tx_client.simulate(sim_request)

                if sim_response is None or sim_response.gas_info is None:
                    raise Exception('Simulation response is None or missing gas_info')

                gas_used = int(sim_response.gas_info.gas_used)
                logger.debug(f"Simulation successful after {attempt} attempt(s): estimated gas = {gas_used}")

                # Add a safety margin to the estimate
                return int(gas_used * self.gas_adjustment)

            except GRPCError as e:
                err = self._exception_from_simulation_error(e)
                if isinstance(err, OutOfGasError) and current_gas_limit < max_simulation_gas:
                    next_limit = min(max_simulation_gas, int(current_gas_limit * 1.5))
                    logger.debug(
                        f"Simulation ran out of gas at {current_gas_limit}, "
                        f"retrying with {next_limit}"
                    )
                    current_gas_limit = next_limit
                    continue

                logger.error(f"Simulation failed: {e.message or str(e)}")
                raise err from e

    async def _await_sequence_retry_delay(self, pending, start) -> bool:
        """Honour account_sequence_retry_delay before an ASM retry.

        Returns True if the caller should stop: the deadline was reached during
        (or by) the wait, in which case the pending future is already failed.
        """
        if self.account_sequence_retry_delay is None:
            return False
        delay = self.account_sequence_retry_delay
        expired = False
        if pending.timeout:
            # Never sleep past the deadline — the extra wait would buy nothing
            # but a failed recheck. Clamping makes the post-sleep comparison
            # land exactly on the deadline, so record the overrun here rather
            # than re-deriving it from a timestamp that may or may not have
            # tipped over.
            remaining = (start + pending.timeout - datetime.now()).total_seconds()
            if delay >= remaining:
                delay, expired = max(0.0, remaining), True
        await asyncio.sleep(delay)
        if expired or (pending.timeout and start + pending.timeout < datetime.now()):
            err = AccountSequenceMismatchError("Transaction deadline exceeded after account sequence retry delay")
            pending._set_exception(err)
            return True
        return False

    async def _broadcast_through_full_mempool(
        self,
        pending: "PendingTx",
        start: datetime,
        *args: Any,
        **kwargs: Any,
    ) -> tuple[str, int, Coin, int]:
        """``_build_and_broadcast``, waiting out CheckTx "mempool is full" rejections.

        A full mempool rejects the tx before admission, so the sequence is
        unspent and rebuilding at the same sequence is safe (the rebuild also
        refreshes sequence and fee). The submission window is usually much
        longer than a mempool burst takes to drain, so failing the operation on
        the first rejection gives up a submission that would have landed.

        Bounded by ``mempool_full_max_waits``, the caller's timeout and the
        tx's ``timeout_height``; once spent, ``MempoolFullError`` propagates.
        """
        waits = 0
        while True:
            try:
                return await self._build_and_broadcast(*args, **kwargs)
            except MempoolFullError as err:
                if waits >= self.mempool_full_max_waits:
                    raise
                delay = self.mempool_full_retry_delay
                if pending.timeout:
                    remaining = (start + pending.timeout - datetime.now()).total_seconds()
                    if remaining <= delay:
                        raise
                waits += 1
                logger.warning(
                    "Mempool is full, re-broadcasting in %.1fs (wait %d/%d): %s",
                    delay,
                    waits,
                    self.mempool_full_max_waits,
                    err.message,
                )
                await asyncio.sleep(delay)
                # The window may have closed while waiting; a doomed tx is
                # TxExpiredError, handled by the caller like any other attempt.
                await self._raise_if_expired(pending)

    async def _raise_if_expired(self, pending: "PendingTx") -> None:
        """Raise TxExpiredError when the tx can no longer land within its timeout_height.

        The chain accepts blocks up to and including timeout_height; the latest
        height is the last committed block, so a tx broadcast now lands at
        latest + 1 at the earliest. Hence latest >= timeout_height means it can
        never land. (At equality, CheckTx still admits it -- it checks the
        committed height -- and the tx dies in the next block's ante.) Refusing
        here avoids signing and broadcasting a doomed tx.

        Only checked when the tx carries an expiry; a failed height query
        degrades to the chain's own CheckTx rejection.
        """
        if not pending.timeout_height or self.tendermint_client is None:
            return

        try:
            resp = await self.tendermint_client.get_latest_block(GetLatestBlockRequest())
            block = resp.sdk_block or resp.block
            height = int(block.header.height) if block is not None and block.header is not None else None
        except Exception as exc:
            logger.debug("Could not read the latest height before broadcast; relying on CheckTx: %r", exc)
            return

        if height is not None and height >= pending.timeout_height:
            raise TxExpiredError(
                codespace=SDK_CODESPACE,
                code=SDK_ERR_TX_TIMEOUT_HEIGHT,
                message=(
                    f"timeout height {pending.timeout_height} unreachable: "
                    f"latest committed height is {height}"
                ),
            )

    async def _attempt_submissions(self, pending: PendingTx, gas_limit: Optional[int], account_seq: Optional[int] = None):
        start = datetime.now()

        fee_multiplier = self._fee_multipliers[pending.fee_tier]
        # Fixed base for the retry ladder. Chain-derived OOG / landed-seed
        # limits are kept as a floor, never fed back into the ladder itself.
        base_gas_limit = gas_limit
        if base_gas_limit is None:
            try:
                base_gas_limit = await self._estimate_gas(pending.type_url)
            except Exception as err:
                pending._set_exception(err)
                return
        # Exact limit for the next attempt, set by the OOG / landed-seed paths.
        # The separate floor survives later non-OOG failures so those retries
        # cannot fall back to a limit already rejected for insufficient gas.
        override_gas_limit: Optional[int] = None
        retry_gas_floor = 0
        next_account_seq = account_seq

        for attempt in range(pending.max_retries + 1):
            # Bind the attempt's limit before the guarded region so the
            # out-of-gas handler can anchor its fallback to the limit that was
            # actually sent (see below).
            if override_gas_limit is not None:
                attempt_gas_limit = override_gas_limit
                override_gas_limit = None
            else:
                ladder_limit = int(round(base_gas_limit * (1.0 + attempt * GAS_RETRY_STEP)))
                attempt_gas_limit = max(ladder_limit, retry_gas_floor)
            try:
                pending.attempt = attempt

                # A tx that can no longer land is doomed: fail fast instead of
                # spending a build/sign/broadcast on the remaining attempts.
                await self._raise_if_expired(pending)

                await self._pre_flight_checks()

                tx_hash, used_gas_limit, used_fee, used_sequence = await self._broadcast_through_full_mempool(
                    pending,
                    start,
                    pending.type_url,
                    pending.msgs,
                    attempt_gas_limit,
                    fee_multiplier,
                    1.0,
                    next_account_seq,
                    timeout_height=pending.timeout_height,
                )

                # Update known properties
                pending.last_tx_hash = tx_hash
                pending.last_gas_limit = used_gas_limit
                pending.last_fee = used_fee
                pending.last_sequence = used_sequence
                next_account_seq = used_sequence

                # Await current attempt
                resp = await self.wait_for_tx(tx_hash, timeout=timedelta(seconds=30), poll_period=timedelta(seconds=2))
                assert resp.tx_response is not None
                self._log_tx_response(resp.tx_response)
                next_account_seq = used_sequence + 1
                # Shared hint advances when the sequence was consumed. Ante
                # failures (ASM, fees, timeout height) discard those writes.
                self._note_sequence_if_consumed(resp.tx_response, used_sequence)
                self._raise_for_status(resp.tx_response)

                logger.debug(f"✅ Transaction included in block!")
                # Success
                pending._set_result(resp.tx_response)
                return

            except OutOfGasError as oog_err:
                if attempt == pending.max_retries or (pending.timeout and start + pending.timeout < datetime.now()):
                    pending._set_exception(oog_err)
                    return

                suggested_limit = (
                    int(oog_err.gas_wanted * 1.2) if getattr(oog_err, "gas_wanted", None) else None
                )

                if suggested_limit is None:
                    # No gas figures on the error: escalate from the limit this
                    # attempt actually sent. Anchoring this to base_gas_limit
                    # would resend the same limit on every retry, because a
                    # broadcast that raised before returning never sets
                    # pending.last_gas_limit.
                    suggested_limit = int(attempt_gas_limit * 1.3)

                # Use the chain's suggestion verbatim on the next attempt rather
                # than compounding the ladder on top of it. Retain it as a floor
                # for subsequent retries even if this override is consumed.
                retry_gas_floor = max(retry_gas_floor, suggested_limit)
                override_gas_limit = retry_gas_floor
                logger.debug(
                    f"Gas estimation too low, retrying with higher gas limit {suggested_limit} "
                    f"(attempt {attempt + 2})"
                )
                continue

            except InsufficientFeesError:
                # Invalidate gas price cache - network conditions may have changed
                self._cached_gas_price = None
                self._gas_price_cache_time = None

                fee_multiplier = 1.0 + attempt * 0.5
                if attempt == pending.max_retries or (pending.timeout and start + pending.timeout < datetime.now()):
                    err = InsufficientFeesError("Transaction failed after multiple attempts due to insufficient fees")
                    pending._set_exception(err)
                    return
                logger.debug("Insufficient fees, retrying with refreshed gas price...")
                continue

            except AccountSequenceMismatchError:
                # Before treating this as a genuine sequence conflict, check
                # whether our own last broadcast actually landed (e.g. a prior
                # timeout-path retry re-broadcast at the same sequence and the
                # original silently landed in between). If it did, resolve via
                # the future instead of resetting the sequence and re-landing.
                if await self._bail_if_landed(pending) is _LandedOutcome.FINALIZED:
                    return

                # Do not clear the shared hint here. Consumption-gated advances
                # keep it a correct lower bound; resetting would throw away the
                # lagging-indexer benefit this PR exists for.

                if pending._same_seq_rebroadcast:
                    # This attempt was a deliberate same-sequence idempotency
                    # re-broadcast (set by the timeout handler), so an ASM
                    # rejection of it is near-certain proof the ORIGINAL tx
                    # landed and consumed the sequence — not a genuine conflict.
                    # Resetting to a fresh sequence here would land the same
                    # operation twice, so first give the indexer a bounded grace
                    # window to catch up and confirm the original hash.
                    pending._same_seq_rebroadcast = False
                    outcome = await self._confirm_landed_with_grace(pending)
                    if outcome is _LandedOutcome.FINALIZED:
                        return
                    if outcome is _LandedOutcome.RETRY_NEW_SEQUENCE:
                        # Landed retryably — its sequence is consumed, so retry
                        # with a fresh one (and better gas if it ran out).
                        next_account_seq = None
                        seeded = self._consume_landed_gas_seed(pending)
                        if seeded is not None:
                            retry_gas_floor = max(retry_gas_floor, seeded)
                            override_gas_limit = retry_gas_floor
                        # Same retry-or-stop policy as the sibling paths —
                        # _bail_if_landed only returns RETRY_NEW_SEQUENCE with
                        # attempts remaining, but the caller's timeout may have
                        # expired during the grace window.
                        if attempt == pending.max_retries or (pending.timeout and start + pending.timeout < datetime.now()):
                            err = AccountSequenceMismatchError("Transaction failed after multiple attempts due to repeated account sequence mismatches")
                            pending._set_exception(err)
                            return
                        logger.debug("Account sequence mismatch, retrying...")
                        if await self._await_sequence_retry_delay(pending, start):
                            return
                        continue
                    # Still unconfirmed after the grace window — indexer lag
                    # exceeded timeout + grace. Fall through to the
                    # fresh-sequence retry as a last resort; the residual
                    # double-execution risk is pinned by
                    # test_unqueryable_landed_tx_resets_to_fresh_sequence_after_same_seq_rejection.

                # Genuine mismatch (or a landed-retryable tx whose sequence is
                # now consumed): fetch a fresh sequence for the retry.
                next_account_seq = None
                if attempt == pending.max_retries or (pending.timeout and start + pending.timeout < datetime.now()):
                    err = AccountSequenceMismatchError("Transaction failed after multiple attempts due to repeated account sequence mismatches")
                    pending._set_exception(err)
                    return
                logger.debug("Account sequence mismatch, retrying...")
                if await self._await_sequence_retry_delay(pending, start):
                    return
                continue

            except TxTimeoutError:
                # wait_for_tx timed out — but the tx may still have landed
                # (slow to index on a load-balanced endpoint). Re-broadcasting a
                # tx that actually landed wastes a fee and is rejected as a
                # duplicate. Guard against that in two ways:
                #   1. Re-query the hash; if it landed, resolve success (or the
                #      landed tx's own failure) via the future — never raise
                #      out of this handler, since _attempt_submissions runs as
                #      a detached task and an escaping exception would leave
                #      pending._final_future unresolved forever.
                outcome = await self._bail_if_landed(pending)
                if outcome is _LandedOutcome.FINALIZED:
                    return
                if outcome is _LandedOutcome.RETRY_NEW_SEQUENCE:
                    # It landed but failed retryably — its sequence is consumed,
                    # so retry with a fresh one instead of the stale sequence
                    # below (which would only seq-mismatch and burn a cycle).
                    next_account_seq = None
                    seeded = self._consume_landed_gas_seed(pending)
                    if seeded is not None:
                        retry_gas_floor = max(retry_gas_floor, seeded)
                        override_gas_limit = retry_gas_floor
                else:
                    # NOT_LANDED — the retry below keeps the same sequence (a
                    # deliberate same-sequence idempotency re-broadcast). Flag
                    # it so the AccountSequenceMismatchError handler treats a
                    # rejection of this attempt as near-certain proof the
                    # original landed, not a genuine sequence conflict.
                    pending._same_seq_rebroadcast = True
                #   2. Otherwise (not confirmed landed) retry WITHOUT resetting
                #      the account sequence. If the original silently landed
                #      after all, re-broadcasting at the same sequence is
                #      rejected at CheckTx (sequence mismatch, no fee) rather
                #      than acquiring a fresh sequence and landing a second time.
                #      A genuinely-lost tx still re-lands (its sequence was
                #      never consumed).
                #
                #      There is an inherent TOCTOU window: the original tx could
                #      land between the _bail_if_landed check above and this
                #      re-broadcast. That is fine — the same-sequence CheckTx
                #      rejection is the backstop, so this check is a fast-path
                #      optimization, not the correctness guarantee.
                if attempt == pending.max_retries or (pending.timeout and start + pending.timeout < datetime.now()):
                    logger.error("Transaction timed out after multiple attempts")
                    pending._set_exception(
                        TxTimeoutError(
                            "Transaction timed out after multiple attempts",
                            tx_hash=pending.last_tx_hash,
                        )
                    )
                    return
                logger.debug(f"Transaction timed out, retrying (attempt {attempt + 2})...")
                continue

            except TxExpiredError as err:
                # The submission window closed: no rebuild can land, so this is
                # terminal — never retry and never renew the height. The
                # previous broadcast may still have landed just before the
                # boundary while the indexer lagged (TxTimeoutHeightDecorator
                # runs before the sequence check, so a same-sequence rebroadcast
                # surfaces as expiry instead of a sequence mismatch). Confirm
                # the original, and give the indexer the same grace the
                # sequence-mismatch path uses.
                if not pending.last_tx_hash:
                    pending._set_exception(err)
                    return
                outcome = await self._bail_if_landed(pending)
                if outcome is _LandedOutcome.NOT_LANDED:
                    outcome = await self._confirm_landed_with_grace(pending)
                if outcome is _LandedOutcome.FINALIZED:
                    return
                if outcome is _LandedOutcome.RETRY_NEW_SEQUENCE:
                    # The window is closed. Surface the landed error and stop.
                    pending._set_exception(pending.last_landed_error or err)
                    return
                # The index still has no verdict. Expiry would drop the hash
                # and claim nothing was broadcast. Keep the hash and leave the
                # nonce open: inclusion is unknown, not refused.
                pending._set_exception(
                    TxTimeoutError(
                        (
                            f"broadcast {pending.last_tx_hash} unconfirmed; "
                            f"timeout height {pending.timeout_height} closed "
                            "before inclusion could be resolved"
                        ),
                        tx_hash=pending.last_tx_hash,
                    )
                )
                return

            except MaxFeesExceededError as err:
                # A hard cap, so retrying is pointless: the ladder only raises
                # the gas limit, and therefore the fee, from here. Fail fast,
                # but say that the escalation is what crossed the cap so the
                # operator does not go looking at the first attempt's fee.
                logger.error(
                    "Transaction fee exceeded max_fees on retry attempt %d (gas escalation "
                    "raises the fee each attempt); giving up: %s",
                    attempt,
                    err,
                )
                pending._set_exception(err)
                return

            except asyncio.TimeoutError as err:
                # A broadcast deadline returns a hash to confirm and wait_for_tx
                # maps its own, so only pre-broadcast queries reach here: nothing
                # was sent and a retry is safe. The terminal case is a
                # TxTimeoutError so the worker does not mark the nonce done.
                if attempt == pending.max_retries or (pending.timeout and start + pending.timeout < datetime.now()):
                    pending._set_exception(TxTimeoutError(f"query deadline exceeded before broadcast: {err}"))
                    return
                logger.debug(f"Query deadline exceeded before broadcast, retrying (attempt {attempt + 2})...")
                continue

            except Exception as err:
                pending._set_exception(err)
                return

        # Exhausted attempts without setting result
        pending._set_exception(TxTimeoutError("Transaction failed after maximum retries"))


    def _events_confirm_acc_seq(self, tx_response, sequence: int) -> bool:
        """True when deliverTx events prove ante signed this address/sequence.

        ``SigVerificationDecorator`` emits ``tx.acc_seq=<addr>/<seq>`` only after
        ante auth succeeds. When ante fails, BaseApp discards those writes and
        that event is absent — so a failed response *with* this event is positive
        evidence the sequence was consumed (msg/execution failure after ante).
        """
        address = str(self.wallet.address())
        expected = f"{address}/{sequence}"
        events = list(getattr(tx_response, "events", None) or [])
        for log in getattr(tx_response, "logs", None) or []:
            events.extend(getattr(log, "events", None) or [])
        for ev in events:
            for attr in getattr(ev, "attributes", None) or []:
                key = getattr(attr, "key", None)
                val = getattr(attr, "value", None)
                if isinstance(key, (bytes, bytearray)):
                    key = key.decode()
                if isinstance(val, (bytes, bytearray)):
                    val = val.decode()
                if key in ("acc_seq", "tx.acc_seq") and val == expected:
                    return True
        return False

    def _sequence_was_consumed(self, tx_response, sequence: Optional[int]) -> bool:
        """True when a landed tx's sequence was committed on chain.

        Positive evidence only: code 0, or a non-zero response that still carries
        this signer's ``acc_seq`` ante event. A blocklist of ante codes is not
        enough — fee escrow / feegrant / block-gas failures can land without
        consuming the sequence and are indistinguishable by code alone.
        """
        code = getattr(tx_response, "code", None)
        if code == 0:
            return True
        if sequence is None:
            return False
        return self._events_confirm_acc_seq(tx_response, sequence)

    def _note_sequence_if_consumed(self, tx_response, sequence: Optional[int]) -> None:
        """Advance the shared hint when inclusion consumed the sequence."""
        if sequence is None or self.shared_sequence is None:
            return
        self.shared_sequence.bind(str(self.wallet.address()))
        if self._sequence_was_consumed(tx_response, sequence):
            self.shared_sequence.observe_consumed(sequence)

    async def _build_and_broadcast(
        self,
        type_url: str,
        msgs: list[Any],
        gas_limit: Optional[int],
        fee_multiplier: float,
        gas_multiplier: float,
        account_seq: Optional[int] = None,
        timeout_height: Optional[int] = None,
    ) -> tuple[str, int, Coin, int]:
        """Build, sign, and SYNC-broadcast the tx; return (hash, gas, fee, seq).

        This is the *broadcast* half only. A non-zero CheckTx code raises the
        classified error here (the tx never entered the mempool), so callers get
        an exception instead of a hash that will never index. Confirmation
        (waiting for the tx to land) is a separate step the caller performs via
        wait_for_tx — broadcast and confirm are already distinct phases.
        """
        any_messages = [ self._create_any_message(msg, type_url) for msg in msgs ]

        tx = Transaction()
        for msg in any_messages:
            tx.add_message(msg)

        if gas_limit is None:
            # Simulation failed upstream — fall back to the static default.
            # _estimate_gas applies gas_adjustment itself, so the headroom
            # holds on this path too, without a simulated estimate.
            gas_limit = await self._estimate_gas(type_url)

        gas_limit = int(gas_limit * gas_multiplier)
        fee = await self._calculate_optimal_fee(gas_limit, fee_multiplier)

        resp = await self.auth_client.account_info(QueryAccountInfoRequest(address=str(self.wallet.address())))
        if resp.info is None:
            raise Exception('account_info query response is none')
        info = resp.info
        chain_seq = info.sequence
        # Explicit account_seq bypasses the shared hint (caller owns sequencing).
        if account_seq is not None:
            resolved_seq = account_seq
        elif self.shared_sequence is not None:
            resolved_seq = self.shared_sequence.next_base(chain_seq)
            if resolved_seq != chain_seq:
                logger.debug(
                    "Using shared sequence hint %s (chain reported %s)",
                    resolved_seq,
                    chain_seq,
                )
        else:
            resolved_seq = chain_seq
        logger.debug(f"Account info: seq={resolved_seq}, num={info.account_number}")

        tx.seal(
            signing_cfgs=[ SigningCfg.direct(self.wallet.public_key(), sequence_num=resolved_seq) ],
            fee=TxFee(amount=[ fee ], gas_limit=gas_limit, granter=self.fee_granter),
            timeout_height=timeout_height,
        )

        tx.sign(
            signer=self.wallet.signer(),
            chain_id=self.config.chain_id,
            account_number=info.account_number,
        )

        tx.complete()
        assert tx.tx is not None

        logger.debug("Broadcasting transaction...")

        # Cast to protobuf Message to satisfy the linter about SerializeToString
        pb_tx = tx.tx  # underlying protobuf message
        from typing import cast
        tx_bytes = cast(Message, pb_tx).SerializeToString()

        req = BroadcastTxRequest(
            tx_bytes=tx_bytes,
            mode=BroadcastMode.SYNC,
        )

        try:
            broadcast_result = await self.tx_client.broadcast_tx(req)
        except asyncio.TimeoutError:
            # Outcome unknown: CheckTx may already have admitted the tx to the
            # mempool. Hand back the hash of the exact bytes sent so the caller
            # confirms inclusion before deciding to re-broadcast.
            logger.warning("broadcast_tx hit its deadline; confirming by hash instead of re-broadcasting")
            return hashlib.sha256(tx_bytes).hexdigest().upper(), gas_limit, fee, resolved_seq

        if broadcast_result is None or broadcast_result.tx_response is None:
            raise Exception('broadcast_tx returned None - check network connectivity')

        tx_hash = broadcast_result.tx_response.txhash

        # SYNC broadcast: a non-zero code here is a CheckTx rejection (bad
        # sequence, insufficient fees, ...). The tx was NOT accepted into the
        # mempool and will never be indexed, so raise the classified error now
        # instead of returning a hash that wait_for_tx would only time out on.
        # This is also what makes the idempotency path work: a same-sequence
        # re-broadcast of an already-landed tx is rejected here (sequence
        # mismatch), and because we raise before setting pending.last_tx_hash,
        # the caller's already-landed check still points at the original hash.
        err = self._exception_from_tx_response(broadcast_result.tx_response)
        if err is not None:
            raise err

        logger.debug("⏳ Waiting for transaction to be included in block...")

        return tx_hash, gas_limit, fee, resolved_seq

    async def wait_for_tx(
        self,
        hash: str,
        timeout: Optional[Union[int, float, timedelta]] = None,
        poll_period: Optional[Union[int, float, timedelta]] = None,
    ):
        timeout     = ensure_timedelta(timeout)     if timeout     else timedelta(seconds=self.query_timeout_secs)
        poll_period = ensure_timedelta(poll_period) if poll_period else timedelta(seconds=self.query_interval_secs)

        start = datetime.now()
        while True:
            # Each poll gets only the remaining budget, so a slow node cannot
            # stretch the wait by a whole gRPC deadline.
            remaining = (timeout - (datetime.now() - start)).total_seconds()
            try:
                return await asyncio.wait_for(self._get_tx(hash), timeout=remaining)
            except TxNotFoundError:
                pass
            except asyncio.TimeoutError:
                raise TxTimeoutError()

            delta = datetime.now() - start
            if delta >= timeout:
                raise TxTimeoutError()

            await asyncio.sleep(poll_period.total_seconds())

    async def _get_tx(self, hash: str):
        try:
            resp = await self.tx_client.get_tx(GetTxRequest(hash=hash))
            if resp is None or resp.tx_response is None:
                raise TxNotFoundError()
            return resp
        except GRPCError as e:
            details = e.message or ""
            if e.status == Status.NOT_FOUND or ("tx" in details and "not found" in details):
                raise TxNotFoundError() from e
            raise
        except asyncio.TimeoutError as e:
            # A slow poll is not a verdict; wait_for_tx owns the overall timeout.
            raise TxNotFoundError() from e
        except RuntimeError as e:
            details = str(e)
            if "tx" in details and "not found" in details:
                raise TxNotFoundError() from e
            raise
        except Exception as e:
            details = str(e)
            if "tx" in details and "not found" in details:
                raise TxNotFoundError() from e
            raise


    def _log_tx_response(self, resp: TxResponse):
        logger.debug(f"📋 Transaction Response Details:")
        logger.debug(f"   - Code: {resp.code}")
        logger.debug(f"   - Raw Log: {resp.raw_log}")
        logger.debug(f"   - Tx Hash: {resp.txhash}")
        if hasattr(resp, 'gas_used'):
            logger.debug(f"   - Gas Used: {resp.gas_used}")
        if hasattr(resp, 'gas_wanted'):
            logger.debug(f"   - Gas Wanted: {resp.gas_wanted}")


    def _raise_for_status(self, resp: TxResponse):
        err = self._exception_from_tx_response(resp)
        if err is not None:
            raise err

    async def _try_confirm_landed(self, tx_hash: str) -> Optional[TxResponse]:
        """Re-query a tx by hash. Returns the tx_response if found, None if not
        found or if the query itself failed transiently (e.g. a flaky endpoint
        during a failover). Never raises — callers rely on this to safely
        fall through to normal retry logic instead of hanging or crashing the
        detached submission task.
        """
        try:
            resp = await self._get_tx(tx_hash)
        except Exception as exc:
            # A "not found" here is expected (the tx genuinely didn't land), but
            # a transient RPC error or a real bug looks identical to the caller
            # — log at debug so it's diagnosable without spamming the normal
            # not-yet-indexed case.
            logger.debug("confirm-landed re-query for %s failed: %r", tx_hash, exc)
            return None
        if resp is None or resp.tx_response is None:
            return None
        return resp.tx_response

    async def _bail_if_landed(self, pending: "PendingTx") -> "_LandedOutcome":
        """Check whether pending's last broadcast already landed and decide what
        the retry handler should do:

        - FINALIZED: it landed with a success, or a non-retryable failure, or a
          retryable failure with no retries left — the future is resolved here
          and the caller must return.
        - RETRY_NEW_SEQUENCE: it landed with a *retryable* failure (out-of-gas /
          sequence mismatch / insufficient fees) and retries remain. The caller
          retries with a FRESH sequence. Shared hint advances only on positive
          consumption evidence (code 0 or ``acc_seq`` ante event).
        - NOT_LANDED: no last hash, not landed, or the re-query failed — the
          caller falls through to its normal retry path.

        Never raises.
        """
        pending.last_landed_error = None
        if not pending.last_tx_hash:
            return _LandedOutcome.NOT_LANDED
        landed_resp = await self._try_confirm_landed(pending.last_tx_hash)
        if landed_resp is None:
            return _LandedOutcome.NOT_LANDED
        err = self._exception_from_tx_response(landed_resp)
        if pending.last_sequence is not None:
            self._note_sequence_if_consumed(landed_resp, pending.last_sequence)
        if (
            isinstance(err, _RETRYABLE_TX_ERRORS)
            and pending.attempt < pending.max_retries
        ):
            pending.last_landed_error = err
            return _LandedOutcome.RETRY_NEW_SEQUENCE
        self._resolve_landed(pending, landed_resp)
        return _LandedOutcome.FINALIZED

    async def _confirm_landed_with_grace(self, pending: "PendingTx", max_attempts: int = 3) -> "_LandedOutcome":
        """Re-check pending's last hash a bounded number of times, giving the
        indexer a grace window (query_interval_secs between checks) to catch up.
        Returns the first non-NOT_LANDED outcome, or NOT_LANDED once the window
        is exhausted. Used when a same-sequence idempotency re-broadcast is
        rejected at CheckTx — near-certain proof the original landed but is not
        yet indexed.
        """
        for _ in range(max_attempts):
            await asyncio.sleep(self.query_interval_secs)
            outcome = await self._bail_if_landed(pending)
            if outcome is not _LandedOutcome.NOT_LANDED:
                return outcome
        return _LandedOutcome.NOT_LANDED

    @staticmethod
    def _consume_landed_gas_seed(pending: "PendingTx") -> Optional[int]:
        """Read-and-clear pending.last_landed_error; if the landed tx ran out
        of gas, return a retry gas limit seeded from its gas_wanted (same bump
        the OutOfGasError handler applies) — reusing the gas limit that just
        proved too small would only fail again. None otherwise.
        """
        landed_err, pending.last_landed_error = pending.last_landed_error, None
        if isinstance(landed_err, OutOfGasError) and landed_err.gas_wanted:
            return int(landed_err.gas_wanted * 1.2)
        return None

    def _resolve_landed(self, pending: "PendingTx", tx_response: TxResponse) -> None:
        """Resolve pending's future for a confirmed-landed tx. If the landed
        tx itself failed on-chain (non-zero code), that error is set on the
        future rather than raised — this may be called from within an except
        handler, and raising here would escape _attempt_submissions (a
        detached asyncio task), leaving the future unresolved forever.
        """
        self._log_tx_response(tx_response)
        try:
            self._raise_for_status(tx_response)
        except Exception as err:
            # Bare Exception is deliberate: this resolves the future for a
            # DETACHED task, so ANY error must land on the future — letting one
            # escape would leave the caller awaiting forever. asyncio.CancelledError
            # and KeyboardInterrupt are BaseException (py>=3.10), so cancellation
            # still propagates correctly and is not swallowed here.
            pending._set_exception(err)
            return
        pending._set_result(tx_response)

    def _classify_error_from_message(self, error_msg: str) -> type[Exception]:
        """
        Classify error type based on error message content.

        Args:
            error_msg: Error message string to classify

        Returns:
            Exception class that best matches the error message
        """
        error_lower = error_msg.lower()

        if "out of gas" in error_lower:
            return OutOfGasError
        elif "account sequence mismatch" in error_lower:
            return AccountSequenceMismatchError
        elif "insufficient fees" in error_lower:
            return InsufficientFeesError
        else:
            return TxError

    def _exception_from_tx_response(self, resp: TxResponse):
        if resp.code == 0:
            return None

        # sdk ErrTxTimeoutHeight — the chain rejected the tx because its
        # timeout_height passed. Classified by codespace+code (not raw_log) as
        # it is a terminal, expected outcome handled without retry.
        if is_tx_timeout_height(resp.codespace, resp.code):
            return TxExpiredError(
                codespace=resp.codespace,
                code=resp.code,
                message=resp.raw_log,
                tx_hash=resp.txhash,
            )

        # sdk ErrMempoolIsFull — CheckTx refused admission; transient and
        # handled by waiting, so classified by codespace+code, not raw_log.
        if is_mempool_full(resp.codespace, resp.code):
            return MempoolFullError(
                codespace=resp.codespace,
                code=resp.code,
                message=resp.raw_log,
                tx_hash=resp.txhash,
            )

        error_class = self._classify_error_from_message(resp.raw_log)

        if error_class == OutOfGasError:
            gas_wanted = getattr(resp, "gas_wanted", None)
            gas_used = getattr(resp, "gas_used", None)
            return OutOfGasError(
                f"Transaction ran out of gas: {resp.raw_log}",
                gas_wanted=int(gas_wanted) if gas_wanted else None,
                gas_used=int(gas_used) if gas_used else None,
            )
        elif error_class == AccountSequenceMismatchError:
            return AccountSequenceMismatchError(f"Sequence mismatch: {resp.raw_log}")
        elif error_class == InsufficientFeesError:
            return InsufficientFeesError(f"insufficient fees{self._fee_granter_hint()}: {resp.raw_log}")
        else:
            return TxError(
                codespace=resp.codespace,
                code=resp.code,
                message=resp.raw_log,
                tx_hash=resp.txhash
            )

    def _fee_granter_hint(self) -> str:
        """Name the granter in fee errors when one is configured.

        A revoked or missing fee grant surfaces as a plain insufficient-fee
        error against a signer that was never meant to hold funds, which reads
        as "the wallet is broke" and sends debugging the wrong way. The
        allowance itself is not queried here: the feegrant module has no REST
        wrapper generated, so a check would silently only work in gRPC mode.
        """
        if self.fee_granter is None:
            return ""
        return (
            f" (fee granter {self.fee_granter} is configured — verify the grant to "
            f"{self.wallet.address()} still exists and its spend limit is not exhausted)"
        )

    def _exception_from_simulation_error(self, error: GRPCError) -> Exception:
        """Map a Simulate gRPC failure to the exception ``submit_transaction`` expects.

        Transport / deadline statuses become ``SimulationUnavailableError`` so
        the caller falls back to the static gas table. Message-level rejects
        become ``TxError`` with the parsed ABCI codespace and code when the
        log has them; otherwise ``TxError`` still, with the gRPC status as
        ``code`` (handler/ante rejects such as ``unauthorized``).
        """
        if error.status in _SIMULATION_TRANSPORT_STATUSES:
            return SimulationUnavailableError(
                f"Simulation unavailable ({error.status.name}): {error.message or error}"
            )

        error_msg = error.message or str(error)
        error_class = self._classify_error_from_message(error_msg)

        if error_class == OutOfGasError:
            return OutOfGasError(f"Simulation ran out of gas: {error_msg}")
        if error_class == AccountSequenceMismatchError:
            return AccountSequenceMismatchError(
                f"Sequence mismatch during simulation: {error_msg}"
            )
        if error_class == InsufficientFeesError:
            return InsufficientFeesError(
                f"Insufficient fees during simulation{self._fee_granter_hint()}: {error_msg}"
            )

        parsed = parse_abci_codespace_code(error_msg)
        if parsed is not None:
            codespace, code = parsed
            if is_tx_timeout_height(codespace, code):
                return TxExpiredError(
                    codespace=codespace,
                    code=code,
                    message=error_msg,
                    tx_hash=None,
                )
            return TxError(
                codespace=codespace,
                code=code,
                message=error_msg,
                tx_hash=None,
            )

        # No ABCI pair, but this is not a transport failure (UNKNOWN /
        # INVALID_ARGUMENT / PERMISSION_DENIED, …). Cosmos often reports a
        # handler/ante reject as Status.UNKNOWN plus a short string like
        # "unauthorized". Treat it as a terminal TxError so we do not
        # broadcast. code falls back to the gRPC status only when the log
        # has no codespace/code pair.
        return TxError(
            codespace="simulation",
            code=error.status.value,
            message=error_msg,
            tx_hash=None,
        )

    async def _estimate_gas(self, type_url: str) -> int:
        if self.base_gas is not None:
            return int(self.base_gas * self.gas_adjustment)

        base_gas = self._default_gas_limits.get(type_url, 200000)

        # Add safety margin
        return int(base_gas * self.gas_adjustment)


    async def _get_current_gas_price(self) -> float:
        """
        Get current gas price with caching.

        Queries feemarket module for dynamic gas price, falling back to static
        config price on failure. Caches result for configured TTL.

        Returns:
            Gas price in base units per gas unit
        """
        # Check cache validity
        if self._cached_gas_price is not None and self._gas_price_cache_time is not None:
            age = datetime.now() - self._gas_price_cache_time
            if age.total_seconds() < self._gas_price_cache_ttl_secs:
                return float(self._cached_gas_price)

        # Try dynamic price if enabled
        if self.config.use_dynamic_gas_price and self.feemarket_client is not None:
            try:
                response = await self.feemarket_client.gas_price(
                    GasPriceRequest(denom=self.config.fee_denom)
                )
                if response.price is not None:
                    # DecCoin.amount is a string decimal with 18 decimal places (cosmos.Dec format)
                    # e.g., "10000000000000000000" represents 10.0
                    price_raw = Decimal(response.price.amount)
                    price = price_raw / Decimal(10 ** 18)
                    adjusted_price = price * Decimal(str(self.config.dynamic_gas_price_default_multiplier))
                    self._cached_gas_price = adjusted_price
                    self._gas_price_cache_time = datetime.now()
                    logger.debug(f"Using dynamic gas price: {adjusted_price} {self.config.fee_denom}/gas")
                    # Feemarket returns the minimum acceptable price; apply configured buffer
                    # to avoid "insufficient fees" rejections from validators with higher minimums.
                    return float(adjusted_price)
            except Exception as e:
                logger.debug(f"Failed to query dynamic gas price, using static: {e}")

        # Fall back to static config price
        return self.config.fee_minimum_gas_price


    async def _check_network_congestion(self) -> Optional[float]:
        """
        Check network congestion via feemarket state.

        Returns:
            Congestion multiplier (1.0 = normal, >1.0 = congested) or None if check failed
        """
        if not self.config.congestion_aware_fees or self.feemarket_client is None:
            return None

        try:
            state_resp = await self.feemarket_client.state(StateRequest())
            if state_resp.state is None:
                return None

            state = state_resp.state

            # Calculate average utilization in window
            if not state.window:
                return None

            params_resp = await self.feemarket_client.params(ParamsRequest())
            if params_resp.params is None:
                return None

            avg_utilization = sum(state.window) / len(state.window)
            max_utilization = params_resp.params.max_block_utilization

            if max_utilization == 0:
                return None

            utilization_ratio = avg_utilization / max_utilization

            # Suggest multiplier based on utilization
            # >80% = congested, suggest 1.5x
            # >90% = very congested, suggest 2.0x
            if utilization_ratio > 0.9:
                logger.debug(f"High network congestion detected: {utilization_ratio:.1%}")
                return 2.0
            elif utilization_ratio > 0.8:
                logger.debug(f"Moderate network congestion detected: {utilization_ratio:.1%}")
                return 1.5

            return 1.0

        except Exception as e:
            logger.debug(f"Failed to check network congestion: {e}")
            return None


    async def _calculate_optimal_fee(self, gas_limit: int, fee_multiplier: float) -> Coin:
        """
        Calculate optimal transaction fee.

        Uses dynamic gas prices from feemarket when available, falling back to
        static config prices. Applies fee tier multiplier and optional congestion
        multiplier.

        Args:
            gas_limit: Gas limit for the transaction
            fee_multiplier: Base fee tier multiplier (from retry logic)

        Returns:
            Coin object with calculated fee amount
        """
        # Get current gas price (cached or fresh)
        base_price = await self._get_current_gas_price()

        # Apply fee tier multiplier
        price_with_tier = base_price * fee_multiplier

        # Apply congestion multiplier if enabled
        congestion_multiplier = await self._check_network_congestion()
        if congestion_multiplier is not None and congestion_multiplier > 1.0:
            price_with_tier *= congestion_multiplier
            logger.debug(f"Applied congestion multiplier: {congestion_multiplier}x")

        fee_amount = int(gas_limit * price_with_tier)
        if self.max_fees is not None and fee_amount > self.max_fees:
            raise MaxFeesExceededError(
                f"Computed fee {fee_amount}{self.config.fee_denom} exceeds max_fees cap "
                f"{self.max_fees}{self.config.fee_denom} (gas_limit={gas_limit})"
            )
        return Coin(amount=fee_amount, denom=self.config.fee_denom)


    async def _pre_flight_checks(self):
        if not self.wallet:
            raise Exception("No wallet configured")

        try:
            # Check if account exists
            _ = await self.auth_client.account(QueryAccountRequest(address=str(self.wallet.address())))

            # Check balance (estimate worst-case fee for checks)
            estimated_fee = int(300000 * self.config.fee_minimum_gas_price * self._fee_multipliers[FeeTier.PRIORITY])

            if self.fee_granter is not None:
                # The granter pays the fees, so never reject on the signer's balance.
                # A low/unreadable granter balance is only warned about - the fee
                # grant is on chain and the broadcast itself is the real check.
                resp = await self.bank_client.balance(QueryBalanceRequest(address=str(self.fee_granter), denom=self.config.fee_denom))
                if resp is not None and resp.balance is not None and int(resp.balance.amount) < estimated_fee:
                    logger.warning(
                        f"Fee granter {self.fee_granter} balance {resp.balance.amount} {self.config.fee_denom} "
                        f"is below the estimated fee {estimated_fee} {self.config.fee_denom}"
                    )
                # The signer's own balance is not a gate here, but it is the
                # first thing anyone looks at in the field, so record it.
                signer_resp = await self.bank_client.balance(QueryBalanceRequest(address=str(self.wallet.address()), denom=self.config.fee_denom))
                if signer_resp is not None and signer_resp.balance is not None:
                    logger.debug(
                        f"Fees are paid by granter {self.fee_granter}; signer {self.wallet.address()} "
                        f"holds {signer_resp.balance.amount} {self.config.fee_denom}"
                    )
                return

            resp = await self.bank_client.balance(QueryBalanceRequest(address=str(self.wallet.address()), denom=self.config.fee_denom))
            if resp is not None and resp.balance is not None:
                if int(resp.balance.amount) < estimated_fee:
                    raise InsufficientBalanceError(
                        f"Insufficient balance: need at least {estimated_fee} {self.config.fee_denom}, "
                        f"have {resp.balance}. Please fund your wallet."
                    )

                # Warn if balance is getting low
                if int(resp.balance.amount) < estimated_fee * 5:
                    logger.debug(f"⚠️ Low balance warning: {resp.balance} {self.config.fee_denom} remaining")

        except InsufficientBalanceError:
            raise
        except Exception as e:
            logger.debug(f"Pre-flight check warning: {e}")


    def _create_any_message(self, message, type_url: str):
        """
        Convert a betterproto2 message to a format cosmpy can handle without double-wrapping.
        This exists because we're still using cosmpy's transaction signing and serialization,
        and therefore their protobufs, which are not betterproto2 protobufs.  The underlying
        wire protocol is compatible, but the libraries/interfaces are not.
        """
        logger.debug(f"Creating message wrapper for type_url: {type_url}")
        
        class BetterprotoWrapper:
            def __init__(self, betterproto_message, type_url: str):
                self._message_bytes = bytes(betterproto_message)
                self._type_url = type_url
                logger.debug(f"Wrapper created with {len(self._message_bytes)} bytes")
                
            def SerializeToString(self, deterministic: bool = False) -> bytes:
                """Return the serialized betterproto message bytes."""
                # Note: betterproto serialization is already deterministic, 
                # so we can ignore the deterministic parameter
                return self._message_bytes
                
            @property
            def DESCRIPTOR(self):
                """Mock descriptor that cosmpy uses to determine type URL."""
                class MockDescriptor:
                    def __init__(self, type_url: str):
                        # Remove leading slash for full_name format
                        self.full_name = type_url.lstrip('/')
                        
                return MockDescriptor(self._type_url)
        
        wrapped_message = BetterprotoWrapper(message, type_url)
        return wrapped_message
