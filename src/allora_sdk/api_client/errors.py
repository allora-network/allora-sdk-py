"""Forge API client errors.

Gateway HTTP status mapping (shared with the Go and TypeScript SDKs):

- 402 → ``InsufficientBalanceError``
- 404 on a topic-scoped route → ``TopicNotFoundError`` when the body's
  ``code`` is ``topic_not_found``; absent or any other ``code`` (for example
  ``network_not_enabled``, ``invalid_network``, ``network_not_supported``,
  ``invalid_topic_id``) stays ``APIError``
- 429 → ``RateLimitError`` (``retry_after`` from the ``Retry-After`` header
  (seconds or HTTP-date), else from the body's ``retry_after``)
- any other non-2xx (including 401, and a 404 from ``/topics``) → ``APIError``

Every error subclasses ``APIError`` and therefore ``AlloraAPIError``.
``APIError.code`` is the gateway's machine-readable error code, or ``None``.
"""

from __future__ import annotations

from typing import Optional


class AlloraAPIError(Exception):
    """Base exception for Forge API client errors."""


class APIError(AlloraAPIError):
    """Non-2xx HTTP response or unusable HTTP payload from the Forge Gateway."""

    def __init__(
        self,
        status_code: int,
        message: str = "",
        body: str = "",
        code: Optional[str] = None,
    ) -> None:
        self.status_code = status_code
        self.message = message
        self.body = body
        self.code = code
        if message:
            super().__init__(f"API error: status={status_code} message={message}")
        elif body:
            snippet = body[:200].replace("\n", " ")
            super().__init__(f"API error: status={status_code} body={snippet}")
        else:
            super().__init__(f"API error: status={status_code}")


class TopicNotFoundError(APIError):
    """The topic does not exist.

    Raised by ``get_topic`` when the id is missing from the catalog, and for a
    gateway HTTP 404 on a topic-scoped route. ``topic_id`` is the id the
    request asked for.
    """

    def __init__(
        self,
        topic_id: Optional[int],
        message: str = "",
        body: str = "",
        code: Optional[str] = None,
    ) -> None:
        self.topic_id = topic_id
        if not message and not body:
            message = (
                f"topic not found: topic_id={topic_id}"
                if topic_id is not None
                else "not found"
            )
        super().__init__(
            status_code=404,
            message=message,
            body=body,
            code=code,
        )


class InsufficientBalanceError(APIError):
    """Gateway HTTP 402: the account balance is too low for this request."""

    def __init__(
        self, message: str = "", body: str = "", code: Optional[str] = None
    ) -> None:
        super().__init__(status_code=402, message=message, body=body, code=code)


class RateLimitError(APIError):
    """Gateway HTTP 429: too many requests.

    ``retry_after`` is the wait in seconds from the ``Retry-After`` header
    (delta-seconds or HTTP-date, with past dates clamped to ``0.0``), or
    from the body's ``retry_after`` when the header is missing or
    unparseable. It is ``None`` when neither gives a valid non-negative delay.
    """

    def __init__(
        self,
        retry_after: Optional[float] = None,
        message: str = "",
        body: str = "",
        code: Optional[str] = None,
    ) -> None:
        self.retry_after = retry_after
        super().__init__(status_code=429, message=message, body=body, code=code)
