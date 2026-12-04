# AGENTS.md

Guidance for coding agents working in this repository.

## Reports

Prefer writing investigation, long-run, and ad-hoc test reports to `.reports/` (gitignored). Do not commit report artifacts or create a tracked `reports/` directory.

## Dependencies & Runbooks

Cross-service upstream and downstream dependencies for this repository are tracked in `allora-network/service-dependency-runbooks` (`allora-sdk-py.md`).

- Before changing any public API, schema, event, proto, auth, secret, config, or deployment contract, read `allora-network/service-dependency-runbooks/allora-sdk-py.md` (and any operational runbooks in this repository).
- If a change adds, removes, or alters an upstream/downstream dependency or cross-service contract, you **must** update `allora-network/service-dependency-runbooks` in the same piece of work.
- If a change alters how this service is deployed, operated, migrated, or recovered, you **must** update this repository's runbooks in the same PR.
