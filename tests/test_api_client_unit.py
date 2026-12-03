"""Unit tests for Forge API Gateway client (mocked HTTP)."""

from __future__ import annotations

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from allora_sdk.api_client import (
    APIError,
    AlloraAPIClient,
    AlloraAPIError,
    DefaultAPIBaseURL,
    HistoricalInferencesPage,
    InsufficientBalanceError,
    Network,
    NetworkInference,
    RateLimitError,
    Topic,
    TopicNotFoundError,
)
from .mock_data import (
    DOCUMENTED_NETWORK_INFERENCE,
    GATEWAY_HISTORICAL_72,
    GATEWAY_INFERENCE_72,
    GATEWAY_TOPICS_RESPONSE,
    MockServer,
    StarletteMockFetcher,
)


def make_client(
    server: MockServer,
    *,
    network: Network = Network.TESTNET,
    gateway_host: str = "http://gateway.example",
) -> AlloraAPIClient:
    return AlloraAPIClient(
        "forge_sk_test",
        base_url=gateway_host,
        network=network,
        fetcher=StarletteMockFetcher(server),
    )


def test_constructor_rejects_empty_and_legacy_key():
    with pytest.raises(ValueError, match="required"):
        AlloraAPIClient("")
    with pytest.raises(ValueError, match="forge_sk_"):
        AlloraAPIClient("UP-deadbeef")


@pytest.mark.parametrize(
    "bad_key",
    [
        "forge_sk_secret\r\nX-Injected: 1",
        "forge_sk_secret\n",
        "forge_sk_secret\r",
        "forge_sk_secret\x00",
        "forge_sk_secret\t",
        "forge_sk_secret\x7f",
        "forge_sk_secret\u0085",
    ],
)
def test_constructor_rejects_control_chars_without_echoing_key(bad_key):
    with pytest.raises(ValueError, match="control characters") as exc_info:
        AlloraAPIClient(bad_key)
    assert "forge_sk_secret" not in str(exc_info.value)


def test_constructor_defaults_and_overrides():
    client = AlloraAPIClient("forge_sk_test")
    assert client.base_url == DefaultAPIBaseURL
    assert client.network == Network.MAINNET

    client = AlloraAPIClient(
        "forge_sk_test",
        base_url="http://gateway.example",
        network=Network.TESTNET,
    )
    assert client.network == Network.TESTNET
    assert client.base_url == "http://gateway.example"


def test_constructor_coerces_network_string():
    client = AlloraAPIClient("forge_sk_test", network="testnet")
    assert client.network is Network.TESTNET


def test_constructor_rejects_bad_network():
    with pytest.raises(ValueError, match="unsupported network"):
        AlloraAPIClient("forge_sk_test", network="bogus")  # type: ignore[arg-type]


def test_network_inference_decodes_wire_fields():
    inf = NetworkInference.model_validate(GATEWAY_INFERENCE_72)
    assert inf.topic_id == 72
    assert inf.network_inference_normalized == "0.00006678"
    assert inf.network_inference == "66780000000000"
    assert inf.timestamp_ms == 1784025644244
    assert inf.combined_value[0].value == "0.00006678"


def test_documented_inference_example_decodes_contract():
    inf = NetworkInference.model_validate(DOCUMENTED_NETWORK_INFERENCE)
    assert inf.network_inference_normalized == "0.00006678"
    assert inf.network_inference == "66780000000000"
    assert inf.token_decimals == 18
    assert inf.combined_value
    assert inf.combined_value[0].value == "0.00006678"
    assert inf.inferer_values
    assert inf.cached_at is not None
    assert inf.cached_at.tzinfo is not None


