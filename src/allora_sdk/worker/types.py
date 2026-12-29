from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Generic, Protocol, TypeVar, Union, runtime_checkable
from allora_sdk.rpc_client.protos.cosmos.base.abci.v1beta1 import TxResponse
from allora_sdk.rpc_client.tx_manager import TxError
from allora_sdk.worker.context import RunContext

RunFnReturnType = TypeVar("RunFnReturnType")
ResultDataType = TypeVar("ResultDataType")
WindowOpenedEvent = TypeVar("WindowOpenedEvent", bound="TSubmissionWindowOpenEventType", covariant=True)
UseCaseReturnType = TypeVar("UseCaseReturnType")

class AlreadySubmittedError(TxError):
    pass

@dataclass
class WorkerResult(Generic[ResultDataType]):
    submission: ResultDataType
    tx_result: TxResponse

class WorkerNotWhitelistedError(Exception):
    pass

@dataclass
class StopQueue:
    pass

class TSubmissionWindowOpenEventType(Protocol):
    nonce: int

TQueueItem = Union["WorkerResult[RunFnReturnType]", Exception, StopQueue]
TRunFn = Union[Callable[[RunContext], RunFnReturnType], Callable[[RunContext], Awaitable[RunFnReturnType]]]

class UseCase(Protocol[WindowOpenedEvent, UseCaseReturnType]):
    def name(self) -> str: ...
    def submission_window_event_type(self) -> type[WindowOpenedEvent]: ...
    async def initialize(self) -> bool: ...
    async def worker_is_whitelisted(self) -> bool: ...
    async def get_unfulfilled_nonces(self) -> set[int]: ...
    async def submit(self, nonce: int, account_seq: int | None) -> Union[WorkerResult[UseCaseReturnType], TxError, Exception]: ...


@runtime_checkable
class SupportsSequentialNonces(Protocol):
    """Optional use case capability: declare how overlapping nonces are submitted."""

    def requires_sequential_nonces(self) -> bool:
        """True when a nonce may only be submitted once every older nonce of
        the topic is closed. The worker then submits the oldest open nonce
        alone and waits for it to close before moving to the next one.
        """
        ...


def use_case_requires_sequential_nonces(use_case: UseCase[Any, Any] | SupportsSequentialNonces) -> bool:
    """
    Resolve a use case's nonce policy.

    Args:
        use_case: The use case, with or without `SupportsSequentialNonces`

    Returns:
        The declared policy, or False when the use case does not declare one
    """
    # Not isinstance: since Python 3.12 it ignores methods served through
    # __getattr__, so a wrapper delegating to a Reputer would lose its policy.
    declared_policy = getattr(use_case, "requires_sequential_nonces", None)
    if declared_policy is None:
        return False
    return declared_policy()


@runtime_checkable
class SupportsAutoStake(Protocol):
    autostake: object | None
    async def handle_rewards_settled(self, event: Any, block_height: int | None = None) -> None: ...


@runtime_checkable
class SupportsInitialStake(Protocol):
    async def maybe_initial_stake(self) -> None: ...
