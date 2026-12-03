# Forge API client (Python)

The HTTP API client talks to the **Forge API Gateway**. Public types are the
native gateway wire shapes (aligned with Go) — see
[`FORGE_API_RESPONSE_SHAPES.md`](./FORGE_API_RESPONSE_SHAPES.md).

## Public API

- `get_all_topics()` → `list[Topic]`
- `get_topic(topic_id)` → `Topic` (catalog lookup)
- `get_network_inference(topic_id)` → `NetworkInference`
- `get_historical_inferences(topic_id, *, limit=None, cursor=None)` → `HistoricalInferencesPage`

### `Topic`

Gateway catalog fields: `id`, `creator`, `metadata`, `loss_method`,
`epoch_last_ended`, `epoch_length`, `ground_truth_lag`,
`worker_submission_window`, `created_at`.

### `NetworkInference`

Flat gateway JSON decoded as-is (combined/naive labeled values, normalized +
raw inference, confidence intervals).
Prefer `network_inference_normalized` for human-readable prices. Empty or
sparse payloads are still returned as a `NetworkInference` with defaults.

### `HistoricalInferencesPage`

One page of past network inferences, newest first: `metadata` (`network`,
`topic_id`, `label_names`, `outlier_resistant`), `inferences` (each with
`timestamp_utc`, `height_tx`, `nonce`, and `combined_value` / `naive_value`
aligned with `metadata.label_names`) and `pagination` (`limit`,
`next_cursor`, `rows_returned`).

```python
cursor = None
while True:
    page = await client.get_historical_inferences(72, limit=500, cursor=cursor)
    for row in page.inferences:
        ...
    cursor = page.pagination.next_cursor
    if cursor is None:
        break
```

Historical access needs a minimum account balance.

## Retries

Off by default. Opt in with a `Backoff` (same semantics as the Go SDK's
`WithBackoff` / `WithDefaultBackoff`):

```python
from allora_sdk.api_client import AlloraAPIClient, Backoff

client = AlloraAPIClient("forge_sk_…", backoff=Backoff.default())
# or: backoff=Backoff(base_delay=0.5, max_delay=10.0, jitter=0.2)
```

- Only idempotent requests are retried (every client call is a GET), at most
  5 attempts in total.
- Retried: 408, 429, every 5xx, and transient transport errors (connection
  refused or reset, server disconnect, timeouts). Never retried: 401, 402,
  404 and other 4xx.
- The wait starts at `base_delay`, doubles after each retry, is scaled by a
  random factor in `[max(0, 1 - jitter), 1 + jitter]`, and is then capped at
  `max_delay`.
- A valid `Retry-After` header (seconds or HTTP date, including `0` or past
  dates clamped to `0`), or else the body's `retry_after`, replaces the wait
  (also scaled by the same jitter factor) and may exceed `max_delay`.
- `timeout` bounds the whole call (attempts plus retry waits): each attempt
  receives only the remaining budget, and no wait or retry is started past
  `timeout`.
- Cancelling the task stops retrying at once. After the last attempt you get
  the same typed error as without retries.

The retry loop lives in `BackoffFetcher`, which wraps any `Fetcher`; the
client wraps its fetcher (default or custom) when `backoff` is set.

## Errors

Gateway, transport, and response-decoding errors subclass `APIError` (which subclasses `AlloraAPIError`). `APIError.code` is the gateway's machine-readable error code, or `None`. Invalid local arguments (API key, network, `topic_id`, `limit`, or `cursor`) raise `ValueError` before any HTTP call. Import gateway error classes (including `InsufficientBalanceError`) from `allora_sdk.api_client` (distinct from `allora_sdk.rpc_client.tx_manager.InsufficientBalanceError`).

| Gateway status | Error |
|----------------|-------|
| 402 | `InsufficientBalanceError` |
| 404 from `get_network_inference` / `get_historical_inferences` | `TopicNotFoundError` (with `topic_id`) when the body's `code` is `topic_not_found`; absent or other codes (`network_not_enabled`, `invalid_network`, `network_not_supported`, `invalid_topic_id`) give `APIError` |
| 429 | `RateLimitError` (`retry_after` seconds from `Retry-After` (seconds or HTTP-date), else the body's `retry_after` when absent or unparseable, or `None`) |
| other non-2xx, including 401 and a 404 from `/topics` (disabled or invalid network) | `APIError` (`status_code`, `message`, `body`) |

Transport failures and unusable 200 bodies raise `APIError` too.
`get_topic` also raises `TopicNotFoundError` when the id is not in the catalog.

See the README “Allora API Client” section for constructor defaults and
`forge_sk_…` keys.
