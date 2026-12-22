"""Shared pytest configuration for allora-sdk-py tests."""

from __future__ import annotations

import os

import pytest


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Skip live ``faucet_e2e`` tests unless explicitly opted in.

    Opt in with ``RUN_FAUCET_E2E=1`` or ``pytest -m faucet_e2e``.
    """
    markexpr = (config.option.markexpr or "").strip()
    if os.getenv("RUN_FAUCET_E2E") == "1" or markexpr == "faucet_e2e":
        return

    skip = pytest.mark.skip(reason="spends a testnet faucet payout; run with RUN_FAUCET_E2E=1 or -m faucet_e2e")
    for item in items:
        if "faucet_e2e" in item.keywords:
            item.add_marker(skip)
