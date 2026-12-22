"""Single-owner per-wallet Cosmos transaction manager."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from datetime import datetime, timedelta
from enum import Enum
from typing import Any, Optional, Union, cast

from cosmpy.aerial.client.utils import ensure_timedelta
from cosmpy.aerial.coins import Coin
from cosmpy.aerial.tx import SigningCfg, Transaction, TxFee
from cosmpy.aerial.wallet import Wallet
from cosmpy.crypto.address import Address
from cosmpy.protos.cosmos.tx.v1beta1.tx_pb2 import TxRaw as CosmpyTxRaw
from google.protobuf.message import Message
from grpclib.const import Status
from grpclib.exceptions import GRPCError

from allora_sdk.rpc_client.chain_errors import (
    SDK_CODESPACE,
    SDK_ERR_TX_TIMEOUT_HEIGHT,
)
from allora_sdk.rpc_client.config import AlloraNetworkConfig
from allora_sdk.rpc_client.gas import (
    DEFAULT_GAS_LIMITS,
    FEE_TIER_MULTIPLIERS,
    GasEstimator,
)
from allora_sdk.rpc_client.interfaces import (
    CosmosAuthV1Beta1QueryLike,
    CosmosBankV1Beta1QueryLike,
    CosmosBaseTendermintV1Beta1ServiceLike,
    CosmosTxV1Beta1ServiceLike,
    FeemarketFeemarketV1QueryLike,
)
from allora_sdk.rpc_client.protos.cosmos.auth.v1beta1 import (
    QueryAccountInfoRequest,
    QueryAccountRequest,
)
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import QueryBalanceRequest
from allora_sdk.rpc_client.protos.cosmos.base.abci.v1beta1 import TxResponse
from allora_sdk.rpc_client.protos.cosmos.base.tendermint.v1beta1 import GetLatestBlockRequest
from allora_sdk.rpc_client.protos.cosmos.tx.v1beta1 import (
    BroadcastMode,
    BroadcastTxRequest,
    GetTxRequest,
    SimulateRequest,
)
from allora_sdk.rpc_client.tx_errors import (
    RETRYABLE_TX_ERRORS as _RETRYABLE_TX_ERRORS,
    SIMULATION_FALLBACK_ERRORS as _SIMULATION_FALLBACK_ERRORS,
    AccountSequenceMismatchError,
    FeeTier,
    InsufficientBalanceError,
    InsufficientFeesError,
    MaxFeesExceededError,
    OutOfGasError,
    SimulationUnavailableError,
    TxError,
    TxExpiredError,
    TxNotFoundError,
    TxTimeoutError,
    WalletNotConfiguredError,
    classify_error_message,
    exception_from_simulation_error,
    exception_from_tx_response,
    parse_fee_granter,
)

__all__ = [
    "AccountSequenceMismatchError",
    "FeeTier",
    "GAS_RETRY_STEP",
    "InsufficientBalanceError",
    "InsufficientFeesError",
    "MaxFeesExceededError",
    "OutOfGasError",
    "PendingTx",
    "SimulationUnavailableError",
    "TxError",
    "TxExpiredError",
    "TxManager",
    "TxNotFoundError",
    "TxTimeoutError",
    "WalletNotConfiguredError",
]

logger = logging.getLogger("allora_sdk")

# Per-attempt gas escalation step (non-compounding: 1.0x, 1.15x, 1.30x, ...).
GAS_RETRY_STEP = 0.15


class _LandedOutcome(Enum):
    """Outcome of checking whether a previous broadcast landed on chain."""

    NOT_LANDED = "not_landed"
    FINALIZED = "finalized"
    RETRY_NEW_SEQUENCE = "retry_new_sequence"


class PendingTx:
    """Handle to an in-flight transaction submitted through ``TxManager``."""

    def __init__(
        self,
        manager: "TxManager",
        *,
        parent_tx_id: int,
        type_url: str,
        msgs: Any,
        fee_tier: FeeTier,
        max_retries: int,
        timeout: Optional[timedelta],
        timeout_height: Optional[int] = None,
    ) -> None:
        self.manager = manager
        self.parent_tx_id = parent_tx_id
        self.created_at = datetime.now()
        self.start = self.created_at
        self.type_url = type_url
        self.msgs = msgs
        self.fee_tier = fee_tier
        self.max_retries = max_retries
        self.timeout = timeout
        self.timeout_height = timeout_height

        self.last_tx_hash: Optional[str] = None
        self.last_gas_limit: Optional[int] = None
        self.last_fee: Optional[Coin] = None
        self.last_sequence: Optional[int] = None
        self.last_landed_error: Optional[Exception] = None
        self.attempt: int = 0

        self._final_future: asyncio.Future[TxResponse] = asyncio.get_running_loop().create_future()
        self._task: Optional[asyncio.Task[None]] = None
        self._same_seq_rebroadcast: bool = False

    async def wait(self) -> TxResponse:
        """Await transaction inclusion and return the on-chain ``TxResponse``."""
        try:
            return await self._final_future
        except asyncio.CancelledError:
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


class _BetterprotoAnyWrapper:
    """Adapter exposing a ``betterproto2`` message in the shape ``cosmpy`` expects."""

    def __init__(self, betterproto_message: Any, type_url: str) -> None:
        self._message_bytes = bytes(betterproto_message)
        self._type_url = type_url

    def SerializeToString(self, deterministic: bool = False) -> bytes:
        return self._message_bytes

    @property
    def DESCRIPTOR(self) -> Any:
        full_name = self._type_url.lstrip("/")

        class _Descriptor:
            pass

        d = _Descriptor()
        d.full_name = full_name  # type: ignore[attr-defined]
        return d


class TxManager:
    """Single-owner transaction manager for one Cosmos signing wallet.

    Serializes submissions for its wallet behind an internal ``asyncio.Lock`` and
    tracks the wallet's next known account sequence, so multiple topics or
    services sharing one ``AlloraRPCClient`` never race account sequences.
    """

    def __init__(
        self,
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
    ) -> None:
        if account_sequence_retry_delay is not None and (
            not math.isfinite(account_sequence_retry_delay) or account_sequence_retry_delay < 0
        ):
            raise ValueError(
                f"account_sequence_retry_delay must be a finite value >= 0, got {account_sequence_retry_delay}"
            )
        if max_retries is not None and (
            not isinstance(max_retries, int) or isinstance(max_retries, bool) or max_retries < 0
        ):
            raise ValueError(f"max_retries must be an int >= 0, got {max_retries!r}")

        self.wallet = wallet
        self.tx_client = tx_client
        self.auth_client = auth_client
        self.bank_client = bank_client
        self.feemarket_client = feemarket_client
        self.tendermint_client = tendermint_client
        self.config = config

        self.fee_granter: Optional[Address] = parse_fee_granter(fee_granter)
        self.account_sequence_retry_delay = account_sequence_retry_delay
        self.simulate_gas_from_start: bool = (
            simulate_gas_from_start if simulate_gas_from_start is not None else True
        )
        self.default_max_retries: int = 2 if max_retries is None else max_retries
        self.query_interval_secs = query_interval_secs
        self.query_timeout_secs = query_timeout_secs

        self.gas = GasEstimator(
            config=config,
            feemarket_client=feemarket_client,
            gas_adjustment=gas_adjustment,
            base_gas=base_gas,
            max_fees=max_fees,
        )
        self._default_gas_limits = dict(DEFAULT_GAS_LIMITS)
        self._fee_multipliers = dict(FEE_TIER_MULTIPLIERS)

        self.parent_tx_id = 0
        self._parent_tx_id_lock = asyncio.Lock()
        # Serializes build -> broadcast -> confirm for this wallet so multiple
        # topics sharing one client never race account sequences.
        self._submit_lock = asyncio.Lock()
        self._next_sequence: Optional[int] = None
        self._inflight: set[PendingTx] = set()

    @property
    def max_fees(self) -> Optional[int]:
        return self.gas.max_fees

    @max_fees.setter
    def max_fees(self, value: Optional[int]) -> None:
        self.gas.max_fees = value

    @property
    def gas_adjustment(self) -> float:
        return self.gas.gas_adjustment

    @gas_adjustment.setter
    def gas_adjustment(self, value: float) -> None:
        self.gas.gas_adjustment = value

    @property
    def base_gas(self) -> Optional[int]:
        return self.gas.base_gas

    @base_gas.setter
    def base_gas(self, value: Optional[int]) -> None:
        self.gas.base_gas = value

    @property
    def _cached_gas_price(self):
        return self.gas._cached_gas_price

    @_cached_gas_price.setter
    def _cached_gas_price(self, value) -> None:
        self.gas._cached_gas_price = value

    @property
    def _gas_price_cache_time(self):
        return self.gas._gas_price_cache_time

    @_gas_price_cache_time.setter
    def _gas_price_cache_time(self, value) -> None:
        self.gas._gas_price_cache_time = value

    async def submit_transaction(
        self,
        type_url: str,
        msgs: list[Any],
        fee_tier: FeeTier = FeeTier.STANDARD,
        max_retries: Optional[int] = None,
        timeout: Optional[timedelta] = None,
        account_seq: Optional[int] = None,
        timeout_height: Optional[int] = None,
    ) -> PendingTx:
        """Simulate (optional) and enqueue a transaction for broadcast and confirmation."""
        if self.wallet is None:
            raise WalletNotConfiguredError("No wallet configured. Initialize client with private key or mnemonic.")

        retries = self.default_max_retries if max_retries is None else max_retries
        if not isinstance(retries, int) or isinstance(retries, bool) or retries < 0:
            raise ValueError(f"max_retries must be an int >= 0, got {retries!r}")

        estimated_gas_limit = await self._simulate_if_enabled(type_url, msgs, fee_tier)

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

        task = asyncio.create_task(
            self._attempt_submissions(pending, estimated_gas_limit, account_seq=account_seq)
        )
        pending._task = task
        self._inflight.add(pending)
        task.add_done_callback(lambda _: self._inflight.discard(pending))
        return pending

    async def _simulate_if_enabled(
        self,
        type_url: str,
        msgs: list[Any],
        fee_tier: FeeTier,
    ) -> Optional[int]:
        """Run optional pre-broadcast gas simulation; surface terminal rejects."""
        if not self.simulate_gas_from_start:
            return None
        try:
            estimated = await self.simulate_transaction(type_url, msgs)
            await self._calculate_optimal_fee(estimated, self._fee_multipliers[fee_tier])
            return estimated
        except (MaxFeesExceededError, TxError):
            raise
        except _SIMULATION_FALLBACK_ERRORS as err:
            logger.debug("Simulation unavailable for %s, falling back to default gas: %s", type_url, err)
            return None
        except Exception as err:
            logger.debug("Simulation failed for %s, falling back to default gas: %s", type_url, err)
            return None

    async def close(self) -> None:
        """Cancel all in-flight submission tasks and wait for them to unwind."""
        pendings = list(self._inflight)
        tasks = [p._task for p in pendings if p._task is not None]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        for pending in pendings:
            if not pending._final_future.done():
                pending._final_future.cancel()
        self._inflight.clear()

    async def stop(self) -> None:
        """Alias for ``close()`` matching the websocket subscriber lifecycle."""
        await self.close()

    async def simulate_transaction(self, type_url: str, msgs: list[Any]) -> int:
        """Simulate a transaction server-side and return adjusted gas units."""
        if self.wallet is None:
            raise WalletNotConfiguredError("No wallet configured. Initialize client with private key or mnemonic.")

        resp = await self.auth_client.account_info(QueryAccountInfoRequest(address=str(self.wallet.address())))
        if resp.info is None:
            raise RuntimeError("account_info query response is none")

        any_messages = [self._create_any_message(msg, type_url) for msg in msgs]
        base_gas_limit = await self._estimate_gas(type_url)
        current_gas_limit = max(base_gas_limit, 200000)
        max_simulation_gas = max(int(current_gas_limit * 5), 2_000_000)

        while True:
            tx = Transaction()
            for msg in any_messages:
                tx.add_message(msg)

            tx.seal(
                signing_cfgs=[SigningCfg.direct(self.wallet.public_key(), sequence_num=resp.info.sequence)],
                fee=TxFee(
                    amount=[Coin(amount=1, denom=self.config.fee_denom)],
                    gas_limit=current_gas_limit,
                    granter=self.fee_granter,
                ),
            )
            tx.complete()
            assert tx.tx is not None

            tx_raw = CosmpyTxRaw(
                body_bytes=cast(Message, tx.tx.body).SerializeToString(),
                auth_info_bytes=cast(Message, tx.tx.auth_info).SerializeToString(),
                signatures=[b""],
            )
            try:
                sim_resp = await self.tx_client.simulate(SimulateRequest(tx_bytes=tx_raw.SerializeToString()))
                if sim_resp is None or sim_resp.gas_info is None:
                    raise RuntimeError("Simulation response is None or missing gas_info")
                return int(int(sim_resp.gas_info.gas_used) * self.gas_adjustment)
            except GRPCError as err:
                mapped = self._exception_from_simulation_error(err)
                if isinstance(mapped, OutOfGasError) and current_gas_limit < max_simulation_gas:
                    current_gas_limit = min(max_simulation_gas, int(current_gas_limit * 1.5))
                    continue
                raise mapped from err

    def _is_exhausted(self, pending: PendingTx, attempt: int, start: datetime) -> bool:
        return attempt == pending.max_retries or bool(
            pending.timeout and start + pending.timeout < datetime.now()
        )

    async def _await_sequence_retry_delay(self, pending: PendingTx, start: datetime) -> bool:
        """Sleep for ``account_sequence_retry_delay``, failing ``pending`` if timeout expires."""
        if self.account_sequence_retry_delay is None:
            return False
        delay = self.account_sequence_retry_delay
        expired = False
        if pending.timeout:
            remaining = (start + pending.timeout - datetime.now()).total_seconds()
            if delay >= remaining:
                delay, expired = max(0.0, remaining), True
        await asyncio.sleep(delay)
        if expired or (pending.timeout and start + pending.timeout < datetime.now()):
            pending._set_exception(
                AccountSequenceMismatchError("Transaction deadline exceeded after account sequence retry delay")
            )
            return True
        return False

    async def _raise_if_expired(self, pending: PendingTx) -> None:
        """Fail fast with ``TxExpiredError`` if chain tip has already reached ``timeout_height``."""
        if not pending.timeout_height or self.tendermint_client is None:
            return
        try:
            resp = await self.tendermint_client.get_latest_block(GetLatestBlockRequest())
            block = resp.sdk_block or resp.block
            height = int(block.header.height) if block is not None and block.header is not None else None
        except Exception as exc:
            logger.debug("Could not read latest height before broadcast; relying on CheckTx: %r", exc)
            return

        if height is not None and height >= pending.timeout_height:
            raise TxExpiredError(
                codespace=SDK_CODESPACE,
                code=SDK_ERR_TX_TIMEOUT_HEIGHT,
                message=f"timeout height {pending.timeout_height} unreachable: latest committed height is {height}",
            )

    async def _attempt_submissions(
        self,
        pending: PendingTx,
        gas_limit: Optional[int],
        account_seq: Optional[int] = None,
    ) -> None:
        """Serialize submissions per wallet and run broadcast/confirm attempts."""
        async with self._submit_lock:
            await self._attempt_submissions_locked(pending, gas_limit, account_seq=account_seq)

    async def _attempt_submissions_locked(
        self,
        pending: PendingTx,
        gas_limit: Optional[int],
        account_seq: Optional[int] = None,
    ) -> None:
        """Execute broadcast/confirm attempts with gas ladder and idempotent retries."""
        start = datetime.now()
        fee_multiplier = self._fee_multipliers[pending.fee_tier]

        base_gas_limit = gas_limit
        if base_gas_limit is None:
            try:
                base_gas_limit = await self._estimate_gas(pending.type_url)
            except Exception as err:
                pending._set_exception(err)
                return

        override_gas_limit: Optional[int] = None
        retry_gas_floor = 0
        next_account_seq = account_seq

        for attempt in range(pending.max_retries + 1):
            if override_gas_limit is not None:
                attempt_gas_limit = override_gas_limit
                override_gas_limit = None
            else:
                ladder_limit = int(round(base_gas_limit * (1.0 + attempt * GAS_RETRY_STEP)))
                attempt_gas_limit = max(ladder_limit, retry_gas_floor)

            try:
                pending.attempt = attempt
                await self._raise_if_expired(pending)
                await self._pre_flight_checks()

                tx_hash, used_gas_limit, used_fee, used_seq = await self._build_and_broadcast(
                    pending.type_url,
                    pending.msgs,
                    attempt_gas_limit,
                    fee_multiplier,
                    1.0,
                    next_account_seq,
                    timeout_height=pending.timeout_height,
                )

                pending.last_tx_hash = tx_hash
                pending.last_gas_limit = used_gas_limit
                pending.last_fee = used_fee
                pending.last_sequence = used_seq
                next_account_seq = used_seq

                resp = await self.wait_for_tx(tx_hash, timeout=timedelta(seconds=30), poll_period=timedelta(seconds=2))
                assert resp.tx_response is not None
                self._log_tx_response(resp.tx_response)
                next_account_seq = used_seq + 1
                if resp.tx_response.code == 0:
                    self._record_consumed_sequence(used_seq)
                self._raise_for_status(resp.tx_response)

                pending._set_result(resp.tx_response)
                return

            except OutOfGasError as err:
                if self._is_exhausted(pending, attempt, start):
                    pending._set_exception(err)
                    return
                suggested = int(err.gas_wanted * 1.2) if err.gas_wanted else int(attempt_gas_limit * 1.3)
                retry_gas_floor = max(retry_gas_floor, suggested)
                override_gas_limit = retry_gas_floor
                continue

            except InsufficientFeesError:
                self.gas.invalidate_price_cache()
                fee_multiplier = 1.0 + attempt * 0.5
                if self._is_exhausted(pending, attempt, start):
                    pending._set_exception(
                        InsufficientFeesError("Transaction failed after multiple attempts due to insufficient fees")
                    )
                    return
                continue

            except AccountSequenceMismatchError:
                if await self._bail_if_landed(pending) is _LandedOutcome.FINALIZED:
                    return

                if pending._same_seq_rebroadcast:
                    pending._same_seq_rebroadcast = False
                    outcome = await self._confirm_landed_with_grace(pending)
                    if outcome is _LandedOutcome.FINALIZED:
                        return
                    if outcome is _LandedOutcome.RETRY_NEW_SEQUENCE:
                        next_account_seq = None
                        seeded = self._consume_landed_gas_seed(pending)
                        if seeded is not None:
                            retry_gas_floor = max(retry_gas_floor, seeded)
                            override_gas_limit = retry_gas_floor

                # Re-sync sequence from chain on next attempt.
                self._next_sequence = None
                next_account_seq = None
                if self._is_exhausted(pending, attempt, start):
                    pending._set_exception(
                        AccountSequenceMismatchError(
                            "Transaction failed after multiple attempts due to repeated account sequence mismatches"
                        )
                    )
                    return
                if await self._await_sequence_retry_delay(pending, start):
                    return
                continue

            except TxTimeoutError:
                outcome = await self._bail_if_landed(pending)
                if outcome is _LandedOutcome.FINALIZED:
                    return
                if outcome is _LandedOutcome.RETRY_NEW_SEQUENCE:
                    next_account_seq = None
                    seeded = self._consume_landed_gas_seed(pending)
                    if seeded is not None:
                        retry_gas_floor = max(retry_gas_floor, seeded)
                        override_gas_limit = retry_gas_floor
                else:
                    pending._same_seq_rebroadcast = True

                if self._is_exhausted(pending, attempt, start):
                    pending._set_exception(
                        TxTimeoutError("Transaction timed out after multiple attempts", tx_hash=pending.last_tx_hash)
                    )
                    return
                continue

            except TxExpiredError as err:
                if not pending.last_tx_hash:
                    pending._set_exception(err)
                    return
                outcome = await self._bail_if_landed(pending)
                if outcome is _LandedOutcome.NOT_LANDED:
                    outcome = await self._confirm_landed_with_grace(pending)
                if outcome is _LandedOutcome.FINALIZED:
                    return
                if outcome is _LandedOutcome.RETRY_NEW_SEQUENCE:
                    pending._set_exception(pending.last_landed_error or err)
                    return
                pending._set_exception(
                    TxTimeoutError(
                        f"broadcast {pending.last_tx_hash} unconfirmed; "
                        f"timeout height {pending.timeout_height} closed before inclusion could be resolved",
                        tx_hash=pending.last_tx_hash,
                    )
                )
                return

            except MaxFeesExceededError as err:
                pending._set_exception(err)
                return

            except asyncio.TimeoutError as err:
                if self._is_exhausted(pending, attempt, start):
                    pending._set_exception(TxTimeoutError(f"query deadline exceeded before broadcast: {err}"))
                    return
                continue

            except Exception as err:
                pending._set_exception(err)
                return

        pending._set_exception(TxTimeoutError("Transaction failed after maximum retries"))

    def _record_consumed_sequence(self, seq: int) -> None:
        candidate = seq + 1
        if self._next_sequence is None or candidate > self._next_sequence:
            self._next_sequence = candidate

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
        """Build, sign, and SYNC-broadcast a transaction; return ``(hash, gas, fee, seq)``."""
        any_messages = [self._create_any_message(msg, type_url) for msg in msgs]
        tx = Transaction()
        for msg in any_messages:
            tx.add_message(msg)

        if gas_limit is None:
            gas_limit = await self._estimate_gas(type_url)

        gas_limit = int(gas_limit * gas_multiplier)
        fee = await self._calculate_optimal_fee(gas_limit, fee_multiplier)

        resp = await self.auth_client.account_info(QueryAccountInfoRequest(address=str(self.wallet.address())))
        if resp.info is None:
            raise RuntimeError("account_info query response is none")

        chain_seq = resp.info.sequence
        if account_seq is not None:
            resolved_seq = account_seq
        elif self._next_sequence is not None and self._next_sequence > chain_seq:
            resolved_seq = self._next_sequence
        else:
            resolved_seq = chain_seq

        tx.seal(
            signing_cfgs=[SigningCfg.direct(self.wallet.public_key(), sequence_num=resolved_seq)],
            fee=TxFee(amount=[fee], gas_limit=gas_limit, granter=self.fee_granter),
            timeout_height=timeout_height,
        )
        tx.sign(
            signer=self.wallet.signer(),
            chain_id=self.config.chain_id,
            account_number=resp.info.account_number,
        )
        tx.complete()
        assert tx.tx is not None

        tx_bytes = cast(Message, tx.tx).SerializeToString()
        req = BroadcastTxRequest(tx_bytes=tx_bytes, mode=BroadcastMode.SYNC)

        try:
            broadcast_result = await self.tx_client.broadcast_tx(req)
        except asyncio.TimeoutError:
            logger.warning("broadcast_tx hit its deadline; confirming by hash instead of re-broadcasting")
            return hashlib.sha256(tx_bytes).hexdigest().upper(), gas_limit, fee, resolved_seq

        if broadcast_result is None or broadcast_result.tx_response is None:
            raise RuntimeError("broadcast_tx returned None - check network connectivity")

        err = self._exception_from_tx_response(broadcast_result.tx_response)
        if err is not None:
            raise err

        return broadcast_result.tx_response.txhash, gas_limit, fee, resolved_seq

    async def wait_for_tx(
        self,
        hash: str,
        timeout: Optional[Union[int, float, timedelta]] = None,
        poll_period: Optional[Union[int, float, timedelta]] = None,
    ) -> Any:
        """Poll ``get_tx`` until the hash is indexed or ``timeout`` expires."""
        timeout_td = ensure_timedelta(timeout) if timeout else timedelta(seconds=self.query_timeout_secs)
        poll_td = ensure_timedelta(poll_period) if poll_period else timedelta(seconds=self.query_interval_secs)

        start = datetime.now()
        while True:
            remaining = (timeout_td - (datetime.now() - start)).total_seconds()
            try:
                return await asyncio.wait_for(self._get_tx(hash), timeout=remaining)
            except TxNotFoundError:
                pass
            except asyncio.TimeoutError:
                raise TxTimeoutError()

            if datetime.now() - start >= timeout_td:
                raise TxTimeoutError()
            await asyncio.sleep(poll_td.total_seconds())

    async def _get_tx(self, hash: str) -> Any:
        try:
            resp = await self.tx_client.get_tx(GetTxRequest(hash=hash))
            if resp is None or resp.tx_response is None:
                raise TxNotFoundError()
            return resp
        except GRPCError as err:
            details = err.message or ""
            if err.status == Status.NOT_FOUND or ("tx" in details and "not found" in details):
                raise TxNotFoundError() from err
            raise
        except asyncio.TimeoutError as err:
            raise TxNotFoundError() from err
        except Exception as err:
            details = str(err)
            if "tx" in details and "not found" in details:
                raise TxNotFoundError() from err
            raise

    def _log_tx_response(self, resp: TxResponse) -> None:
        logger.debug(
            "Tx response: code=%s txhash=%s gas_used=%s gas_wanted=%s raw_log=%s",
            resp.code,
            resp.txhash,
            getattr(resp, "gas_used", None),
            getattr(resp, "gas_wanted", None),
            resp.raw_log,
        )

    def _raise_for_status(self, resp: TxResponse) -> None:
        err = self._exception_from_tx_response(resp)
        if err is not None:
            raise err

    async def _try_confirm_landed(self, tx_hash: str) -> Optional[TxResponse]:
        try:
            resp = await self._get_tx(tx_hash)
        except Exception as exc:
            logger.debug("confirm-landed re-query for %s failed: %r", tx_hash, exc)
            return None
        return resp.tx_response if resp is not None else None

    async def _bail_if_landed(self, pending: PendingTx) -> _LandedOutcome:
        pending.last_landed_error = None
        if not pending.last_tx_hash:
            return _LandedOutcome.NOT_LANDED

        landed_resp = await self._try_confirm_landed(pending.last_tx_hash)
        if landed_resp is None:
            return _LandedOutcome.NOT_LANDED

        err = self._exception_from_tx_response(landed_resp)
        if landed_resp.code == 0 and pending.last_sequence is not None:
            self._record_consumed_sequence(pending.last_sequence)

        if isinstance(err, _RETRYABLE_TX_ERRORS) and pending.attempt < pending.max_retries:
            pending.last_landed_error = err
            return _LandedOutcome.RETRY_NEW_SEQUENCE

        self._resolve_landed(pending, landed_resp)
        return _LandedOutcome.FINALIZED

    async def _confirm_landed_with_grace(self, pending: PendingTx, max_attempts: int = 3) -> _LandedOutcome:
        for _ in range(max_attempts):
            await asyncio.sleep(self.query_interval_secs)
            outcome = await self._bail_if_landed(pending)
            if outcome is not _LandedOutcome.NOT_LANDED:
                return outcome
        return _LandedOutcome.NOT_LANDED

    @staticmethod
    def _consume_landed_gas_seed(pending: PendingTx) -> Optional[int]:
        landed_err, pending.last_landed_error = pending.last_landed_error, None
        if isinstance(landed_err, OutOfGasError) and landed_err.gas_wanted:
            return int(landed_err.gas_wanted * 1.2)
        return None

    def _resolve_landed(self, pending: PendingTx, tx_response: TxResponse) -> None:
        self._log_tx_response(tx_response)
        try:
            self._raise_for_status(tx_response)
        except Exception as err:
            pending._set_exception(err)
            return
        pending._set_result(tx_response)

    def _fee_granter_hint(self) -> str:
        if self.fee_granter is None:
            return ""
        return (
            f" (fee granter {self.fee_granter} is configured — verify the grant to "
            f"{self.wallet.address()} still exists and its spend limit is not exhausted)"
        )

    def _classify_error_from_message(self, error_msg: str) -> type[Exception]:
        return classify_error_message(error_msg)

    def _exception_from_tx_response(self, resp: TxResponse) -> Optional[Exception]:
        return exception_from_tx_response(resp, fee_granter_hint=self._fee_granter_hint())

    def _exception_from_simulation_error(self, error: GRPCError) -> Exception:
        return exception_from_simulation_error(error, fee_granter_hint=self._fee_granter_hint())

    async def _estimate_gas(self, type_url: str) -> int:
        if self.base_gas is not None:
            return int(self.base_gas * self.gas_adjustment)
        return int(self._default_gas_limits.get(type_url, 200000) * self.gas_adjustment)

    async def _get_current_gas_price(self) -> float:
        return await self.gas.get_gas_price()

    async def _check_network_congestion(self) -> Optional[float]:
        return await self.gas.check_network_congestion()

    async def _calculate_optimal_fee(self, gas_limit: int, fee_multiplier: float) -> Coin:
        return await self.gas.calculate_fee(gas_limit, fee_multiplier)

    async def _pre_flight_checks(self) -> None:
        if not self.wallet:
            raise WalletNotConfiguredError("No wallet configured")
        try:
            await self.auth_client.account(QueryAccountRequest(address=str(self.wallet.address())))
            estimated_fee = int(
                300000 * self.config.fee_minimum_gas_price * self._fee_multipliers[FeeTier.PRIORITY]
            )
            if self.fee_granter is not None:
                resp = await self.bank_client.balance(
                    QueryBalanceRequest(address=str(self.fee_granter), denom=self.config.fee_denom)
                )
                if resp is not None and resp.balance is not None and int(resp.balance.amount) < estimated_fee:
                    logger.warning(
                        "Fee granter %s balance %s %s is below estimated fee %s %s",
                        self.fee_granter,
                        resp.balance.amount,
                        self.config.fee_denom,
                        estimated_fee,
                        self.config.fee_denom,
                    )
                signer_resp = await self.bank_client.balance(
                    QueryBalanceRequest(address=str(self.wallet.address()), denom=self.config.fee_denom)
                )
                if signer_resp is not None and signer_resp.balance is not None:
                    logger.debug(
                        "Fees paid by granter %s; signer %s holds %s %s",
                        self.fee_granter,
                        self.wallet.address(),
                        signer_resp.balance.amount,
                        self.config.fee_denom,
                    )
                return

            resp = await self.bank_client.balance(
                QueryBalanceRequest(address=str(self.wallet.address()), denom=self.config.fee_denom)
            )
            if resp is not None and resp.balance is not None and int(resp.balance.amount) < estimated_fee:
                raise InsufficientBalanceError(
                    f"Insufficient balance: need at least {estimated_fee} {self.config.fee_denom}, "
                    f"have {resp.balance}. Please fund your wallet."
                )
        except InsufficientBalanceError:
            raise
        except Exception as err:
            logger.debug("Pre-flight check warning: %s", err)

    def _create_any_message(self, message: Any, type_url: str) -> _BetterprotoAnyWrapper:
        return _BetterprotoAnyWrapper(message, type_url)
