# Forge API client (Python)

The HTTP API client talks to the **Forge API Gateway**. Public types are the
native gateway wire shapes (aligned with Go) — see
[`FORGE_API_RESPONSE_SHAPES.md`](./FORGE_API_RESPONSE_SHAPES.md).

## Public API

- `get_all_topics()` → `list[Topic]`
- `get_topic(topic_id)` → `Topic` (catalog scan + best-effort `latest_network_inference`)
- `get_network_inference(topic_id)` → `NetworkInference`
- `get_historical_inferences(topic_id, *, limit=None, cursor=None)` → `HistoricalInferencesPage`

### `Topic`

Gateway catalog fields: `id`, `creator`, `metadata`, `loss_method`,
`epoch_last_ended`, `epoch_length`, `ground_truth_lag`,
`worker_submission_window`, `created_at`. Optional client-attached
`latest_network_inference`.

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

## Errors

All errors subclass `APIError`, which subclasses `AlloraAPIError`. `APIError.code` is the gateway's machine-readable error code, or `None`.

| Gateway status | Error |
|----------------|-------|
| 402 | `InsufficientBalanceError` |
| 404 from `get_network_inference` / `get_historical_inferences` | `TopicNotFoundError` (with `topic_id`) when the body's `code` is `topic_not_found` or absent; other codes (`network_not_enabled`, `invalid_network`, `network_not_supported`, `invalid_topic_id`) give `APIError` |
| 429 | `RateLimitError` (`retry_after` seconds from `Retry-After`, else the body's `retry_after`, or `None`) |
| other non-2xx, including 401 and a 404 from `/topics` (disabled or invalid network) | `APIError` (`status_code`, `message`, `body`) |

Transport failures and unusable 200 bodies raise `APIError` too.
`get_topic` also raises `TopicNotFoundError` when the id is not in the catalog.

See the README “Allora API Client” section for constructor defaults and
`forge_sk_…` keys.
