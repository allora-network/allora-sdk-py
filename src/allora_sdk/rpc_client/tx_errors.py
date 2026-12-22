"""Domain transaction errors, fee tiers, and chain/simulation error mapping."""

from __future__ import annotations

from enum import Enum
from typing import Optional

import bech32
from cosmpy.crypto.address import Address
from grpclib.const import Status
from grpclib.exceptions import GRPCError

from allora_sdk.rpc_client.chain_errors import (
    is_tx_timeout_height,
    parse_abci_codespace_code,
)
from allora_sdk.rpc_client.protos.cosmos.base.abci.v1beta1 import TxResponse

# gRPC statuses indicating Simulate RPC transport/availability failure rather
# than a message-handler rejection; callers fall back to static gas limits.
SIMULATION_TRANSPORT_STATUSES = frozenset(
    {
        Status.CANCELLED,
        Status.DEADLINE_EXCEEDED,
        Status.RESOURCE_EXHAUSTED,
        Status.ABORTED,
        Status.UNAVAILABLE,
    }
)


class FeeTier(Enum):
    """Transaction fee priority tier."""

    ECO = "eco"
    STANDARD = "standard"
    PRIORITY = "priority"


class TxError(Exception):
    """Base exception for on-chain or simulation transaction errors."""

    def __init__(self, codespace: str, code: int, message: str, tx_hash: Optional[str] = None):
        super().__init__(message)
        self.codespace = codespace
        self.code = code
        self.message = message
        self.tx_hash = tx_hash

    def __str__(self) -> str:
        tx_info = f"tx_hash={self.tx_hash}" if self.tx_hash else "simulation"
        return f"TxError: codespace={self.codespace} code={self.code} {tx_info} {self.message}"


class InsufficientBalanceError(Exception):
    """Raised when the signing account cannot cover estimated fees."""


class OutOfGasError(Exception):
    """Raised when a transaction runs out of gas."""

    def __init__(self, message: str, gas_wanted: Optional[int] = None, gas_used: Optional[int] = None):
        super().__init__(message)
        self.gas_wanted = gas_wanted
        self.gas_used = gas_used


class InsufficientFeesError(Exception):
    """Raised when a transaction fee is below the node's minimum."""


class AccountSequenceMismatchError(Exception):
    """Raised when the signed account sequence disagrees with chain state."""


class WalletNotConfiguredError(Exception):
    """Raised when a transaction is attempted without a configured wallet."""


class MaxFeesExceededError(Exception):
    """Raised when a computed transaction fee exceeds ``max_fees``."""


class TxNotFoundError(Exception):
    """Raised when a transaction hash is not yet indexed."""


class TxTimeoutError(Exception):
    """Raised when waiting for transaction confirmation times out."""

    def __init__(self, message: str = "", tx_hash: Optional[str] = None):
        super().__init__(message)
        self.tx_hash = tx_hash


class TxExpiredError(TxError):
    """Raised when a transaction can no longer land within its ``timeout_height``."""


class SimulationUnavailableError(Exception):
    """Raised when Simulate RPC fails due to transport/availability issues."""


RETRYABLE_TX_ERRORS = (OutOfGasError, AccountSequenceMismatchError, InsufficientFeesError)
SIMULATION_FALLBACK_ERRORS = (
    OutOfGasError,
    AccountSequenceMismatchError,
    InsufficientFeesError,
    SimulationUnavailableError,
)


def parse_fee_granter(fee_granter: Optional[str]) -> Optional[Address]:
    """Validate and convert an optional bech32 ``allo`` fee granter address."""
    if fee_granter is None:
        return None
    if not isinstance(fee_granter, str) or not fee_granter.strip():
        raise ValueError(f"fee_granter must be a non-empty bech32 'allo' address, got {fee_granter!r}")
    if fee_granter != fee_granter.lower():
        raise ValueError(f"fee_granter must be lowercase bech32, got {fee_granter!r}")

    hrp, data = bech32.bech32_decode(fee_granter)
    if data is None:
        raise ValueError(f"fee_granter is not a valid bech32 address: {fee_granter!r}")
    if hrp != "allo":
        raise ValueError(f"fee_granter must have the 'allo' bech32 prefix, got {hrp!r}")

    decoded = bech32.convertbits(data, 5, 8, False)
    if decoded is None or len(decoded) not in (20, 32):
        length = 0 if decoded is None else len(decoded)
        raise ValueError(f"fee_granter must decode to 20 or 32 bytes, got {length}: {fee_granter!r}")

    return Address(fee_granter)


def classify_error_message(error_msg: str) -> type[Exception]:
    """Classify a Cosmos/ABCI error log string into a domain exception class."""
    lower = error_msg.lower()
    if "out of gas" in lower:
        return OutOfGasError
    if "account sequence mismatch" in lower:
        return AccountSequenceMismatchError
    if "insufficient fees" in lower:
        return InsufficientFeesError
    return TxError


def exception_from_tx_response(
    resp: TxResponse,
    *,
    fee_granter_hint: str = "",
) -> Optional[Exception]:
    """Convert a non-zero ``TxResponse`` into the matching domain exception."""
    if resp.code == 0:
        return None

    if is_tx_timeout_height(resp.codespace, resp.code):
        return TxExpiredError(
            codespace=resp.codespace,
            code=resp.code,
            message=resp.raw_log,
            tx_hash=resp.txhash,
        )

    error_class = classify_error_message(resp.raw_log)
    if error_class is OutOfGasError:
        gas_wanted = getattr(resp, "gas_wanted", None)
        gas_used = getattr(resp, "gas_used", None)
        return OutOfGasError(
            f"Transaction ran out of gas: {resp.raw_log}",
            gas_wanted=int(gas_wanted) if gas_wanted else None,
            gas_used=int(gas_used) if gas_used else None,
        )
    if error_class is AccountSequenceMismatchError:
        return AccountSequenceMismatchError(f"Sequence mismatch: {resp.raw_log}")
    if error_class is InsufficientFeesError:
        return InsufficientFeesError(f"insufficient fees{fee_granter_hint}: {resp.raw_log}")

    return TxError(
        codespace=resp.codespace,
        code=resp.code,
        message=resp.raw_log,
        tx_hash=resp.txhash,
    )


def exception_from_simulation_error(
    error: GRPCError,
    *,
    fee_granter_hint: str = "",
) -> Exception:
    """Convert a Simulate gRPC failure into a domain exception."""
    if error.status in SIMULATION_TRANSPORT_STATUSES:
        return SimulationUnavailableError(
            f"Simulation unavailable ({error.status.name}): {error.message or error}"
        )

    error_msg = error.message or str(error)
    error_class = classify_error_message(error_msg)
    if error_class is OutOfGasError:
        return OutOfGasError(f"Simulation ran out of gas: {error_msg}")
    if error_class is AccountSequenceMismatchError:
        return AccountSequenceMismatchError(f"Sequence mismatch during simulation: {error_msg}")
    if error_class is InsufficientFeesError:
        return InsufficientFeesError(f"Insufficient fees during simulation{fee_granter_hint}: {error_msg}")

    parsed = parse_abci_codespace_code(error_msg)
    if parsed is not None:
        codespace, code = parsed
        if is_tx_timeout_height(codespace, code):
            return TxExpiredError(codespace=codespace, code=code, message=error_msg, tx_hash=None)
        return TxError(codespace=codespace, code=code, message=error_msg, tx_hash=None)

    return TxError(
        codespace="simulation",
        code=error.status.value,
        message=error_msg,
        tx_hash=None,
    )
