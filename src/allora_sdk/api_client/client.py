"""Forge HTTP client — API Gateway (topics, inferences, historical inferences)."""

from __future__ import annotations

import asyncio
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import (
    Dict,
    List,
    Mapping,
    Optional,
    Protocol,
    Type,
    TypeVar,
    Union,
    runtime_checkable,
)
from urllib.parse import urlencode, urljoin

import aiohttp
from pydantic import BaseModel, ValidationError

from .backoff import Backoff, BackoffFetcher
from .errors import (
    APIError,
    AlloraAPIError,
    InsufficientBalanceError,
    RateLimitError,
    TopicNotFoundError,
)
from .models import (
    HistoricalInferencesPage,
    Network,
    NetworkInference,
    Topic,
    TopicsResponse,
)

DefaultAPIBaseURL = "https://api.developer.allora.network"

FORGE_API_KEY_PREFIX = "forge_sk_"
MAX_API_RESPONSE_BYTES = 32 << 20  # 32 MiB

_T = TypeVar("_T", bound=BaseModel)


class _EmptyBody:
    """Sentinel: HTTP 200 with a zero-byte body (not JSON null)."""


_EMPTY_BODY = _EmptyBody()


def _transport_message(exc: BaseException) -> str:
    """Stable transport-error message for DefaultFetcher and AlloraAPIClient._get."""
    detail = str(exc).strip()
    if not detail:
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            detail = "deadline exceeded"
        else:
            detail = type(exc).__name__
    return f"transport error ({type(exc).__name__}): {detail}"


def _require_topic_id(topic_id: object) -> int:
    if not isinstance(topic_id, int) or isinstance(topic_id, bool) or topic_id < 0:
        raise ValueError(f"topic_id must be a non-negative int, got {topic_id!r}")
    return topic_id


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


def _header(headers: Mapping[str, str], name: str) -> Optional[str]:
    """Case-insensitive header lookup."""
    wanted = name.lower()
    return next((v for k, v in headers.items() if k.lower() == wanted), None)


@dataclass
class _ErrorBody:
    """Fields of a gateway error body ``{"error", "code", "retry_after"}``."""

    message: str = ""
    code: Optional[str] = None
    retry_after: object = None


def _parse_error_body(body: Union[bytes, bytearray]) -> _ErrorBody:
    """Decode a gateway error body; any missing or malformed field is left empty."""
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _ErrorBody()
    if not isinstance(parsed, dict):
        return _ErrorBody()
    err, code = parsed.get("error"), parsed.get("code")
    return _ErrorBody(
        message="" if err is None else err if isinstance(err, str) else str(err),
        code=code if isinstance(code, str) and code else None,
        retry_after=parsed.get("retry_after"),
    )


# 404 codes that mean "topic not found"; absent/other codes stay plain APIError.
_TOPIC_NOT_FOUND_CODES = frozenset({"topic_not_found"})


def _status_error(
    result: HTTPResult, body_text: str, topic_id: Optional[int]
) -> APIError:
    """Map a non-200 gateway response to the shared SDK error type.

    404 means "topic not found" only on topic-scoped routes (``topic_id`` set)
    and only when the body's ``code`` is ``"topic_not_found"``.
    """
    err = _parse_error_body(result.body)
    if result.status == 402:
        return InsufficientBalanceError(
            message=err.message, body=body_text, code=err.code
        )
    if (
        result.status == 404
        and topic_id is not None
        and err.code in _TOPIC_NOT_FOUND_CODES
    ):
        return TopicNotFoundError(
            topic_id, message=err.message, body=body_text, code=err.code
        )
    if result.status == 429:
        retry_after = _parse_retry_after(_header(result.headers, "Retry-After"))
        if retry_after is None:
            retry_after = _parse_retry_after(err.retry_after, allow_http_date=False)
        return RateLimitError(
            retry_after=retry_after,
            message=err.message,
            body=body_text,
            code=err.code,
        )
    return APIError(
        status_code=result.status, message=err.message, body=body_text, code=err.code
    )


def _parse_model(model: Type[_T], data: object, *, what: str) -> _T:
    if isinstance(data, _EmptyBody):
        raise APIError(status_code=200, message=f"empty {what} body")
    try:
        # JSON null → defaults (Go json.Unmarshal into a struct); 0-byte ≠ null.
        return model.model_validate({} if data is None else data)
    except ValidationError as exc:
        raise APIError(
            status_code=200,
            message=f"invalid {what}: {exc}",
        ) from exc


