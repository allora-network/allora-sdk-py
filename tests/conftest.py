"""Shared pytest configuration for allora-sdk-py tests."""

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip `faucet_e2e` tests unless the -m expression names them.

    Each one spends a real testnet faucet payout, and ALLORA_API_KEY is also set
    for the integration tests, so a key in the environment is not enough to opt in.
    """
    if "faucet_e2e" in (config.option.markexpr or ""):
        return
    skip = pytest.mark.skip(reason="spends a testnet faucet payout; run with -m faucet_e2e")
    for item in items:
        if "faucet_e2e" in item.keywords:
            item.add_marker(skip)
