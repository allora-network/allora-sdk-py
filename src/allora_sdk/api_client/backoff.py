"""Opt-in retries with exponential backoff for the Forge API client.

Mirrors ``BackoffTransport`` in the Go SDK (``http_backoff.go``):

- Only idempotent methods (GET, HEAD, OPTIONS, TRACE) are retried.
- Retryable statuses are 408, 429 and every 5xx. Transient transport errors
  (connection refused or reset, server disconnect, timeouts) are retried too.
  Everything else, including 401, 402 and 404, is returned at once.
- The wait starts at ``base_delay``, doubles after each retry, is scaled by a
  random factor in ``[max(0, 1 - jitter), 1 + jitter]``, and is then capped at
  ``max_delay``.
- A valid ``Retry-After`` (seconds or HTTP-date, including ``0`` or past
  dates clamped to ``0``) replaces the exponential wait (scaled by the same
  jitter factor) and is not capped by ``max_delay``. When the header is
  missing or unparseable, the body's ``retry_after`` (seconds) is used instead.
- A request is tried at most 5 times. After the last try, the last response
  is returned (or the last error raised), so callers get the same typed error
  as without retries.
- Cancelling the calling task stops retrying at once.
"""

from __future__ import annotations

import asyncio
import errno
import json
import logging
import math
import random as _random
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Awaitable, Callable, Dict, Mapping, Optional, Union

import aiohttp

if TYPE_CHECKING:
    from .client import Fetcher, HTTPResult

logger = logging.getLogger(__name__)

DEFAULT_BASE_DELAY = 1.0
DEFAULT_MAX_DELAY = 30.0
DEFAULT_JITTER = 0.1
MAX_ATTEMPTS = 5

_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
_TRANSIENT_ERRNOS = frozenset({errno.ECONNREFUSED, errno.ECONNRESET, errno.ETIMEDOUT})
_TRANSIENT_TYPES = (
    TimeoutError,
    asyncio.TimeoutError,
    ConnectionRefusedError,
    ConnectionResetError,
    EOFError,
    aiohttp.ServerDisconnectedError,
)


@dataclass(frozen=True)
class Backoff:
    """Retry settings for ``AlloraAPIClient(backoff=...)``.

    Equivalent to Go's ``WithBackoff(baseDelay, maxDelay, jitter)``;
    ``Backoff.default()`` is ``WithDefaultBackoff()``. Delays are in seconds.
    As in Go, a non-positive delay falls back to its default and a negative
    jitter is treated as zero.
    """

    base_delay: float = DEFAULT_BASE_DELAY
    max_delay: float = DEFAULT_MAX_DELAY
    jitter: float = DEFAULT_JITTER

    def __post_init__(self) -> None:
        for name, value in (
            ("base_delay", self.base_delay),
            ("max_delay", self.max_delay),
            ("jitter", self.jitter),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
            ):
                raise ValueError(f"{name} must be a finite number, got {value!r}")

    @classmethod
    def default(cls) -> Backoff:
        """Base 1 s, max 30 s, jitter 0.1 (Go's ``WithDefaultBackoff``)."""
        return cls()


def _is_idempotent(method: str) -> bool:
    return method.upper() in _IDEMPOTENT_METHODS


def _is_retryable_status(status: int) -> bool:
    """408, 429 and every 5xx (Go ``isRetryableStatus``)."""
    return status in (408, 429) or 500 <= status < 600


def _exception_chain(exc: BaseException) -> list[BaseException]:
    """The exception plus its ``__cause__`` / active ``__context__`` ancestors."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        if current.__cause__ is not None:
            current = current.__cause__
        elif not current.__suppress_context__:
            current = current.__context__
        else:
            current = None
    return chain


def _is_transient(exc: BaseException) -> bool:
    """Transient transport failure (Go ``classifyTransportError``/``isTransient``)."""
    chain = _exception_chain(exc)
    if any(isinstance(e, _TRANSIENT_TYPES) for e in chain):
        return True
    return any(isinstance(e, OSError) and e.errno in _TRANSIENT_ERRNOS for e in chain)


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    """Case-insensitive header lookup."""
    wanted = name.lower()
    return next((v for k, v in headers.items() if k.lower() == wanted), None)


def _parse_retry_after(
    value: object,
    *,
    allow_http_date: bool = True,
    now: Optional[datetime] = None,
) -> Optional[float]:
    """Parse ``Retry-After`` (delta-seconds or HTTP-date) or JSON ``retry_after``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
        except (ValueError, OverflowError):
            return None
        if not math.isfinite(seconds) or seconds < 0:
            return None
        return 0.0 if seconds == 0 else seconds
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    # Reject non-ASCII digits (e.g. "١٠", "²") and underscore separators ("1_000").
    if text.isascii() and "_" not in text and text[0] not in "+-":
        try:
            seconds = float(text)
        except (ValueError, OverflowError):
            pass
        else:
            if not math.isfinite(seconds) or seconds < 0:
                return None
            return 0.0 if seconds == 0 else seconds

    if not allow_http_date:
        return None

    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    ref = datetime.now(timezone.utc) if now is None else now
    return max(0.0, (when - ref).total_seconds())