def test_json_null_fields_decode_to_defaults():
    inf = NetworkInference.model_validate(
        {
            "topic_id": 72,
            "combined_value": None,
            "forecaster_values": None,
            "confidence_interval_values": None,
            "nonce": None,
            "is_stale": None,
            "network_inference_normalized": "0.1",
            "label_names": None,
        }
    )
    assert inf.topic_id == 72
    assert inf.combined_value == []
    assert inf.forecaster_values == []
    assert inf.confidence_interval_values == []
    assert inf.nonce == 0
    assert inf.is_stale is False
    assert inf.label_names == []
    assert inf.network_inference_normalized == "0.1"

    nested = NetworkInference.model_validate(
        {
            "combined_value": [{"label_name": None, "value": "1"}],
        }
    )
    assert nested.combined_value[0].label_name == ""
    assert nested.combined_value[0].value == "1"

    with_null_elems = NetworkInference.model_validate(
        {
            "combined_value": [None, {"label_name": "y", "value": "1"}],
            "label_names": [None, "y"],
            "inferer_values": [None],
            "confidence_interval_percentiles": [None, "90"],
            "confidence_interval_values": ["1", "2"],
        }
    )
    assert len(with_null_elems.combined_value) == 2
    assert with_null_elems.combined_value[0].label_name == ""
    assert with_null_elems.combined_value[0].value == ""
    assert with_null_elems.combined_value[1].value == "1"
    assert with_null_elems.label_names == ["", "y"]
    assert len(with_null_elems.inferer_values) == 1
    assert with_null_elems.inferer_values[0].worker == ""
    assert with_null_elems.confidence_interval_percentiles == ["", "90"]
    assert with_null_elems.confidence_interval_values == ["1", "2"]

    topic = Topic.model_validate({"id": None, "metadata": "x"})
    assert topic.id == 0
    assert topic.metadata == "x"


def test_zero_time_and_naive_datetimes_normalize():
    inf = NetworkInference.model_validate(
        {
            "cached_at": "0001-01-01T00:00:00Z",
            "consensus_time": "2026-07-14T10:40:00",
            "next_prediction_expected_at": "2026-07-14T10:45:00Z",
        }
    )
    assert inf.cached_at is None
    assert inf.consensus_time == datetime(2026, 7, 14, 10, 40, tzinfo=timezone.utc)
    assert inf.next_prediction_expected_at == datetime(
        2026, 7, 14, 10, 45, tzinfo=timezone.utc
    )


@pytest.mark.asyncio
async def test_get_all_topics():
    server = MockServer()
    seen: dict = {}

    def topics_handler(request: Request):
        seen["path"] = "/" + request.path_params["path"]
        seen["auth"] = request.headers.get("authorization")
        return GATEWAY_TOPICS_RESPONSE

    server.on("/testnet/topics", topics_handler)
    client = make_client(server)

    topics = await client.get_all_topics()
    assert seen["path"] == "/testnet/topics"
    assert seen["auth"] == "Bearer forge_sk_test"
    assert len(topics) == 1
    assert topics[0].id == 72
    assert topics[0].metadata == "BTC 5min"
    assert topics[0].creator == "allo1creator"
    assert topics[0].epoch_length == 720
    assert topics[0].ground_truth_lag == 1
    assert topics[0].loss_method == "mse"
    assert topics[0].worker_submission_window == 10
    assert "latest_network_inference" not in Topic.model_fields
    assert not hasattr(topics[0], "latest_network_inference")


@pytest.mark.asyncio
async def test_get_all_topics_rejects_non_object():
    server = MockServer()
    server.on("/testnet/topics", lambda r: ["not", "an", "object"])
    client = make_client(server)
    with pytest.raises(APIError, match="invalid topic catalog"):
        await client.get_all_topics()


@pytest.mark.asyncio
async def test_get_topic_single_catalog_call():
    server = MockServer()
    server.on("/testnet/topics", lambda r: GATEWAY_TOPICS_RESPONSE)
    server.on(
        "/testnet/inference/72",
        lambda r: (_ for _ in ()).throw(AssertionError("unexpected inference call")),
    )
    client = make_client(server)

    topic = await client.get_topic(72)
    assert topic.id == 72
    assert topic.metadata == "BTC 5min"
    assert not hasattr(topic, "latest_network_inference")
    assert len(server.requests) == 1
    assert server.requests[0].url.path == "/testnet/topics"


