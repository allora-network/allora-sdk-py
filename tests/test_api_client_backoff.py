"""Unit tests for opt-in API client retries (``BackoffFetcher``)."""

from __future__ import annotations

import asyncio
import errno
import json
import socket
import ssl
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Dict, List, Optional, Union

import aiohttp
from aiohttp.client_reqrep import ConnectionKey
import pytest

from allora_sdk.api_client import (
    APIError,
    AlloraAPIClient,
    Backoff,
    BackoffFetcher,
    HTTPResult,
    InsufficientBalanceError,
    Network,
    RateLimitError,
    TopicNotFoundError,
)
from allora_sdk.api_client.backoff import MAX_ATTEMPTS

Step = Union[HTTPResult, Exception]
URL = "http://gateway.example/testnet/inference/72"


def response(
    status: int,
    body: Optional[dict] = None,
    headers: Optional[Dict[str, str]] = None,
) -> HTTPResult:
    return HTTPResult(
        status=status,
        body=json.dumps(body if body is not None else {}).encode(),
        headers=headers or {},
    )


class ScriptedFetcher:
    """Returns (or raises) each step in order; repeats the last step."""

    def __init__(self, *steps: Step) -> None:
        self.steps = list(steps)
        self.calls = 0
        self.closed = False

    async def fetch(
        self, method: str, url: str, headers: Dict[str, str]
    ) -> HTTPResult:
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        if isinstance(step, Exception):
            raise step
        return step

    async def aclose(self) -> None:
        self.closed = True


class FakeSleep:
    def __init__(self) -> None:
        self.delays: List[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def make_fetcher(
    inner: ScriptedFetcher,
    backoff: Backoff = Backoff(base_delay=1.0, max_delay=30.0, jitter=0.0),
    *,
    rand: float = 0.5,
    total_timeout: Optional[float] = None,
) -> tuple[BackoffFetcher, FakeSleep]:
    sleep = FakeSleep()
    fetcher = BackoffFetcher(
        inner,
        backoff,
        total_timeout=total_timeout,
        sleep=sleep,
        random=lambda: rand,
        clock=lambda: 0.0,
    )
    return fetcher, sleep


def test_backoff_defaults_match_go():
    assert Backoff.default() == Backoff(base_delay=1.0, max_delay=30.0, jitter=0.1)
    assert MAX_ATTEMPTS == 5


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), True]
)
def test_backoff_rejects_non_finite_config(bad):
    with pytest.raises(ValueError, match="base_delay"):
        Backoff(base_delay=bad)
    with pytest.raises(ValueError, match="max_delay"):
        Backoff(max_delay=bad)
    with pytest.raises(ValueError, match="jitter"):
        Backoff(jitter=bad)
    with pytest.raises(ValueError, match="total_timeout"):
        BackoffFetcher(ScriptedFetcher(response(200)), total_timeout=bad)
    with pytest.raises(ValueError, match="timeout"):
        AlloraAPIClient("forge_sk_test", timeout=bad, backoff=Backoff.default())


def test_total_timeout_rejects_negative():
    with pytest.raises(ValueError, match="total_timeout"):
        BackoffFetcher(ScriptedFetcher(response(200)), total_timeout=-0.5)
    with pytest.raises(ValueError, match="timeout"):
        AlloraAPIClient("forge_sk_test", timeout=-1.0, backoff=Backoff.default())


@pytest.mark.asyncio
async def test_delay_doubles_and_caps_at_max():
    inner = ScriptedFetcher(*[response(500)] * 4, response(200))
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=1.0, max_delay=5.0, jitter=0.0)
    )
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 200
    assert inner.calls == 5
    assert sleep.delays == [1.0, 2.0, 4.0, 5.0]


@pytest.mark.asyncio
async def test_non_positive_settings_fall_back_to_defaults():
    inner = ScriptedFetcher(response(500), response(500), response(200))
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=0, max_delay=-1, jitter=-0.5)
    )
    await fetcher.fetch("GET", URL, {})
    assert sleep.delays == [1.0, 2.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rand", "expected"),
    [(0.0, 0.9), (0.5, 1.0), (1.0, 1.1)],
)
async def test_jitter_bounds(rand, expected):
    inner = ScriptedFetcher(response(503), response(200))
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=1.0, max_delay=30.0, jitter=0.1), rand=rand
    )
    await fetcher.fetch("GET", URL, {})
    assert sleep.delays == [pytest.approx(expected)]