def _body_retry_after(body: Union[bytes, bytearray]) -> Optional[float]:
    """The body's ``retry_after`` in seconds; ``None`` when absent or invalid."""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    return _parse_retry_after(parsed.get("retry_after"), allow_http_date=False)


def _server_delay(result: HTTPResult, now: datetime) -> Optional[float]:
    """``Retry-After`` header, else the body's ``retry_after``; ``None`` when unset/invalid."""
    header = _parse_retry_after(_header(result.headers, "Retry-After"), now=now)
    if header is not None:
        return header
    return _body_retry_after(result.body)


class BackoffFetcher:
    """``Fetcher`` that retries another ``Fetcher`` (Go ``BackoffTransport``).

    ``AlloraAPIClient(backoff=...)`` wraps its fetcher in one of these, so a
    custom fetcher gets retries the same way. It can also wrap a fetcher
    directly.

    ``total_timeout`` (seconds) bounds the whole call (attempts plus waits)
    like Go's ``http.Client.Timeout``: each attempt receives only the remaining
    budget, and waits or retries past the budget are not started.
    ``sleep``, ``random`` and ``clock`` are injectable for tests.
    """

    def __init__(
        self,
        inner: Fetcher,
        backoff: Backoff = Backoff(),
        *,
        total_timeout: Optional[float] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        random: Callable[[], float] = _random.random,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if total_timeout is not None and (
            isinstance(total_timeout, bool)
            or not isinstance(total_timeout, (int, float))
            or not math.isfinite(total_timeout)
            or total_timeout < 0
        ):
            raise ValueError(
                f"total_timeout must be a finite non-negative number, got {total_timeout!r}"
            )
        self.inner = inner
        self.backoff = backoff
        self.total_timeout = total_timeout
        self._sleep = sleep
        self._random = random
        self._clock = clock

    async def aclose(self) -> None:
        await self.inner.aclose()

    async def fetch(
        self, method: str, url: str, headers: Dict[str, str]
    ) -> HTTPResult:
        base_delay = self.backoff.base_delay
        if base_delay <= 0:
            base_delay = DEFAULT_BASE_DELAY
        max_delay = self.backoff.max_delay
        if max_delay <= 0:
            max_delay = DEFAULT_MAX_DELAY
        jitter = max(0.0, self.backoff.jitter)
        deadline = (
            None if self.total_timeout is None else self._clock() + self.total_timeout
        )

        next_delay = base_delay
        attempt = 0
        result: Optional[HTTPResult] = None
        error: Optional[Exception] = None
        while True:
            remaining: Optional[float] = None
            if deadline is not None:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    if result is not None or error is not None:
                        return self._finish(result, error)
                    raise TimeoutError("deadline exceeded")

            result = None
            error = None
            budget_timed_out = False
            if deadline is not None:
                assert remaining is not None
                attempt_task = asyncio.ensure_future(
                    self.inner.fetch(method, url, headers)
                )
                try:
                    result = await asyncio.wait_for(attempt_task, timeout=remaining)
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    budget_timed_out = attempt_task.cancelled()
                    error = exc
                except Exception as exc:
                    error = exc
            else:
                try:
                    result = await self.inner.fetch(method, url, headers)
                except Exception as exc:
                    error = exc

            if result is not None and not _is_retryable_status(result.status):
                return result

            if deadline is not None and (
                budget_timed_out or self._clock() >= deadline
            ):
                return self._finish(result, error)

            server_delay: Optional[float] = None
            if error is not None:
                should_retry = _is_transient(error)
            else:
                assert result is not None
                should_retry = True
                server_delay = _server_delay(result, datetime.now(timezone.utc))
            if not _is_idempotent(method):
                should_retry = False

            if not should_retry or attempt + 1 >= MAX_ATTEMPTS:
                return self._finish(result, error)

            delay = server_delay if server_delay is not None else next_delay
            if jitter > 0:
                delay *= max(0.0, 1 + (self._random() * 2 - 1) * jitter)
            if server_delay is None and delay > max_delay:
                delay = max_delay

            if deadline is not None and self._clock() + delay >= deadline:
                return self._finish(result, error)

            logger.warning(
                "retrying HTTP request method=%s url=%s attempt=%d backoff=%.3fs",
                method,
                url,
                attempt + 1,
                delay,
            )
            await self._sleep(delay)

            if deadline is not None and self._clock() >= deadline:
                return self._finish(result, error)

            next_delay = min(next_delay * 2, max_delay)
            attempt += 1

    @staticmethod
    def _finish(result: Optional[HTTPResult], error: Optional[Exception]) -> HTTPResult:
        """Return the last response, or raise the last error."""
        if result is not None:
            return result
        assert error is not None
        raise error