@pytest.mark.asyncio
async def test_get_topic_not_found():
    server = MockServer()
    server.on("/testnet/topics", lambda r: GATEWAY_TOPICS_RESPONSE)
    client = make_client(server)
    with pytest.raises(TopicNotFoundError) as exc_info:
        await client.get_topic(999)
    assert exc_info.value.topic_id == 999


def test_network_inference_ignores_legacy_signature_fields():
    legacy = {
        **GATEWAY_INFERENCE_72,
        "signature": "0xdeadbeef",
        "evm_chain_id": "1",
        "consumer_address": "0x1234",
        "vector_signature": "0xabcd",
        "vector_signature_public": "0xef01",
        "signature_extra_data": "extra",
    }
    inf = NetworkInference.model_validate(legacy)
    assert inf.topic_id == 72
    assert inf.network_inference_normalized == "0.00006678"
    for field in (
        "signature",
        "evm_chain_id",
        "consumer_address",
        "vector_signature",
        "vector_signature_public",
        "signature_extra_data",
    ):
        assert not hasattr(inf, field)


@pytest.mark.asyncio
async def test_get_network_inference_sends_no_query():
    server = MockServer()
    saw_query = {}

    def handler(request: Request):
        saw_query["raw"] = str(request.url.query)
        return GATEWAY_INFERENCE_72

    server.on("/testnet/inference/72", handler)
    client = make_client(server)

    inference = await client.get_network_inference(72)
    assert saw_query["raw"] == ""
    assert isinstance(inference, NetworkInference)
    assert inference.network_inference_normalized == "0.00006678"
    assert inference.network_inference == "66780000000000"


@pytest.mark.asyncio
async def test_get_network_inference_empty_object_returns_defaults():
    server = MockServer()
    server.on("/testnet/inference/72", lambda r: {})
    client = make_client(server)
    inference = await client.get_network_inference(72)
    assert inference.topic_id == 0
    assert inference.network_inference_normalized == ""
    assert inference.combined_value == []


@pytest.mark.asyncio
async def test_get_network_inference_zero_byte_body_raises():
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: PlainTextResponse(content="", status_code=200),
    )
    client = make_client(server)
    with pytest.raises(APIError, match="empty inference payload body"):
        await client.get_network_inference(72)


@pytest.mark.asyncio
async def test_get_network_inference_json_null_returns_defaults():
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: PlainTextResponse(content="null", status_code=200),
    )
    client = make_client(server)
    inference = await client.get_network_inference(72)
    assert inference.topic_id == 0
    assert inference.combined_value == []


@pytest.mark.asyncio
async def test_get_network_inference_rejects_bad_topic_id():
    server = MockServer()
    client = make_client(server)
    with pytest.raises(ValueError, match="non-negative int"):
        await client.get_network_inference(-1)
    with pytest.raises(ValueError, match="non-negative int"):
        await client.get_network_inference("72/../x")  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_get_network_inference_maps_http_errors():
    server = MockServer()
    server.on(
        "/testnet/inference/1",
        lambda r: JSONResponse(
            content={"error": "insufficient balance"}, status_code=402
        ),
    )
    client = make_client(server)

    with pytest.raises(InsufficientBalanceError) as exc_info:
        await client.get_network_inference(1)
    assert exc_info.value.status_code == 402
    assert "insufficient balance" in str(exc_info.value)


@pytest.mark.asyncio
async def test_get_inference_non_json_error_includes_body():
    server = MockServer()
    server.on(
        "/testnet/inference/1",
        lambda r: PlainTextResponse("bad gateway", status_code=502),
    )
    client = make_client(server)
    with pytest.raises(APIError) as exc_info:
        await client.get_network_inference(1)
    assert exc_info.value.status_code == 502
    assert "bad gateway" in str(exc_info.value)


@pytest.mark.asyncio
async def test_get_inference_non_json_200_raises_api_error():
    server = MockServer()
    server.on(
        "/testnet/inference/1",
        lambda r: PlainTextResponse("not-json", status_code=200),
    )
    client = make_client(server)
    with pytest.raises(APIError, match="invalid JSON"):
        await client.get_network_inference(1)