@pytest.mark.asyncio
async def test_jitter_never_negative_and_capped_by_max():
    inner = ScriptedFetcher(response(503), response(200))
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=1.0, max_delay=30.0, jitter=2.0), rand=0.0
    )
    await fetcher.fetch("GET", URL, {})
    assert sleep.delays == [0.0]

    inner = ScriptedFetcher(response(503), response(200))
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=10.0, max_delay=10.0, jitter=0.1), rand=1.0
    )
    await fetcher.fetch("GET", URL, {})
    assert sleep.delays == [10.0]


@pytest.mark.asyncio
async def test_retry_after_header_overrides_and_may_exceed_max():
    inner = ScriptedFetcher(
        response(429, headers={"Retry-After": "45"}), response(200)
    )
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=1.0, max_delay=30.0, jitter=0.1), rand=1.0
    )
    await fetcher.fetch("GET", URL, {})
    assert sleep.delays == [pytest.approx(49.5)]


@pytest.mark.asyncio
async def test_retry_after_http_date():
    when = datetime.now(timezone.utc) + timedelta(seconds=120)
    inner = ScriptedFetcher(
        response(503, headers={"Retry-After": format_datetime(when, usegmt=True)}),
        response(200),
    )
    fetcher, sleep = make_fetcher(inner)
    await fetcher.fetch("GET", URL, {})
    assert 100 < sleep.delays[0] <= 120


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        ({}, {"retry_after": 12}, 12.0),
        ({}, {"retry_after": 2.5}, 2.5),
        ({"Retry-After": "7"}, {"retry_after": 12}, 7.0),
        ({"Retry-After": "0"}, {"retry_after": 12}, 0.0),
        ({"Retry-After": "Wed, 21 Oct 2020 07:28:00 GMT"}, {"retry_after": 12}, 0.0),
        ({"Retry-After": "soon"}, {"retry_after": 12}, 12.0),
        ({"Retry-After": "0"}, {}, 0.0),
        ({}, {"retry_after": 0}, 0.0),
        ({}, {"retry_after": -4}, 1.0),
        ({}, {"retry_after": True}, 1.0),
        ({}, {"retry_after": "12"}, 12.0),
        ({"Retry-After": "9" * 400}, {}, 1.0),
        ({"Retry-After": "١٠"}, {}, 1.0),
        ({"Retry-After": "²"}, {}, 1.0),
    ],
)
async def test_retry_after_body_fallback(headers, body, expected):
    inner = ScriptedFetcher(response(429, body, headers), response(200))
    fetcher, sleep = make_fetcher(inner)
    await fetcher.fetch("GET", URL, {})
    assert sleep.delays == [expected]


@pytest.mark.asyncio
async def test_retry_after_huge_json_int_falls_back_to_backoff():
    raw_body = ('{"error": "slow down", "retry_after": ' + ("9" * 400) + "}").encode()
    inner = ScriptedFetcher(
        HTTPResult(status=429, body=raw_body, headers={}),
        response(200),
    )
    fetcher, sleep = make_fetcher(inner)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 200
    assert sleep.delays == [1.0]


@pytest.mark.asyncio
async def test_retry_after_zero_bounded_by_max_attempts():
    inner = ScriptedFetcher(response(429, headers={"Retry-After": "0"}))
    fetcher, sleep = make_fetcher(inner)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 429
    assert inner.calls == MAX_ATTEMPTS
    assert sleep.delays == [0.0] * (MAX_ATTEMPTS - 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400, 401, 402, 403, 404, 600, 700])
async def test_non_retryable_status_returns_at_once(status):
    inner = ScriptedFetcher(response(status), response(200))
    fetcher, sleep = make_fetcher(inner)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == status
    assert inner.calls == 1
    assert sleep.delays == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 599])
async def test_retryable_statuses(status):
    inner = ScriptedFetcher(response(status), response(200))
    fetcher, _ = make_fetcher(inner)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 200
    assert inner.calls == 2