@dataclass
class HTTPResult:
    status: int
    body: Union[bytes, bytearray]
    headers: Mapping[str, str]


@runtime_checkable
class Fetcher(Protocol):
    async def fetch(
        self, method: str, url: str, headers: Dict[str, str]
    ) -> HTTPResult: ...

    async def aclose(self) -> None: ...


class DefaultFetcher:
    """aiohttp-backed fetcher (one ClientSession per request)."""

    def __init__(self, timeout: float = 30.0) -> None:
        self.timeout = timeout

    async def fetch(
        self, method: str, url: str, headers: Dict[str, str]
    ) -> HTTPResult:
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(method, url, headers=headers) as response:
                    content_length = response.headers.get("Content-Length")
                    if content_length is not None:
                        try:
                            if int(content_length) > MAX_API_RESPONSE_BYTES:
                                raise APIError(
                                    status_code=response.status,
                                    message=(
                                        f"response body exceeds "
                                        f"{MAX_API_RESPONSE_BYTES} bytes"
                                    ),
                                )
                        except ValueError:
                            pass

                    body = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        body.extend(chunk)
                        if len(body) > MAX_API_RESPONSE_BYTES:
                            raise APIError(
                                status_code=response.status,
                                message=(
                                    f"response body exceeds "
                                    f"{MAX_API_RESPONSE_BYTES} bytes"
                                ),
                            )
                    return HTTPResult(
                        status=response.status,
                        body=body,
                        headers={k: v for k, v in response.headers.items()},
                    )
        except AlloraAPIError:
            raise
        except (aiohttp.ClientError, TimeoutError, asyncio.TimeoutError) as exc:
            raise APIError(
                status_code=0,
                message=_transport_message(exc),
            ) from exc

    async def aclose(self) -> None:
        return None