def test_error_types_share_base():
    for cls in (InsufficientBalanceError, RateLimitError, TopicNotFoundError):
        assert issubclass(cls, APIError)
        assert issubclass(cls, AlloraAPIError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "headers", "expected"),
    [
        (401, {"error": "boom"}, {}, APIError),
        (402, {"error": "boom"}, {}, InsufficientBalanceError),
        (404, {"error": "boom"}, {}, APIError),
        (404, {"error": "boom", "code": "topic_not_found"}, {}, TopicNotFoundError),
        (429, {"error": "boom"}, {"Retry-After": "7"}, RateLimitError),
        (500, {"error": "boom"}, {}, APIError),
        (503, {"error": "boom"}, {}, APIError),
    ],
)
async def test_status_error_mapping(status, body, headers, expected):
    server = MockServer()
    server.on(
        "/testnet/historical/inference/72",
        lambda r: JSONResponse(content=body, status_code=status, headers=headers),
    )
    client = make_client(server)
    with pytest.raises(APIError) as exc_info:
        await client.get_historical_inferences(72)
    assert type(exc_info.value) is expected
    assert exc_info.value.status_code == status
    assert exc_info.value.message == "boom"


@pytest.mark.asyncio
async def test_404_carries_topic_id():
    server = MockServer()
    server.on(
        "/testnet/inference/999999",
        lambda r: JSONResponse(
            content={"error": "unknown topic", "code": "topic_not_found"},
            status_code=404,
        ),
    )
    client = make_client(server)
    with pytest.raises(TopicNotFoundError) as exc_info:
        await client.get_network_inference(999999)
    assert exc_info.value.topic_id == 999999
    assert exc_info.value.message == "unknown topic"


@pytest.mark.asyncio
async def test_404_from_topics_list_is_plain_api_error():
    server = MockServer()
    server.on(
        "/testnet/topics",
        lambda r: JSONResponse(
            content={"error": "invalid network", "code": "topic_not_found"},
            status_code=404,
        ),
    )
    client = make_client(server)
    with pytest.raises(APIError) as exc_info:
        await client.get_all_topics()
    assert type(exc_info.value) is APIError
    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "expected", "expected_code"),
    [
        ("network_not_enabled", APIError, "network_not_enabled"),
        ("invalid_network", APIError, "invalid_network"),
        ("network_not_supported", APIError, "network_not_supported"),
        ("invalid_topic_id", APIError, "invalid_topic_id"),
        ("topic_not_found", TopicNotFoundError, "topic_not_found"),
        (None, APIError, None),
        ("", APIError, None),
        (7, APIError, None),
    ],
)
async def test_404_code_on_topic_route(code, expected, expected_code):
    body = {"error": "nope"} if code is None else {"error": "nope", "code": code}
    server = MockServer()
    for path in ("/testnet/inference/72", "/testnet/historical/inference/72"):
        server.on(path, lambda r: JSONResponse(content=body, status_code=404))
    client = make_client(server)
    for call in (
        client.get_network_inference(72),
        client.get_historical_inferences(72),
    ):
        with pytest.raises(APIError) as exc_info:
            await call
        assert type(exc_info.value) is expected
        assert exc_info.value.status_code == 404
        assert exc_info.value.code == expected_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "body", "expected_type", "expected_code"),
    [
        (402, {"error": "x", "code": "insufficient_balance"}, InsufficientBalanceError, "insufficient_balance"),
        (500, {"error": "x", "code": "internal"}, APIError, "internal"),
        (500, {"error": "x"}, APIError, None),
        (500, {"error": "x", "code": ""}, APIError, None),
        (500, {"error": "x", "code": 7}, APIError, None),
    ],
)
async def test_api_error_exposes_code(status, body, expected_type, expected_code):
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: JSONResponse(content=body, status_code=status),
    )
    client = make_client(server)
    with pytest.raises(APIError) as exc_info:
        await client.get_network_inference(72)
    assert type(exc_info.value) is expected_type
    assert exc_info.value.code == expected_code