@pytest.mark.asyncio
async def test_non_idempotent_method_not_retried():
    inner = ScriptedFetcher(response(503), response(200))
    fetcher, sleep = make_fetcher(inner)
    result = await fetcher.fetch("POST", URL, {})
    assert result.status == 503
    assert inner.calls == 1
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_max_attempts_returns_last_response():
    inner = ScriptedFetcher(response(503))
    fetcher, sleep = make_fetcher(inner)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 503
    assert inner.calls == MAX_ATTEMPTS
    assert len(sleep.delays) == MAX_ATTEMPTS - 1


_CONN_KEY = ConnectionKey("gateway.example", 443, True, True, None, None, None)


def _wrapped(cause: BaseException) -> APIError:
    """What DefaultFetcher raises for a transport failure."""
    try:
        raise cause
    except BaseException as exc:
        try:
            raise APIError(status_code=0, message="transport error") from exc
        except APIError as api_error:
            return api_error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _wrapped(aiohttp.ServerDisconnectedError()),
        _wrapped(aiohttp.ServerTimeoutError("read timeout")),
        _wrapped(asyncio.TimeoutError()),
        _wrapped(aiohttp.ClientOSError(errno.ECONNRESET, "Connection reset by peer")),
        _wrapped(
            aiohttp.ClientConnectorError(
                _CONN_KEY, OSError(errno.ECONNREFUSED, "Connection refused")
            )
        ),
        _wrapped(
            aiohttp.ClientConnectorError(
                _CONN_KEY, OSError(errno.ETIMEDOUT, "Connection timed out")
            )
        ),
        ConnectionRefusedError(),
        ConnectionResetError(),
        EOFError(),
    ],
)
async def test_transient_transport_errors_are_retried(error):
    inner = ScriptedFetcher(error, response(200))
    fetcher, sleep = make_fetcher(inner)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 200
    assert inner.calls == 2
    assert sleep.delays == [1.0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        APIError(status_code=200, message="response body exceeds limit"),
        _wrapped(aiohttp.InvalidURL("not a url")),
        _wrapped(
            aiohttp.ClientConnectorDNSError(
                _CONN_KEY, socket.gaierror(socket.EAI_NONAME, "unknown host")
            )
        ),
        _wrapped(
            aiohttp.ClientConnectorSSLError(
                _CONN_KEY, ssl.SSLError("certificate verify failed")
            )
        ),
        _wrapped(ssl.SSLError("handshake failure")),
        ValueError("bad"),
    ],
)
async def test_other_errors_are_not_retried(error):
    inner = ScriptedFetcher(error, response(200))
    fetcher, sleep = make_fetcher(inner)
    with pytest.raises(type(error)) as exc_info:
        await fetcher.fetch("GET", URL, {})
    assert exc_info.value is error
    assert inner.calls == 1
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_suppressed_context_prevents_retry_on_fatal_error():
    class FatalError(Exception):
        pass

    try:
        try:
            raise TimeoutError("transient")
        except TimeoutError:
            raise FatalError("permanent") from None
    except FatalError as exc:
        fatal = exc

    inner = ScriptedFetcher(fatal, response(200))
    fetcher, sleep = make_fetcher(inner)
    with pytest.raises(FatalError):
        await fetcher.fetch("GET", URL, {})
    assert inner.calls == 1
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_implicit_context_without_suppress_is_retried_and_uses_id():
    class WeirdEqError(Exception):
        def __eq__(self, other: object) -> bool:
            raise AssertionError("__eq__ must not be called")

    try:
        try:
            raise TimeoutError("transient")
        except TimeoutError:
            raise WeirdEqError("wrapped")
    except WeirdEqError as exc:
        wrapped = exc

    inner = ScriptedFetcher(wrapped, response(200))
    fetcher, sleep = make_fetcher(inner)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 200
    assert inner.calls == 2
    assert sleep.delays == [1.0]


@pytest.mark.asyncio
async def test_transport_error_on_last_attempt_is_raised():
    error = ConnectionResetError()
    inner = ScriptedFetcher(error)
    fetcher, sleep = make_fetcher(inner)
    with pytest.raises(ConnectionResetError):
        await fetcher.fetch("GET", URL, {})
    assert inner.calls == MAX_ATTEMPTS
    assert len(sleep.delays) == MAX_ATTEMPTS - 1