class AlloraAPIClient:
    """Async Forge API Gateway client.

    Public surface (aligned with Go):

    - ``get_all_topics()``
    - ``get_topic(topic_id)``
    - ``get_network_inference(topic_id)``
    - ``get_historical_inferences(topic_id, limit=…, cursor=…)``

    Requires a Developer Portal key (``forge_sk_…``). Requests use
    ``Authorization: Bearer {api_key}``.

    Retries are off by default. Pass ``backoff=Backoff.default()`` (or a
    ``Backoff(base_delay, max_delay, jitter)``) to retry transient failures;
    see ``allora_sdk.api_client.backoff``. ``timeout`` then also caps the
    retry budget: no wait is started that would end more than ``timeout``
    seconds after the call began (Go bounds retries by its client timeout).
    """

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = DefaultAPIBaseURL,
        network: Network | str = Network.MAINNET,
        timeout: float = 30.0,
        fetcher: Optional[Fetcher] = None,
        backoff: Optional[Backoff] = None,
    ) -> None:
        if not isinstance(api_key, str):
            raise ValueError("ALLORA_API_KEY is required (forge_sk_…)")
        if any(
            ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F
            for ch in api_key
        ):
            raise ValueError("API key must not contain control characters")
        api_key = api_key.strip()
        if not api_key:
            raise ValueError("ALLORA_API_KEY is required (forge_sk_…)")
        if not api_key.startswith(FORGE_API_KEY_PREFIX):
            raise ValueError(f"API key must start with {FORGE_API_KEY_PREFIX}")

        try:
            network = Network(network)
        except ValueError as exc:
            raise ValueError(
                f"unsupported network {network!r} (want testnet|mainnet|offchain)"
            ) from exc

        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.network = network
        self.timeout = timeout
        self._owns_fetcher = fetcher is None
        self.fetcher: Fetcher = (
            fetcher if fetcher is not None else DefaultFetcher(timeout=timeout)
        )
        if backoff is not None:
            self.fetcher = BackoffFetcher(
                self.fetcher, backoff, total_timeout=timeout
            )

    async def __aenter__(self) -> AlloraAPIClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_fetcher:
            await self.fetcher.aclose()

    async def get_all_topics(self) -> List[Topic]:
        """Fetch all topics from the Forge gateway catalog."""
        data = await self._get(f"{self.network.value}/topics")
        return _parse_model(TopicsResponse, data, what="topic catalog").topics

    async def get_topic(self, topic_id: int) -> Topic:
        """Return one catalog topic by id.

        The gateway has no single-topic route yet, so this scans the catalog.
        """
        topic_id = _require_topic_id(topic_id)
        topics = await self.get_all_topics()
        match = next((t for t in topics if t.id == topic_id), None)
        if match is None:
            raise TopicNotFoundError(topic_id)
        return match

    async def get_network_inference(self, topic_id: int) -> NetworkInference:
        """Fetch the latest network inference for a topic.

        Args:
            topic_id: Topic id.

        Returns:
            The flat gateway inference payload.

        Raises:
            TopicNotFoundError: The gateway answered 404.
            InsufficientBalanceError: The gateway answered 402.
            RateLimitError: The gateway answered 429.
            APIError: Any other failure.
        """
        topic_id = _require_topic_id(topic_id)
        data = await self._get(
            f"{self.network.value}/inference/{topic_id}", topic_id=topic_id
        )
        return _parse_model(NetworkInference, data, what="inference payload")

    async def get_historical_inferences(
        self,
        topic_id: int,
        *,
        limit: Optional[int] = None,
        cursor: Optional[str] = None,
    ) -> HistoricalInferencesPage:
        """Fetch one page of past network inferences for a topic, newest first.

        To read further back, pass the page's ``pagination.next_cursor`` as
        ``cursor`` until it is ``None``. The gateway leaves out the most recent
        inferences and caps how far back it reads.

        Args:
            topic_id: Topic id.
            limit: Rows per page. The gateway uses its default when omitted
                and caps large values.
            cursor: ``pagination.next_cursor`` from the previous page. Omit it
                for the first page.

        Returns:
            One page of rows with metadata and pagination.

        Raises:
            InsufficientBalanceError: The account balance is too low for
                historical access (402).
            TopicNotFoundError: The gateway answered 404.
            RateLimitError: The gateway answered 429.
            APIError: Any other failure.
        """
        topic_id = _require_topic_id(topic_id)
        if limit is not None and (
            not isinstance(limit, int) or isinstance(limit, bool) or limit < 1
        ):
            raise ValueError(f"limit must be a positive int, got {limit!r}")

        query: Dict[str, str] = {}
        if limit is not None:
            query["limit"] = str(limit)
        if cursor is not None:
            if not isinstance(cursor, str):
                raise ValueError(
                    f"cursor must be a non-empty string, got {cursor!r}"
                )
            trimmed_cursor = cursor.strip()
            if not trimmed_cursor:
                raise ValueError(
                    f"cursor must be a non-empty string, got {cursor!r}"
                )
            query["cursor"] = trimmed_cursor

        data = await self._get(
            f"{self.network.value}/historical/inference/{topic_id}",
            query,
            topic_id=topic_id,
        )
        return _parse_model(
            HistoricalInferencesPage, data, what="historical inference page"
        )

    def _url(self, path: str, query: Optional[Dict[str, str]] = None) -> str:
        url = urljoin(self.base_url + "/", path.lstrip("/"))
        if not query:
            return url
        filtered = {k: v for k, v in query.items() if v}
        if not filtered:
            return url
        return f"{url}?{urlencode(filtered)}"

    async def _get(
        self,
        path: str,
        query: Optional[Dict[str, str]] = None,
        *,
        topic_id: Optional[int] = None,
    ) -> object:
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }
        try:
            result = await self.fetcher.fetch("GET", self._url(path, query), headers)
        except AlloraAPIError:
            raise
        except Exception as exc:
            raise APIError(
                status_code=0,
                message=_transport_message(exc),
            ) from exc

        if len(result.body) > MAX_API_RESPONSE_BYTES:
            raise APIError(
                status_code=result.status,
                message=f"response body exceeds {MAX_API_RESPONSE_BYTES} bytes",
            )

        body_text = result.body.decode("utf-8", errors="replace")

        if result.status != 200:
            raise _status_error(result, body_text, topic_id)

        if not result.body:
            return _EMPTY_BODY
        try:
            return json.loads(result.body)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise APIError(
                status_code=result.status,
                message="invalid JSON in successful response",
                body=body_text,
            ) from exc
