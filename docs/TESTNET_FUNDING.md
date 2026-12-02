# Testnet funding

On `allora-testnet-1`, `AlloraWorker` can fund its own wallet from the Forge
testnet faucet. It checks the balance at startup and after each submission. When
the balance is below `FAUCET_REQUEST_BELOW_UALLO` (1e8 uallo, enough for roughly
a dozen worker submissions at testnet's default fee settings), it requests a
payout. Mainnet and local networks never request funds.

## What you need

- A Developer Portal API key (`forge_sk_…`). It is the same key that
  `AlloraAPIClient` uses. Get one at https://developer.allora.network.
  Pass it as `api_key=` to `AlloraWorker.inferer` / `.reputer` / `.forecaster`,
  or set `ALLORA_API_KEY`.
- A Forge base URL. `AlloraNetworkConfig.testnet()` uses
  `https://forge.allora.network`. Override it with `forge_url=` or, with
  `AlloraNetworkConfig.from_env()`, the `FORGE_URL` variable. Keys belong to one
  Forge environment, so the key must come from the same environment as the URL.

Without a key, the worker logs one warning that says how to get a key or how to
fund the wallet by hand at https://forge.allora.network/faucet, and keeps running.

`faucet_url` and `FAUCET_URL` pointed at the retired standalone faucet. They are
now ignored, with a warning.

## The request

```
POST {forge_url}/api/v1/faucet/requests
Authorization: Bearer forge_sk_…
Content-Type: application/json

{"address": "allo1…"}
```

## How the worker handles each answer

| Faucet answer | Worker behavior |
| --- | --- |
| 202 Accepted | Polls the balance every 10 s for up to 4 min and stops as soon as it rises. If the payout has not landed by then, it logs the request's status and checks again in 15 min. |
| 429 Too Many Requests | The user, address or network has used its allowance (1 per 24 h by default). Logs when the next request is allowed, taken from the response or from `GET /api/v1/faucet/status`, and waits until then. |
| 401 / 403 | Logs that the key was rejected and stops requesting for the life of the process. |
| 404 | The faucet is not enabled at that URL. Logs a warning and checks again in 1 h. |
| 503, other 5xx, network error | The faucet is unavailable, for example because its wallet is below its reserve. Logs a warning and checks again in 15 min. |
| Other 4xx | Logs the reason and stops requesting for the life of the process. |

None of these stop the worker or exit the process. Only a failure to read the
wallet balance raises, and the startup step that hit it is retried later.

## Live test

`tests/test_faucet_e2e.py` funds a freshly generated wallet through this step
and checks the on-chain balance. It spends one faucet payout per run, so it only
runs when selected explicitly:

```
ALLORA_API_KEY=forge_sk_… FORGE_URL=https://forge.allora.network pytest tests -m faucet_e2e
```

The `Faucet e2e` GitHub workflow runs it nightly and on demand, using the
`ALLORA_API_KEY` secret and the optional `FORGE_URL` secret.