@pytest.mark.asyncio
async def test_base_delay_above_max_delay_caps_first_retry():
    inner = ScriptedFetcher(response(503), response(503), response(200))
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=10.0, max_delay=2.0, jitter=0.0)
    )
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 200
    assert inner.calls == 3
    assert sleep.delays == [2.0, 2.0]


@pytest.mark.asyncio
async def test_backoff_counter_advances_after_server_delay():
    inner = ScriptedFetcher(
        response(429, headers={"Retry-After": "5"}),
        response(503),
        response(503),
        response(200),
    )
    fetcher, sleep = make_fetcher(
        inner, Backoff(base_delay=1.0, max_delay=10.0, jitter=0.0)
    )
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 200
    assert inner.calls == 4
    assert sleep.delays == [5.0, 2.0, 4.0]


@pytest.mark.asyncio
@pytest.mark.parametrize("total_timeout", [None, 30.0])
async def test_cancellation_mid_inner_fetch_stops_retrying(total_timeout):
    started = asyncio.Event()
    calls = 0

    class SlowFetch:
        async def fetch(
            self, method: str, url: str, headers: Dict[str, str]
        ) -> HTTPResult:
            nonlocal calls
            calls += 1
            started.set()
            await asyncio.sleep(3600)
            return response(200)

        async def aclose(self) -> None:
            return None

    sleep = FakeSleep()
    fetcher = BackoffFetcher(
        SlowFetch(),
        Backoff.default(),
        total_timeout=total_timeout,
        sleep=sleep,
    )
    task = asyncio.create_task(fetcher.fetch("GET", URL, {}))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls == 1
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_cancellation_mid_backoff_stops_retrying():
    inner = ScriptedFetcher(response(503), response(200))
    sleeping = asyncio.Event()

    async def slow_sleep(delay: float) -> None:
        sleeping.set()
        await asyncio.sleep(3600)

    fetcher = BackoffFetcher(inner, Backoff.default(), sleep=slow_sleep)
    task = asyncio.create_task(fetcher.fetch("GET", URL, {}))
    await sleeping.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inner.calls == 1


@pytest.mark.asyncio
async def test_wait_past_total_timeout_is_not_started():
    inner = ScriptedFetcher(
        response(429, {"error": "slow down"}, {"Retry-After": "60"}), response(200)
    )
    fetcher, sleep = make_fetcher(inner, total_timeout=30.0)
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 429
    assert inner.calls == 1
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_total_timeout_bounds_attempts_and_waits_with_advancing_clock():
    now = 0.0
    sleep_delays: List[float] = []

    class SlowFetcher:
        def __init__(self) -> None:
            self.calls = 0

        async def fetch(
            self, method: str, url: str, headers: Dict[str, str]
        ) -> HTTPResult:
            nonlocal now
            self.calls += 1
            now += 1.2
            return response(503)

        async def aclose(self) -> None:
            return None

    async def advancing_sleep(delay: float) -> None:
        nonlocal now
        sleep_delays.append(delay)
        now += delay

    inner = SlowFetcher()
    fetcher = BackoffFetcher(
        inner,
        Backoff(base_delay=0.5, max_delay=5.0, jitter=0.0),
        total_timeout=2.5,
        sleep=advancing_sleep,
        clock=lambda: now,
    )
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 503
    # Call 1 at t=0 -> 1.2s; sleep 0.5s -> t=1.7s; Call 2 -> t=2.9s >= 2.5s -> stop.
    assert inner.calls == 2
    assert sleep_delays == [0.5]