def test_api_error_code_defaults_to_none():
    assert APIError(status_code=500).code is None
    assert TopicNotFoundError(72).code is None


def test_topic_not_found_error_message_and_body_fallback():
    with_id = TopicNotFoundError(72)
    assert with_id.message == "topic not found: topic_id=72"
    assert "topic_id=72" in str(with_id)

    unscoped = TopicNotFoundError(None)
    assert unscoped.message == "not found"
    assert "topic_id=None" not in str(unscoped)

    body_only = TopicNotFoundError(72, body='{"code":"topic_not_found"}')
    assert body_only.message == ""
    assert "body=" in str(body_only)
    assert "topic_not_found" in str(body_only)

    unscoped_body_only = TopicNotFoundError(None, body="raw 404")
    assert unscoped_body_only.message == ""
    assert str(unscoped_body_only) == "API error: status=404 body=raw 404"


@pytest.mark.asyncio
async def test_404_without_gateway_message_preserves_body_in_str():
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: JSONResponse(content={"code": "topic_not_found"}, status_code=404),
    )
    client = make_client(server)
    with pytest.raises(TopicNotFoundError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.message == ""
    assert "body=" in str(exc_info.value)
    assert "topic_not_found" in str(exc_info.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "body", "expected"),
    [
        ({"Retry-After": "12"}, {"retry_after": 30}, 12.0),
        ({}, {"retry_after": 30}, 30.0),
        ({}, {"retry_after": 2.5}, 2.5),
        ({}, {"retry_after": "4"}, 4.0),
        ({}, {"retry_after": -1}, None),
        ({}, {"retry_after": True}, None),
        ({}, {"retry_after": None}, None),
        ({"Retry-After": "0"}, {"retry_after": 30}, 0.0),
        ({"Retry-After": "Wed, 21 Oct 2020 07:28:00 GMT"}, {"retry_after": 30}, 0.0),
        ({"Retry-After": "soon"}, {"retry_after": 9}, 9.0),
        ({"Retry-After": "soon"}, {"retry_after": 0}, 0.0),
        ({"Retry-After": "soon"}, {"retry_after": "2026-01-01T00:00:00Z"}, None),
        ({}, {"retry_after": "Wed, 21 Oct 2026 07:28:00 GMT"}, None),
    ],
)
async def test_rate_limit_retry_after_body_fallback(headers, body, expected):
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: JSONResponse(
            content={"error": "rate limit exceeded", **body},
            status_code=429,
            headers=headers,
        ),
    )
    client = make_client(server)
    with pytest.raises(RateLimitError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.retry_after == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Retry-After": "12"}, 12.0),
        ({"Retry-After": "2.5"}, 2.5),
        ({"retry-after": "0"}, 0.0),
        ({"Retry-After": "Wed, 21 Oct 2020 07:28:00 GMT"}, 0.0),
        ({"Retry-After": "inf"}, None),
        ({"Retry-After": "nan"}, None),
        ({"Retry-After": "-3"}, None),
        ({"Retry-After": "-0"}, None),
        ({"Retry-After": "9" * 400}, None),
        ({}, None),
    ],
)
async def test_rate_limit_retry_after(headers, expected):
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: JSONResponse(
            content={"error": "rate limit exceeded"},
            status_code=429,
            headers=headers,
        ),
    )
    client = make_client(server)
    with pytest.raises(RateLimitError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.retry_after == expected


@pytest.mark.asyncio
async def test_rate_limit_retry_after_http_date_future():
    future_hdr = format_datetime(
        datetime.now(timezone.utc) + timedelta(seconds=60), usegmt=True
    )
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: JSONResponse(
            content={"error": "rate limit exceeded"},
            status_code=429,
            headers={"Retry-After": future_hdr},
        ),
    )
    client = make_client(server)
    with pytest.raises(RateLimitError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.retry_after is not None
    assert 50.0 <= exc_info.value.retry_after <= 65.0


@pytest.mark.asyncio
async def test_rate_limit_retry_after_huge_json_int_does_not_overflow():
    raw_body = '{"error": "rate limit exceeded", "retry_after": ' + ("9" * 400) + "}"
    server = MockServer()
    server.on(
        "/testnet/inference/72",
        lambda r: PlainTextResponse(
            content=raw_body,
            status_code=429,
            media_type="application/json",
        ),
    )
    client = make_client(server)
    with pytest.raises(RateLimitError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.retry_after is None


@pytest.mark.asyncio
@pytest.mark.parametrize("header_value", ["١٠", "²"])
async def test_rate_limit_retry_after_unicode_digits_ignored(header_value):
    from allora_sdk.api_client import HTTPResult

    class StaticFetcher:
        async def fetch(self, method: str, url: str, headers: dict) -> HTTPResult:
            return HTTPResult(
                status=429,
                body=b'{"error": "rate limit exceeded"}',
                headers={"Retry-After": header_value},
            )

        async def aclose(self) -> None:
            return None

    client = AlloraAPIClient(
        "forge_sk_test",
        base_url="http://gateway.example",
        network=Network.TESTNET,
        fetcher=StaticFetcher(),
    )
    with pytest.raises(RateLimitError) as exc_info:
        await client.get_network_inference(72)
    assert exc_info.value.retry_after is None


def test_parse_retry_after_edge_cases():
    from allora_sdk.api_client.client import _parse_retry_after

    now = datetime(2026, 10, 21, 7, 27, 45, tzinfo=timezone.utc)
    assert _parse_retry_after("Wed, 21 Oct 2026 07:28:00 GMT", now=now) == 15.0
    assert _parse_retry_after("Wed Oct 21 07:28:00 2026", now=now) == 15.0
    assert _parse_retry_after("Wed, 21 Oct 2026 07:27:00 GMT", now=now) == 0.0
    assert _parse_retry_after("0", now=now) == 0.0
    assert _parse_retry_after(0, now=now) == 0.0
    assert _parse_retry_after(10**400) is None
    assert _parse_retry_after("1_000") is None
    assert _parse_retry_after("١٠") is None
    assert _parse_retry_after("nan") is None
    assert _parse_retry_after(float("inf")) is None
    assert _parse_retry_after(True) is None


@pytest.mark.asyncio
async def test_get_historical_inferences_decodes_page():
    server = MockServer()
    seen: dict = {}

    def handler(request: Request):
        seen["query"] = str(request.url.query)
        seen["auth"] = request.headers.get("authorization")
        return GATEWAY_HISTORICAL_72

    server.on("/testnet/historical/inference/72", handler)
    client = make_client(server)

    page = await client.get_historical_inferences(72)
    assert seen["query"] == ""
    assert seen["auth"] == "Bearer forge_sk_test"
    assert isinstance(page, HistoricalInferencesPage)
    assert page.metadata.network == "testnet"
    assert page.metadata.topic_id == 72
    assert page.metadata.label_names == ["y"]
    assert page.metadata.outlier_resistant is True
    assert len(page.inferences) == 2
    first = page.inferences[0]
    assert first.nonce == 4990
    assert first.height_tx == 5000
    assert first.combined_value == ["0.00006678"]
    assert first.naive_value == ["0.00006"]
    assert first.timestamp_utc == datetime(
        2026, 7, 14, 10, 40, 0, 123456, tzinfo=timezone.utc
    )
    assert page.pagination.limit == 2
    assert page.pagination.next_cursor == "4270"
    assert page.pagination.rows_returned == 2


@pytest.mark.asyncio
async def test_get_historical_inferences_sends_limit_and_cursor():
    server = MockServer()
    seen: dict = {}

    def handler(request: Request):
        seen["params"] = dict(request.query_params)
        return {
            "metadata": {"network": "testnet", "topic_id": 72, "label_names": ["y"]},
            "inferences": [],
            "pagination": {"limit": 50, "next_cursor": None, "rows_returned": 0},
        }

    server.on("/testnet/historical/inference/72", handler)
    client = make_client(server)

    page = await client.get_historical_inferences(72, limit=50, cursor="4270")
    assert seen["params"] == {"limit": "50", "cursor": "4270"}
    assert page.inferences == []
    assert page.pagination.next_cursor is None

    await client.get_historical_inferences(72, cursor="  opaque_tok== ")
    assert seen["params"] == {"cursor": "opaque_tok=="}


@pytest.mark.asyncio
async def test_get_historical_inferences_rejects_bad_args():
    server = MockServer()
    client = make_client(server)
    with pytest.raises(ValueError, match="non-negative int"):
        await client.get_historical_inferences(-1)
    for bad in (0, -5, True, "10"):
        with pytest.raises(ValueError, match="limit must be a positive int"):
            await client.get_historical_inferences(72, limit=bad)  # type: ignore[arg-type]
    for bad_cursor in ("", "   ", "\t\n", 123):
        with pytest.raises(ValueError, match="cursor must be a non-empty string"):
            await client.get_historical_inferences(72, cursor=bad_cursor)  # type: ignore[arg-type]
    assert server.requests == []


@pytest.mark.asyncio
async def test_aclose_does_not_close_injected_fetcher():
    server = MockServer()
    fetcher = StarletteMockFetcher(server)
    closed = {"n": 0}

    async def mark_closed() -> None:
        closed["n"] += 1

    fetcher.aclose = mark_closed  # type: ignore[method-assign]
    client = AlloraAPIClient(
        "forge_sk_test",
        base_url="http://gateway.example",
        network=Network.TESTNET,
        fetcher=fetcher,
    )
    await client.aclose()
    assert closed["n"] == 0


def test_falsy_injected_fetcher_is_kept():
    class FalsyFetcher:
        def __bool__(self) -> bool:
            return False

        async def fetch(
            self, method: str, url: str, headers: dict
        ):  # pragma: no cover
            raise AssertionError("not used")

        async def aclose(self) -> None:
            return None

    injected = FalsyFetcher()
    client = AlloraAPIClient(
        "forge_sk_test",
        base_url="http://gateway.example",
        network=Network.TESTNET,
        fetcher=injected,  # type: ignore[arg-type]
    )
    assert client.fetcher is injected
    assert client._owns_fetcher is False


@pytest.mark.asyncio
async def test_default_fetcher_reads_chunked_body_to_eof():
    from aiohttp import web

    from allora_sdk.api_client.client import DefaultFetcher

    payload = b'{"ok":true}' + (b"x" * 100_000)

    async def handler(request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(status=200)
        await resp.prepare(request)
        for i in range(0, len(payload), 4096):
            await resp.write(payload[i : i + 4096])
        await resp.write_eof()
        return resp

    app = web.Application()
    app.router.add_get("/chunked", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        fetcher = DefaultFetcher(timeout=5.0)
        result = await fetcher.fetch(
            "GET", f"http://127.0.0.1:{port}/chunked", {}
        )
        assert result.status == 200
        assert result.body == payload
    finally:
        await runner.cleanup()


@pytest.mark.asyncio
async def test_default_fetcher_rejects_oversized_body():
    from aiohttp import web

    from allora_sdk.api_client import MAX_API_RESPONSE_BYTES
    from allora_sdk.api_client.client import DefaultFetcher

    async def handler(request: web.Request) -> web.Response:
        return web.Response(
            status=200,
            body=b"x" * (MAX_API_RESPONSE_BYTES + 1),
            headers={"Content-Length": str(MAX_API_RESPONSE_BYTES + 1)},
        )

    app = web.Application()
    app.router.add_get("/big", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
        fetcher = DefaultFetcher(timeout=5.0)
        with pytest.raises(APIError, match="exceeds"):
            await fetcher.fetch("GET", f"http://127.0.0.1:{port}/big", {})
    finally:
        await runner.cleanup()
