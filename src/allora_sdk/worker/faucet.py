"""
Client for the Allora Forge testnet faucet.

The faucet lives in the Forge API under ``/api/v1/faucet``. Every route needs an
authenticated Forge user, so requests carry the same ``forge_sk_…`` Developer
Portal key that ``AlloraAPIClient`` uses, as ``Authorization: Bearer <key>``.

A ``POST /api/v1/faucet/requests`` that is accepted returns 202: the payout is
queued, and a dispenser sends queued payouts in batches (every ~15 s by
default). Quotas are counted per user, per address and per client network over a
rolling window (24 h by default); a spent quota returns 429.

The calls here are synchronous (``requests``); the worker runs them in a thread.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

import requests

from allora_sdk.api_client import FORGE_API_KEY_PREFIX as FORGE_API_KEY_PREFIX
from allora_sdk.rpc_client.config import validate_forge_url

logger = logging.getLogger("allora_sdk")

FORGE_FAUCET_PAGE_URL = "https://forge.allora.network/faucet"
DEVELOPER_PORTAL_URL = "https://developer.allora.network"
FAUCET_HTTP_TIMEOUT_SECS = 15.0
MAX_RETRY_AFTER_SECS = 24 * 60 * 60


class FaucetOutcome(Enum):
    """What one call to the worker's funding step did."""

    SKIPPED = "skipped"
    """Nothing was requested: not testnet, no Forge URL, balance high enough, or waiting out a cooldown."""
    FUNDED = "funded"
    """The request was accepted and the payout reached the wallet."""
    PENDING = "pending"
    """The request was accepted (202). From the worker: the payout had not landed when polling stopped."""
    NO_API_KEY = "no_api_key"
    """No ``forge_sk_`` key is configured, so no request was sent."""
    INVALID_API_KEY = "invalid_api_key"
    """The key was refused (401), or is not a ``forge_sk_`` key."""
    QUOTA_EXHAUSTED = "quota_exhausted"
    """The faucet answered 429: this user, address or network has used its allowance."""
    DISABLED = "disabled"
    """The faucet routes are not enabled at this Forge URL (404)."""
    UNAVAILABLE = "unavailable"
    """The faucet could not take the request: timeout (408), wallet below its reserve (503), another 5xx, or a network error."""
    REJECTED = "rejected"
    """The faucet refused the request itself (another 4xx, e.g. an invalid address)."""


@dataclass(frozen=True)
class FaucetResponse:
    """The faucet's answer to one ``POST /api/v1/faucet/requests``."""

    outcome: FaucetOutcome
    status_code: Optional[int]
    message: str
    request_id: Optional[str] = None
    next_available_at: Optional[datetime] = None
    retry_after_secs: Optional[float] = None


@dataclass(frozen=True)
class FaucetRequestRecord:
    """One row of ``GET /api/v1/faucet/requests`` (the caller's own history)."""

    id: str
    address: str
    status: str
    tx_hash: Optional[str]
    error: Optional[str]

    @classmethod
    def from_json(cls, raw: dict[str, Any]) -> "FaucetRequestRecord":
        return cls(
            id=str(raw.get("id", "")),
            address=str(raw.get("address", "")),
            status=str(raw.get("status", "")),
            tx_hash=raw.get("tx_hash"),
            error=raw.get("error"),
        )


class ForgeFaucet:
    """
    Minimal client for the Forge faucet routes.

    Args:
        base_url: Forge base URL, e.g. ``https://forge.allora.network``. The
            ``/api/v1/faucet/...`` paths are appended to it.
        api_key: A ``forge_sk_…`` Developer Portal key.
        timeout_secs: Per-request HTTP timeout.
    """

    def __init__(self, base_url: str, api_key: str, timeout_secs: float = FAUCET_HTTP_TIMEOUT_SECS) -> None:
        if not base_url:
            raise ValueError("base_url is required")
        if not api_key:
            raise ValueError("api_key is required")
        if not is_valid_api_key_chars(api_key):
            raise ValueError("api_key contains invalid whitespace, control, or non-ASCII characters")
        self.base_url = validate_forge_url(base_url)
        self._api_key = api_key
        self.timeout_secs = timeout_secs

    @property
    def requests_url(self) -> str:
        return f"{self.base_url}/api/v1/faucet/requests"

    @property
    def status_url(self) -> str:
        return f"{self.base_url}/api/v1/faucet/status"

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}", "Accept": "application/json"}

    def request_funds(self, address: str) -> FaucetResponse:
        """Queue a payout to ``address`` and classify the faucet's answer. Never raises for HTTP or network errors."""
        try:
            resp = requests.post(
                self.requests_url,
                json={"address": address},
                headers=self._headers(),
                timeout=self.timeout_secs,
            )
        except requests.RequestException as err:
            return FaucetResponse(
                FaucetOutcome.UNAVAILABLE,
                None,
                f"could not reach the faucet: {_sanitize_request_error(err, self._api_key)}",
            )
        return _classify(resp)

    def next_available_at(self) -> Optional[datetime]:
        """When the caller's next request is allowed, from ``GET /api/v1/faucet/status``; None if unknown."""
        body = self._get_json(self.status_url)
        if not isinstance(body, dict):
            return None
        return _parse_time(body.get("next_available_at"))

    def find_request(self, request_id: str) -> Optional[FaucetRequestRecord]:
        """Look up one of the caller's requests in ``GET /api/v1/faucet/requests``; None if not found."""
        body = self._get_json(self.requests_url)
        if not isinstance(body, list):
            return None
        records = [ FaucetRequestRecord.from_json(r) for r in body if isinstance(r, dict) ]
        return next((r for r in records if r.id == request_id), None)

    def _get_json(self, url: str) -> Any:
        """GET a faucet route; None on any failure (these lookups only enrich log messages)."""
        try:
            resp = requests.get(url, headers=self._headers(), timeout=self.timeout_secs)
        except requests.RequestException:
            return None
        if resp.status_code != 200:
            return None
        try:
            return resp.json()
        except ValueError:
            return None


