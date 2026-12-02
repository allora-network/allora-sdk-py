"""Forge API client errors.

Gateway HTTP status mapping (shared with the Go and TypeScript SDKs):

- 402 → ``InsufficientBalanceError``
- 404 on a topic-scoped route → ``TopicNotFoundError``, unless the body's
  ``code`` is ``network_not_enabled``
- 429 → ``RateLimitError`` (``retry_after`` from the ``Retry-After`` header)
- any other non-2xx (including 401, and a 404 from ``/topics``) → ``APIError``

Every error subclasses ``APIError`` and therefore ``AlloraAPIError``.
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
    ) -> None:
        self.status_code = status_code
        self.message = message
        self.body = body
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
        topic_id: int,
        message: str = "",
        body: str = "",
    ) -> None:
        self.topic_id = topic_id
        super().__init__(
            status_code=404,
            message=message or f"topic not found: topic_id={topic_id}",
            body=body,
        )


class InsufficientBalanceError(APIError):
    """Gateway HTTP 402: the account balance is too low for this request."""

    def __init__(self, message: str = "", body: str = "") -> None:
        super().__init__(status_code=402, message=message, body=body)


class RateLimitError(APIError):
    """Gateway HTTP 429: too many requests.

    ``retry_after`` is the ``Retry-After`` header in seconds, or ``None`` when
    the header is absent or not a number of seconds.
    """

    def __init__(
        self,
        retry_after: Optional[float] = None,
        message: str = "",
        body: str = "",
    ) -> None:
        self.retry_after = retry_after
        super().__init__(status_code=429, message=message, body=body)