@pytest.mark.asyncio
async def test_total_timeout_cancels_hanging_attempt_without_retry():
    calls = 0

    class HangingFetcher:
        async def fetch(
            self, method: str, url: str, headers: Dict[str, str]
        ) -> HTTPResult:
            nonlocal calls
            calls += 1
            await asyncio.sleep(10.0)
            return response(200)

        async def aclose(self) -> None:
            return None

    client = AlloraAPIClient(
        "forge_sk_test",
        base_url="http://gateway.example",
        network=Network.TESTNET,
        timeout=0.04,
        fetcher=HangingFetcher(),
        backoff=Backoff(base_delay=0.001, max_delay=0.001, jitter=0.0),
    )
    with pytest.raises(APIError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.status_code == 0
    assert "TimeoutError" in exc_info.value.message
    assert calls == 1


@pytest.mark.asyncio
async def test_total_timeout_second_attempt_bounded_by_remaining_budget():
    observed_sleeps: List[float] = []
    calls = 0

    class SlowThenHangFetcher:
        async def fetch(
            self, method: str, url: str, headers: Dict[str, str]
        ) -> HTTPResult:
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.sleep(0.02)
                return response(503)
            await asyncio.sleep(10.0)
            return response(200)

        async def aclose(self) -> None:
            return None

    async def real_sleep(delay: float) -> None:
        observed_sleeps.append(delay)
        await asyncio.sleep(delay)

    fetcher = BackoffFetcher(
        SlowThenHangFetcher(),
        Backoff(base_delay=0.01, max_delay=0.01, jitter=0.0),
        total_timeout=0.06,
        sleep=real_sleep,
    )
    import time

    started = time.monotonic()
    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        await asyncio.wait_for(fetcher.fetch("GET", URL, {}), timeout=0.5)
    elapsed = time.monotonic() - started
    assert calls == 2
    assert observed_sleeps == [0.01]
    assert elapsed < 0.25


@pytest.mark.asyncio
async def test_post_sleep_deadline_expired_returns_last_result():
    now = 0.0

    async def oversleep(delay: float) -> None:
        nonlocal now
        now = 2.0

    inner = ScriptedFetcher(response(503), response(200))
    fetcher = BackoffFetcher(
        inner,
        Backoff(base_delay=0.5, max_delay=5.0, jitter=0.0),
        total_timeout=1.0,
        sleep=oversleep,
        clock=lambda: now,
    )
    result = await fetcher.fetch("GET", URL, {})
    assert result.status == 503
    assert inner.calls == 1


@pytest.mark.asyncio
async def test_zero_total_timeout_fails_before_first_attempt():
    inner = ScriptedFetcher(response(200))
    fetcher, sleep = make_fetcher(inner, total_timeout=0.0)
    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        await fetcher.fetch("GET", URL, {})
    assert inner.calls == 0
    assert sleep.delays == []


@pytest.mark.asyncio
async def test_aclose_closes_inner():
    inner = ScriptedFetcher(response(200))
    fetcher, _ = make_fetcher(inner)
    await fetcher.aclose()
    assert inner.closed


def make_client(inner: ScriptedFetcher, backoff: Optional[Backoff]) -> AlloraAPIClient:
    return AlloraAPIClient(
        "forge_sk_test",
        base_url="http://gateway.example",
        network=Network.TESTNET,
        fetcher=inner,
        backoff=backoff,
    )


@pytest.mark.asyncio
async def test_client_retries_off_by_default():
    inner = ScriptedFetcher(response(503), response(200))
    client = make_client(inner, None)
    assert client.fetcher is inner
    with pytest.raises(APIError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.status_code == 503
    assert inner.calls == 1


@pytest.mark.asyncio
async def test_client_with_backoff_wraps_custom_fetcher():
    inner = ScriptedFetcher(response(503), response(200, {"topic_id": 72}))
    client = make_client(inner, Backoff(base_delay=0.001, max_delay=0.001, jitter=0))
    assert isinstance(client.fetcher, BackoffFetcher)
    assert client.fetcher.total_timeout == client.timeout
    inference = await client.get_network_inference(72)
    assert inference.topic_id == 72
    assert inner.calls == 2
    await client.aclose()
    assert not inner.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final", "expected"),
    [
        (response(401, {"error": "unauthorized"}), APIError),
        (response(402, {"error": "insufficient"}), InsufficientBalanceError),
        (response(404, {"error": "no topic"}), APIError),
        (response(404, {"error": "no topic", "code": "topic_not_found"}), TopicNotFoundError),
        (response(429, {"error": "slow down", "retry_after": 0.001}), RateLimitError),
        (response(503, {"error": "unavailable"}), APIError),
    ],
)
async def test_client_final_error_is_same_typed_error(final, expected):
    inner = ScriptedFetcher(final)
    client = make_client(inner, Backoff(base_delay=0.001, max_delay=0.001, jitter=0))
    with pytest.raises(APIError) as exc_info:
        await client.get_network_inference(72)
    assert type(exc_info.value) is expected
    assert exc_info.value.status_code == final.status
    retryable = final.status in (429, 503)
    assert inner.calls == (MAX_ATTEMPTS if retryable else 1)