def _classify(resp: requests.Response) -> FaucetResponse:
    """Map a faucet HTTP response to a FaucetResponse."""
    status = resp.status_code
    body = _json_or_none(resp)
    message = _error_message(body) or (resp.text or "").strip()[:300] or f"HTTP {status}"

    if status == 202:
        request_id = body.get("id") if isinstance(body, dict) else None
        return FaucetResponse(FaucetOutcome.PENDING, status, "queued", request_id=request_id)
    if status == 401:
        return FaucetResponse(FaucetOutcome.INVALID_API_KEY, status, message)
    if status == 404:
        return FaucetResponse(FaucetOutcome.DISABLED, status, message)
    if status == 429:
        return FaucetResponse(
            FaucetOutcome.QUOTA_EXHAUSTED,
            status,
            message,
            next_available_at=_details_next_available_at(body),
            retry_after_secs=_retry_after_secs(resp),
        )
    if status == 408 or status >= 500:
        return FaucetResponse(FaucetOutcome.UNAVAILABLE, status, message)
    return FaucetResponse(FaucetOutcome.REJECTED, status, message)


def _json_or_none(resp: requests.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return None


def _error_message(body: Any) -> Optional[str]:
    if not isinstance(body, dict):
        return None
    err = body.get("error")
    return str(err) if err else None


def _details_next_available_at(body: Any) -> Optional[datetime]:
    """Forge adds ``details.next_available_at`` to a 429 outside production; production strips details."""
    if not isinstance(body, dict):
        return None
    details = body.get("details")
    if not isinstance(details, dict):
        return None
    return _parse_time(details.get("next_available_at"))


def faucet_page_url(base_url: Optional[str] = None) -> str:
    """Manual funding page URL derived from ``base_url``, falling back to production Forge."""
    cleaned = (base_url or "").strip().rstrip("/")
    return f"{cleaned}/faucet" if cleaned else FORGE_FAUCET_PAGE_URL


def _retry_after_secs(resp: requests.Response) -> Optional[float]:
    """Retry-After in seconds, as sent by Forge's per-route rate limiter."""
    raw = resp.headers.get("Retry-After") if resp.headers else None
    if not raw:
        return None
    try:
        secs = float(raw)
    except ValueError:
        return None
    if not math.isfinite(secs):
        return None
    return min(float(MAX_RETRY_AFTER_SECS), max(0.0, secs))


_RFC3339_RE = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})[Tt ](?P<time>\d{2}:\d{2}:\d{2})"
    r"(?:\.(?P<frac>\d+))?"
    r"(?P<tz>[Zz]|[+-]\d{2}:?\d{2})?$"
)


def _parse_time(raw: Any) -> Optional[datetime]:
    """Parse an RFC3339 / RFC3339Nano timestamp into a tz-aware datetime (Python 3.10+ safe)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    match = _RFC3339_RE.match(raw.strip())
    if not match:
        return None

    frac = match.group("frac")
    frac_str = f".{(frac + '000000')[:6]}" if frac else ""

    tz = match.group("tz")
    if tz is None or tz.upper() == "Z":
        tz_str = "+00:00"
    elif ":" not in tz:
        tz_str = f"{tz[:3]}:{tz[3:]}"
    else:
        tz_str = tz

    normalized = f"{match.group('date')}T{match.group('time')}{frac_str}{tz_str}"
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

_BEARER_RE = re.compile(r"(?i)bearer\s+\S+")


def is_valid_api_key_chars(api_key: str) -> bool:
    """Return True when ``api_key`` is non-empty ASCII without whitespace or control characters."""
    return bool(api_key) and api_key.isascii() and not any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in api_key
    )


def _sanitize_request_error(err: requests.RequestException, api_key: str) -> str:
    """Strip secrets from requests exceptions (e.g. InvalidHeader echoing Authorization)."""
    if isinstance(err, requests.exceptions.InvalidHeader):
        return "invalid request header"
    msg = str(err)
    if api_key:
        msg = msg.replace(api_key, "[REDACTED]")
    return _BEARER_RE.sub("Bearer [REDACTED]", msg)
