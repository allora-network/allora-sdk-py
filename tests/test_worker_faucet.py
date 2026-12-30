"""Testnet auto-funding through the Forge faucet.

These drive the real `_maybe_faucet_request` against a stubbed HTTP layer
(`requests.post` / `requests.get` inside `allora_sdk.worker.faucet`) and a
stubbed bank balance query, so the exact request on the wire and the worker's
reaction to each faucet answer are both checked.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
import requests

from allora_sdk.rpc_client.config import DEFAULT_FORGE_URL, AlloraNetworkConfig
from allora_sdk.worker.faucet import FaucetOutcome, ForgeFaucet, MAX_RETRY_AFTER_SECS, _parse_time
from allora_sdk.worker.worker import FAUCET_REQUEST_BELOW_UALLO, AlloraWorker

# Synthetic address: bech32 of bytes 1..20, not a real wallet.
ADDRESS = "allo1qypqxpq9qcrsszg2pvxq6rs0zqg3yyc533ka39"
FORGE = "https://forge.example"
KEY = "forge_sk_test_0123456789abcdef"
REQUESTS_URL = f"{FORGE}/api/v1/faucet/requests"
STATUS_URL = f"{FORGE}/api/v1/faucet/status"
FUNDED_UALLO = 10**18


def _http(status: int, body: Any = None, headers: Optional[dict[str, str]] = None) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status
    resp._content = json.dumps(body).encode() if body is not None else b""
    resp.headers.update(headers or {})
    return resp


def _balances(*amounts: int) -> AsyncMock:
    """A bank balance query returning each amount in turn, then the last one forever."""
    seq = list(amounts)

    async def balance(_req: Any) -> Mock:
        amount = seq.pop(0) if len(seq) > 1 else seq[0]
        return Mock(balance=Mock(amount=str(amount)))

    return AsyncMock(side_effect=balance)


def _worker(
    *,
    api_key: Optional[str] = KEY,
    balances: tuple[int, ...] = (0,),
    chain_id: str = "allora-testnet-1",
    forge_url: Optional[str] = FORGE,
) -> AlloraWorker:
    client = Mock()
    client.network = Mock(forge_url=forge_url)
    client.bank = Mock()
    client.bank.query = Mock()
    client.bank.query.balance = _balances(*balances)
    worker: AlloraWorker[Any, Any] = AlloraWorker(
        use_case=Mock(),
        client=client,
        address=ADDRESS,
        api_key=api_key,
        topic_id=1,
        show_banner=False,
    )
    worker._initialized = True
    worker._chain_id = chain_id
    worker.stop = Mock()  # type: ignore[method-assign]
    return worker


def _stub(value: Any) -> dict[str, Any]:
    """patch() kwargs: raise an exception value, return anything else."""
    return {"side_effect": value} if isinstance(value, Exception) else {"return_value": value}


async def _run(worker: AlloraWorker, post: Any = None, get: Any = None) -> tuple[FaucetOutcome, Mock, Mock]:
    with (
        patch("allora_sdk.worker.faucet.requests.post", **_stub(post)) as post_mock,
        patch("allora_sdk.worker.faucet.requests.get", **_stub(get if get is not None else _http(500))) as get_mock,
        patch("allora_sdk.worker.worker.asyncio.sleep", new=AsyncMock()),
    ):
        outcome = await worker._maybe_faucet_request()
    return outcome, post_mock, get_mock


# ── The request on the wire ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_accepted_request_is_json_with_bearer_key_and_waits_for_payout() -> None:
    worker = _worker(balances=(0, 0, 0, FUNDED_UALLO))

    outcome, post, _ = await _run(worker, post=_http(202, {"id": "req-1", "status": "pending"}))

    assert outcome == FaucetOutcome.FUNDED
    post.assert_called_once()
    assert post.call_args.args == (REQUESTS_URL,)
    kwargs = post.call_args.kwargs
    assert kwargs["json"] == {"address": ADDRESS}
    assert "data" not in kwargs
    assert kwargs["headers"]["Authorization"] == f"Bearer {KEY}"
    assert not any(h.lower() == "x-api-key" for h in kwargs["headers"])
    assert kwargs["timeout"] > 0


def test_forge_faucet_builds_paths_from_base_url_with_or_without_slash() -> None:
    assert ForgeFaucet(FORGE + "/", KEY).requests_url == REQUESTS_URL
    assert ForgeFaucet(FORGE, KEY).status_url == STATUS_URL


@pytest.mark.asyncio
async def test_payout_of_any_size_ends_polling() -> None:
    """Polling stops when the balance rises, not when it crosses the request threshold."""
    worker = _worker(balances=(0, 5))
    outcome, _, _ = await _run(worker, post=_http(202, {"id": "req-1"}))
    assert outcome == FaucetOutcome.FUNDED


# ── When nothing should be sent ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_api_key_sends_nothing_and_warns_once(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALLORA_API_KEY", raising=False)
    worker = _worker(api_key=None)

    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        first, post, _ = await _run(worker)
        second, post2, _ = await _run(worker)

    assert first == FaucetOutcome.NO_API_KEY
    assert second == FaucetOutcome.SKIPPED
    post.assert_not_called()
    post2.assert_not_called()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "https://developer.allora.network" in warnings[0]
    assert f"{FORGE}/faucet" in warnings[0]


@pytest.mark.asyncio
async def test_api_key_falls_back_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALLORA_API_KEY", KEY)
    worker = _worker(api_key=None, balances=(0, FUNDED_UALLO))

    outcome, post, _ = await _run(worker, post=_http(202, {"id": "req-1"}))

    assert outcome == FaucetOutcome.FUNDED
    assert post.call_args.kwargs["headers"]["Authorization"] == f"Bearer {KEY}"


@pytest.mark.asyncio
async def test_legacy_key_is_not_sent() -> None:
    worker = _worker(api_key="UP-legacy")
    outcome, post, _ = await _run(worker)
    assert outcome == FaucetOutcome.INVALID_API_KEY
    post.assert_not_called()


@pytest.mark.asyncio
async def test_funded_wallet_sends_nothing() -> None:
    worker = _worker(balances=(FAUCET_REQUEST_BELOW_UALLO,))
    outcome, post, _ = await _run(worker)
    assert outcome == FaucetOutcome.SKIPPED
    post.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("chain_id,forge_url", [("allora-mainnet-1", FORGE), ("allora-testnet-1", None)])
async def test_mainnet_or_no_forge_url_sends_nothing(chain_id: str, forge_url: Optional[str]) -> None:
    worker = _worker(chain_id=chain_id, forge_url=forge_url)
    outcome, post, _ = await _run(worker)
    assert outcome == FaucetOutcome.SKIPPED
    post.assert_not_called()
    cast(Mock, worker.client.bank.query.balance).assert_not_called()


# ── How each refusal is handled ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_quota_429_uses_next_available_at_from_body(caplog: pytest.LogCaptureFixture) -> None:
    next_at = "2030-01-02T03:04:05Z"
    body = {
        "error": "you have used your faucet allowance of 1 request(s) per 24h",
        "details": {"scope": "account", "next_available_at": next_at},
    }
    worker = _worker()

    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        outcome, _, get = await _run(worker, post=_http(429, body))
        again, post2, _ = await _run(worker)

    assert outcome == FaucetOutcome.QUOTA_EXHAUSTED
    assert worker._faucet_not_before == datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()
    get.assert_not_called()
    assert any("2030-01-02T03:04:05" in r.getMessage() for r in caplog.records)
    assert again == FaucetOutcome.SKIPPED
    post2.assert_not_called()


@pytest.mark.asyncio
async def test_quota_429_without_details_asks_status_for_next_slot() -> None:
    """Production strips `details`, so the next slot comes from GET /faucet/status."""
    worker = _worker()
    status = _http(200, {"next_available_at": "2030-01-02T03:04:05Z", "user_quota": {"limit": 1, "used": 1, "remaining": 0}})

    outcome, _, get = await _run(worker, post=_http(429, {"error": "you have used your faucet allowance"}), get=status)

    assert outcome == FaucetOutcome.QUOTA_EXHAUSTED
    assert get.call_args.args == (STATUS_URL,)
    assert get.call_args.kwargs["headers"]["Authorization"] == f"Bearer {KEY}"
    assert worker._faucet_not_before == datetime(2030, 1, 2, 3, 4, 5, tzinfo=timezone.utc).timestamp()


@pytest.mark.asyncio
async def test_rate_limiter_429_honours_retry_after() -> None:
    worker = _worker()
    before = time.time()
    outcome, _, _ = await _run(worker, post=_http(429, {"error": "rate limited"}, {"Retry-After": "30"}))
    assert outcome == FaucetOutcome.QUOTA_EXHAUSTED
    assert before + 30 <= worker._faucet_not_before <= time.time() + 30


@pytest.mark.asyncio
async def test_401_disables_funding_with_invalid_key_warning(caplog: pytest.LogCaptureFixture) -> None:
    worker = _worker()
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        outcome, _, _ = await _run(worker, post=_http(401, {"error": "invalid API key"}))
        again, post2, _ = await _run(worker)
    assert outcome == FaucetOutcome.INVALID_API_KEY
    assert any("rejected the API key" in r.getMessage() for r in caplog.records)
    assert again == FaucetOutcome.SKIPPED
    post2.assert_not_called()


@pytest.mark.asyncio
async def test_404_means_faucet_not_enabled_and_cools_down(caplog: pytest.LogCaptureFixture) -> None:
    worker = _worker()
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        outcome, _, _ = await _run(worker, post=_http(404, {"error": "not found"}))
    assert outcome == FaucetOutcome.DISABLED
    assert worker._faucet_not_before > time.time()
    assert not worker._faucet_disabled
    assert any("not enabled" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_503_reserve_too_low_warns_and_cools_down(caplog: pytest.LogCaptureFixture) -> None:
    worker = _worker()
    body = {"error": "the faucet is out of funds; please try again later or contact the team"}
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        outcome, _, _ = await _run(worker, post=_http(503, body))
    assert outcome == FaucetOutcome.UNAVAILABLE
    assert worker._faucet_not_before > time.time()
    assert any("out of funds" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_network_error_is_unavailable() -> None:
    worker = _worker()
    outcome, _, _ = await _run(worker, post=requests.ConnectionError("connection refused"))
    assert outcome == FaucetOutcome.UNAVAILABLE


@pytest.mark.asyncio
async def test_payout_that_never_lands_is_pending_not_an_error() -> None:
    worker = _worker(balances=(0,))
    history = _http(200, [{"id": "req-1", "address": ADDRESS, "status": "pending", "error": "broadcast retrying"}])

    outcome, post, get = await _run(worker, post=_http(202, {"id": "req-1"}), get=history)

    assert outcome == FaucetOutcome.PENDING
    post.assert_called_once()
    assert get.call_args.args == (REQUESTS_URL,)
    assert worker._faucet_not_before > time.time()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "post",
    [
        _http(202, {"id": "r"}),
        _http(400, {"error": "not a valid Allora address"}),
        _http(401, {"error": "invalid API key"}),
        _http(404, {"error": "not found"}),
        _http(429, {"error": "quota"}),
        _http(500, {"error": "internal server error"}),
        _http(503, {"error": "out of funds"}),
        requests.Timeout("timed out"),
    ],
)
async def test_no_outcome_exits_or_stops_the_worker(post: Any) -> None:
    worker = _worker(balances=(0,))
    with patch("sys.exit", side_effect=AssertionError("library code called sys.exit")):
        await _run(worker, post=post)
    cast(Mock, worker.stop).assert_not_called()


# ── Detached top-up on the submission path ───────────────────────────────────


@pytest.mark.asyncio
async def test_top_up_runs_at_most_once_at_a_time() -> None:
    worker = _worker(balances=(FAUCET_REQUEST_BELOW_UALLO,))
    worker._spawn_faucet_top_up()
    first = worker._faucet_task
    worker._spawn_faucet_top_up()
    assert worker._faucet_task is first
    assert first is not None
    assert await first == FaucetOutcome.SKIPPED


# ── Network config ───────────────────────────────────────────────────────────


def test_testnet_defaults_to_forge_and_other_networks_have_no_faucet() -> None:
    assert AlloraNetworkConfig.testnet().forge_url == DEFAULT_FORGE_URL == "https://forge.allora.network"
    assert AlloraNetworkConfig.mainnet().forge_url is None
    assert AlloraNetworkConfig.local().forge_url is None


def test_legacy_faucet_url_argument_warns(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        cfg = AlloraNetworkConfig.testnet(faucet_url="https://faucet.example")
    assert cfg.forge_url == DEFAULT_FORGE_URL
    assert any("faucet_url is deprecated" in r.getMessage() for r in caplog.records)


def _base_env(monkeypatch: pytest.MonkeyPatch, chain_id: str) -> None:
    for name, value in [
        ("CHAIN_ID", chain_id),
        ("RPC_ENDPOINT", "grpc+https://x:443"),
        ("WEBSOCKET_ENDPOINT", "wss://x/websocket"),
        ("FEE_DENOM", "uallo"),
        ("FEE_MIN_GAS_PRICE", "10"),
    ]:
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("FORGE_URL", raising=False)
    monkeypatch.delenv("FAUCET_URL", raising=False)


def test_from_env_reads_forge_url(monkeypatch: pytest.MonkeyPatch) -> None:
    _base_env(monkeypatch, "allora-testnet-1")
    monkeypatch.setenv("FORGE_URL", "https://forge.dev.example/")
    assert AlloraNetworkConfig.from_env().forge_url == "https://forge.dev.example"


@pytest.mark.parametrize("chain_id,expected", [("allora-testnet-1", DEFAULT_FORGE_URL), ("allora-mainnet-1", None)])
def test_from_env_defaults_forge_url_only_on_testnet(monkeypatch: pytest.MonkeyPatch, chain_id: str, expected: Optional[str]) -> None:
    _base_env(monkeypatch, chain_id)
    assert AlloraNetworkConfig.from_env().forge_url == expected


def test_from_env_ignores_legacy_faucet_url_with_warning(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    _base_env(monkeypatch, "allora-testnet-1")
    monkeypatch.setenv("FAUCET_URL", "https://faucet.example")
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        cfg = AlloraNetworkConfig.from_env()
    assert cfg.forge_url == DEFAULT_FORGE_URL
    assert cfg.faucet_url is None
    assert any("FAUCET_URL is ignored" in r.getMessage() for r in caplog.records)


def test_network_config_preserves_positional_parameters(caplog: pytest.LogCaptureFixture) -> None:
    cfg = AlloraNetworkConfig(
        "allora-testnet-1",
        "grpc+https://x:443",
        "wss://x/websocket",
        "uallo",
        25.0,
        None,
        False,
    )
    assert cfg.fee_denom == "uallo"
    assert cfg.fee_minimum_gas_price == 25.0
    assert cfg.faucet_url is None
    assert cfg.use_dynamic_gas_price is False
    assert cfg.forge_url is None

    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        testnet_cfg = AlloraNetworkConfig.testnet(
            "allora-testnet-1",
            "grpc+https://x:443",
            "wss://x/websocket",
            "https://faucet.testnet.allora.run",
            "uallo",
            15.0,
        )
    assert testnet_cfg.faucet_url == "https://faucet.testnet.allora.run"
    assert testnet_cfg.forge_url == DEFAULT_FORGE_URL
    assert testnet_cfg.fee_denom == "uallo"
    assert testnet_cfg.fee_minimum_gas_price == 15.0
    assert any("faucet_url is deprecated" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_mock_network_without_explicit_forge_url_sends_nothing() -> None:
    worker = _worker()
    worker.client.network = MagicMock(faucet_url=None)
    outcome, post, _ = await _run(worker)
    assert outcome == FaucetOutcome.SKIPPED
    post.assert_not_called()


@pytest.mark.parametrize(
    "raw,expected_us,expected_tz_offset_secs",
    [
        ("2030-01-02T03:04:05Z", 0, 0),
        ("2030-01-02T03:04:05.5Z", 500_000, 0),
        ("2030-01-02T03:04:05.12Z", 120_000, 0),
        ("2030-01-02T03:04:05.123Z", 123_000, 0),
        ("2030-01-02T03:04:05.1234Z", 123_400, 0),
        ("2030-01-02T03:04:05.12345Z", 123_450, 0),
        ("2030-01-02T03:04:05.123456Z", 123_456, 0),
        ("2030-01-02T03:04:05.1234567Z", 123_456, 0),
        ("2030-01-02T03:04:05.123456789+00:00", 123_456, 0),
        ("2030-01-02T03:04:05.5+00:00", 500_000, 0),
        ("2030-01-02T03:04:05.12345-05:00", 123_450, -5 * 3600),
        ("2030-01-02T03:04:05.12345", 123_450, 0),
    ],
)
def test_parse_time_handles_rfc3339nano_fractional_digits(
    raw: str, expected_us: int, expected_tz_offset_secs: int
) -> None:
    dt = _parse_time(raw)
    assert dt is not None
    assert dt.year == 2030 and dt.month == 1 and dt.day == 2
    assert dt.hour == 3 and dt.minute == 4 and dt.second == 5
    assert dt.microsecond == expected_us
    assert dt.tzinfo is not None
    offset = dt.utcoffset()
    assert offset is not None
    assert int(offset.total_seconds()) == expected_tz_offset_secs


@pytest.mark.parametrize("raw", [None, "", "   ", "not-a-timestamp", "2030-13-02T03:04:05Z", 12345])
def test_parse_time_rejects_invalid_values(raw: Any) -> None:
    assert _parse_time(raw) is None


@pytest.mark.asyncio
async def test_quota_429_status_parses_variable_fractional_rfc3339nano() -> None:
    status = _http(200, {"next_available_at": "2030-01-02T03:04:05.12345Z"})
    worker = _worker()
    outcome, _, _ = await _run(worker, post=_http(429, {"error": "quota"}), get=status)
    assert outcome == FaucetOutcome.QUOTA_EXHAUSTED
    expected = datetime(2030, 1, 2, 3, 4, 5, 123450, tzinfo=timezone.utc).timestamp()
    assert worker._faucet_not_before == expected


@pytest.mark.asyncio
async def test_408_is_classified_as_unavailable_and_cools_down() -> None:
    worker = _worker()
    outcome, _, _ = await _run(worker, post=_http(408, {"error": "request timeout"}))
    assert outcome == FaucetOutcome.UNAVAILABLE
    assert worker._faucet_not_before > time.time()
    assert not worker._faucet_disabled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body,expected_msg",
    [
        (403, {"error": "ACCOUNT_INACTIVE: account is inactive"}, "ACCOUNT_INACTIVE"),
        (400, {"error": "not a valid Allora address"}, "not a valid Allora address"),
    ],
)
async def test_403_and_other_rejected_4xx_cool_down_instead_of_disabling(
    caplog: pytest.LogCaptureFixture, status: int, body: dict[str, str], expected_msg: str
) -> None:
    worker = _worker()
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        outcome, _, _ = await _run(worker, post=_http(status, body))
        again, post2, _ = await _run(worker)

    assert outcome == FaucetOutcome.REJECTED
    assert not worker._faucet_disabled
    assert worker._faucet_not_before > time.time()
    assert again == FaucetOutcome.SKIPPED
    post2.assert_not_called()
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert expected_msg in warnings[0]
    assert "check the key" not in warnings[0].lower()
    assert "rejected the api key" not in warnings[0].lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_key",
    [
        "forge_sk_secret\nX-Evil: 1",
        "forge_sk_secret\rX-Evil: 1",
        "forge_sk_secret\x00tail",
        "forge_sk_secret with space",
    ],
)
async def test_malformed_api_key_is_rejected_without_leaking_secret(
    caplog: pytest.LogCaptureFixture, bad_key: str
) -> None:
    worker = _worker(api_key=bad_key)
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        outcome, post, _ = await _run(worker)
        again, post2, _ = await _run(worker)

    assert outcome == FaucetOutcome.INVALID_API_KEY
    assert again == FaucetOutcome.SKIPPED
    assert worker._faucet_disabled
    post.assert_not_called()
    post2.assert_not_called()
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "forge_sk_secret" not in logged
    assert "X-Evil" not in logged

    with pytest.raises(ValueError) as exc_info:
        ForgeFaucet(FORGE, bad_key)
    assert "forge_sk_secret" not in str(exc_info.value)
    assert "X-Evil" not in str(exc_info.value)


def test_request_exception_redacts_api_key_and_bearer_header() -> None:
    faucet = ForgeFaucet(FORGE, KEY)
    with patch(
        "allora_sdk.worker.faucet.requests.post",
        side_effect=requests.exceptions.InvalidHeader(f"Bad header: 'Bearer {KEY}'"),
    ):
        resp = faucet.request_funds(ADDRESS)
    assert resp.outcome == FaucetOutcome.UNAVAILABLE
    assert KEY not in resp.message

    with patch(
        "allora_sdk.worker.faucet.requests.post",
        side_effect=requests.ConnectionError(f"failed with Authorization: Bearer {KEY}"),
    ):
        resp2 = faucet.request_funds(ADDRESS)
    assert resp2.outcome == FaucetOutcome.UNAVAILABLE
    assert KEY not in resp2.message
    assert "[REDACTED]" in resp2.message


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://forge.example",
        "http://forge.example:8080",
        "http://localhost.evil.com",
        "ftp://forge.example",
        "forge.example",
        "https://",
    ],
)
def test_forge_url_rejects_non_https_non_loopback(bad_url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="https://|valid URL"):
        AlloraNetworkConfig.testnet(forge_url=bad_url)

    with pytest.raises(ValueError, match="https://|valid URL"):
        ForgeFaucet(bad_url, KEY)

    _base_env(monkeypatch, "allora-testnet-1")
    monkeypatch.setenv("FORGE_URL", bad_url)
    with pytest.raises(ValueError, match="https://|valid URL"):
        AlloraNetworkConfig.from_env()


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://forge.example?tenant=x",
        "https://forge.example/?tenant=x",
        "https://forge.example?",
        "https://forge.example#frag",
        "https://forge.example#",
        "https://forge.example;p=1",
        "https://forge.example/;p=1",
        "https://forge.example/sub;p=1",
        "https://user:pass@forge.example",
        "https://user@forge.example",
        "https://@forge.example",
    ],
)
def test_forge_url_rejects_query_fragment_params_and_userinfo(
    bad_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="userinfo|query, params, or fragment"):
        AlloraNetworkConfig.testnet(forge_url=bad_url)

    with pytest.raises(ValueError, match="userinfo|query, params, or fragment"):
        ForgeFaucet(bad_url, KEY)

    _base_env(monkeypatch, "allora-testnet-1")
    monkeypatch.setenv("FORGE_URL", bad_url)
    with pytest.raises(ValueError, match="userinfo|query, params, or fragment"):
        AlloraNetworkConfig.from_env()


@pytest.mark.parametrize(
    "ok_url",
    [
        "https://forge.example",
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://[::1]:8080",
    ],
)
def test_forge_url_allows_https_and_loopback_http(ok_url: str) -> None:
    cfg = AlloraNetworkConfig.testnet(forge_url=ok_url + "/")
    assert cfg.forge_url == ok_url
    faucet = ForgeFaucet(ok_url + "/", KEY)
    assert faucet.base_url == ok_url


@pytest.mark.asyncio
async def test_worker_disables_faucet_on_insecure_mock_forge_url() -> None:
    worker = _worker(forge_url="http://forge.example")
    outcome, post, _ = await _run(worker)
    assert outcome == FaucetOutcome.DISABLED
    assert worker._faucet_disabled
    post.assert_not_called()


@pytest.mark.asyncio
async def test_concurrent_startup_retry_and_top_up_send_only_one_post() -> None:
    import threading

    worker = _worker(balances=(0, 0, FUNDED_UALLO))
    worker._optional_steps_completed = {"banner", "balance"}

    loop = asyncio.get_running_loop()
    post_started = asyncio.Event()
    release_post = threading.Event()
    post_calls = 0

    def slow_post(*_args: Any, **_kwargs: Any) -> requests.Response:
        nonlocal post_calls
        post_calls += 1
        loop.call_soon_threadsafe(post_started.set)
        release_post.wait(timeout=2.0)
        return _http(202, {"id": "req-1"})

    with (
        patch("allora_sdk.worker.faucet.requests.post", side_effect=slow_post),
        patch("allora_sdk.worker.worker.asyncio.sleep", new=AsyncMock()),
    ):
        # Trigger both paths on the same tick before either task runs.
        worker._spawn_startup_step_retry(None)
        worker._spawn_faucet_top_up()

        await asyncio.wait_for(post_started.wait(), timeout=2.0)
        # Also trigger top-up while the lock is actively held mid-flight.
        worker._spawn_faucet_top_up()
        release_post.set()

        assert worker._startup_retry_task is not None
        await asyncio.wait_for(worker._startup_retry_task, timeout=2.0)
        if worker._faucet_task is not None:
            await asyncio.wait_for(worker._faucet_task, timeout=2.0)

    assert post_calls == 1
    assert "faucet" in worker._optional_steps_completed
    assert worker._optional_steps_done is True


@pytest.mark.asyncio
async def test_cleanup_cancels_in_flight_faucet_task_and_drains_worker_thread() -> None:
    import threading
    import types as _types

    worker = _worker(balances=(0, FUNDED_UALLO))
    worker._subscription_ids = []
    worker.client.events = _types.SimpleNamespace(unsubscribe=lambda _i: asyncio.sleep(0))

    loop = asyncio.get_running_loop()
    post_started = asyncio.Event()
    release_post = threading.Event()
    post_finished = False

    def blocking_post(*_args: Any, **_kwargs: Any) -> requests.Response:
        nonlocal post_finished
        loop.call_soon_threadsafe(post_started.set)
        release_post.wait(timeout=2.0)
        post_finished = True
        return _http(202, {"id": "req-1"})

    with patch("allora_sdk.worker.faucet.requests.post", side_effect=blocking_post):
        worker._spawn_faucet_top_up()
        await asyncio.wait_for(post_started.wait(), timeout=2.0)

        ctx = _types.SimpleNamespace(cancel=lambda: None, cleanup=lambda: asyncio.sleep(0))
        cleanup_task = asyncio.create_task(worker._cleanup(ctx))
        await asyncio.sleep(0.05)

        assert worker._shutting_down is True
        assert not cleanup_task.done(), "cleanup returned before draining in-flight faucet HTTP thread"

        release_post.set()
        await asyncio.wait_for(cleanup_task, timeout=2.0)

    assert post_finished is True
    assert worker._faucet_task is None
    assert worker._faucet_io_futures == set()
    # Balance was queried once before POST, never polled afterwards.
    assert cast(Mock, worker.client.bank.query.balance).call_count == 1


@pytest.mark.asyncio
async def test_faucet_top_up_is_not_spawned_during_shutdown() -> None:
    import types as _types

    worker = _worker(balances=(0,))
    worker._subscription_ids = []
    spawned_during_cleanup = []

    async def ctx_cleanup() -> None:
        before = worker._faucet_task
        worker._spawn_faucet_top_up()
        if worker._faucet_task is not before:
            spawned_during_cleanup.append(worker._faucet_task)

    worker.client.events = _types.SimpleNamespace(unsubscribe=lambda _i: asyncio.sleep(0))

    worker._shutting_down = True
    worker._spawn_faucet_top_up()
    assert worker._faucet_task is None

    worker._shutting_down = False
    ctx = _types.SimpleNamespace(cancel=lambda: None, cleanup=ctx_cleanup)
    await asyncio.wait_for(worker._cleanup(ctx), timeout=2.0)
    assert not spawned_during_cleanup
    assert worker._faucet_task is None


@pytest.mark.parametrize(
    "markexpr,expected",
    [
        ("", False),
        ("   ", False),
        ("asyncio", False),
        ("not faucet_e2e", False),
        ("not faucet_e2e or asyncio", False),
        ("asyncio or not faucet_e2e", False),
        ("not (faucet_e2e and asyncio)", False),
        ("not (faucet_e2e or integration)", False),
        ("not faucet_e2e and integration", False),
        ("faucet_e2e_other", False),
        ("faucet_e2e and (", False),
        ("faucet_e2e", True),
        ("faucet_e2e and asyncio", True),
        ("faucet_e2e or integration", True),
        ("faucet_e2e and not slow", True),
        ("not (not faucet_e2e)", True),
        ("not (not faucet_e2e or slow)", True),
        ("faucet_e2e(env='dev') and asyncio", True),
    ],
)
def test_markexpr_selects_faucet_e2e_only_positively(markexpr: str, expected: bool) -> None:
    from .conftest import markexpr_selects_marker, pytest_collection_modifyitems

    assert markexpr_selects_marker(markexpr, "faucet_e2e") is expected

    item = Mock()
    item.keywords = {"faucet_e2e": True, "asyncio": True}
    config = Mock()
    config.option = Mock(markexpr=markexpr)
    pytest_collection_modifyitems(config, [item])
    if expected:
        item.add_marker.assert_not_called()
    else:
        item.add_marker.assert_called_once()


@pytest.mark.asyncio
async def test_default_forge_url_logs_production_manual_faucet_page(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ALLORA_API_KEY", raising=False)
    worker = _worker(api_key=None, forge_url=DEFAULT_FORGE_URL)
    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        outcome, _, _ = await _run(worker)
    assert outcome == FaucetOutcome.NO_API_KEY
    assert any("https://forge.allora.network/faucet" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_retry_after", ["inf", "-inf", "nan"])
async def test_non_finite_retry_after_falls_back_to_default_cooldown(bad_retry_after: str) -> None:
    worker = _worker()
    before = time.time()
    outcome, _, _ = await _run(
        worker, post=_http(429, {"error": "rate limited"}, {"Retry-After": bad_retry_after})
    )
    assert outcome == FaucetOutcome.QUOTA_EXHAUSTED
    assert before + 3500 <= worker._faucet_not_before <= time.time() + 3700


@pytest.mark.asyncio
async def test_huge_retry_after_is_capped_to_24_hours() -> None:
    worker = _worker()
    before = time.time()
    outcome, _, _ = await _run(
        worker, post=_http(429, {"error": "rate limited"}, {"Retry-After": "999999999"})
    )
    assert outcome == FaucetOutcome.QUOTA_EXHAUSTED
    assert before + MAX_RETRY_AFTER_SECS - 5 <= worker._faucet_not_before <= time.time() + MAX_RETRY_AFTER_SECS + 5


@pytest.mark.asyncio
async def test_log_faucet_task_result_includes_exception_type(caplog: pytest.LogCaptureFixture) -> None:
    async def boom() -> None:
        raise TimeoutError()

    task = asyncio.create_task(boom())
    with pytest.raises(TimeoutError):
        await task

    with caplog.at_level(logging.WARNING, logger="allora_sdk"):
        AlloraWorker._log_faucet_task_result(task)

    assert any("TimeoutError" in r.getMessage() for r in caplog.records)
