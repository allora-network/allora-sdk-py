"""Behavioral tests for shared client/transport ownership and multi-topic serialization."""

from __future__ import annotations

import asyncio
import signal
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest
from cosmpy.aerial.wallet import LocalWallet

from allora_sdk.rpc_client.client import AlloraRPCClient
from allora_sdk.rpc_client.config import AlloraNetworkConfig, AlloraWalletConfig
from allora_sdk.rpc_client.protos.cosmos.auth.v1beta1 import BaseAccount, QueryAccountInfoResponse
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import QueryBalanceResponse
from allora_sdk.rpc_client.protos.cosmos.base.abci.v1beta1 import TxResponse
from allora_sdk.rpc_client.protos.cosmos.base.v1beta1 import Coin as ProtoCoin
from allora_sdk.rpc_client.protos.cosmos.tx.v1beta1 import BroadcastTxResponse, GetTxResponse
from allora_sdk.rpc_client.protos.cosmos.bank.v1beta1 import MsgSend
from allora_sdk.rpc_client.tx_manager import FeeTier, TxManager
from allora_sdk.worker import AlloraWorker


class _FakeGRPCChannel:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeEvents:
    def __init__(self) -> None:
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


@dataclass
class _LaggingChain:
    """Fake Cosmos chain whose auth_client.account_info lags behind committed txs."""

    initial_seq: int = 10
    lag_reads: int = 100

    def __post_init__(self) -> None:
        self.broadcast_seqs: list[int] = []
        self.landed: dict[str, TxResponse] = {}
        self._counter = 0

    async def account(self, _req: Any) -> Any:
        return SimpleNamespace(account=None)

    async def account_info(self, req: Any) -> QueryAccountInfoResponse:
        # Deliberately return stale sequence to verify TxManager owns monotonic sequencing.
        return QueryAccountInfoResponse(
            info=BaseAccount(address=req.address, account_number=42, sequence=self.initial_seq)
        )

    async def balance(self, _req: Any) -> QueryBalanceResponse:
        return QueryBalanceResponse(balance=ProtoCoin(denom="uallo", amount=str(10**18)))

    async def broadcast_tx(self, req: Any) -> BroadcastTxResponse:
        from cosmpy.protos.cosmos.tx.v1beta1.tx_pb2 import TxRaw, AuthInfo

        tx_raw = TxRaw()
        tx_raw.ParseFromString(req.tx_bytes)
        auth_info = AuthInfo()
        auth_info.ParseFromString(tx_raw.auth_info_bytes)
        seq = int(auth_info.signer_infos[0].sequence)

        self.broadcast_seqs.append(seq)
        # Simulate slight async overlap window before inclusion.
        await asyncio.sleep(0.01)
        self._counter += 1
        tx_hash = f"HASH_{self._counter:04d}"
        resp = TxResponse(code=0, txhash=tx_hash, raw_log="", gas_used=50000, gas_wanted=100000)
        self.landed[tx_hash] = resp
        return BroadcastTxResponse(tx_response=resp)

    async def get_tx(self, req: Any) -> GetTxResponse:
        return GetTxResponse(tx_response=self.landed.get(req.hash))


@pytest.mark.asyncio
async def test_shared_transport_is_not_closed_by_borrowing_clients() -> None:
    shared_grpc = _FakeGRPCChannel()
    shared_events = _FakeEvents()
    net = AlloraNetworkConfig.testnet()

    clients = [
        AlloraRPCClient(
            wallet=AlloraWalletConfig(wallet=LocalWallet.generate(prefix="allo")),
            network=net,
            grpc_channel=shared_grpc,  # type: ignore[arg-type]
            events=shared_events,  # type: ignore[arg-type]
        )
        for _ in range(5)
    ]

    for c in clients:
        assert c.grpc_client is shared_grpc
        assert c.events is shared_events
        await c.close()

    assert not shared_grpc.closed, "borrowing client must not close shared gRPC channel"
    assert not shared_events.stopped, "borrowing client must not stop shared WebSocket subscriber"


def test_worker_factories_accept_injected_client_and_reject_mismatched_wallet() -> None:
    wallet_a = LocalWallet.generate(prefix="allo")
    wallet_b = LocalWallet.generate(prefix="allo")
    client = AlloraRPCClient(
        wallet=AlloraWalletConfig(wallet=wallet_a),
        network=AlloraNetworkConfig.testnet(),
        grpc_channel=_FakeGRPCChannel(),  # type: ignore[arg-type]
        events=_FakeEvents(),  # type: ignore[arg-type]
    )

    workers = [
        AlloraWorker.inferer(
            run=lambda _ctx: {"btc": 0.01},
            client=client,
            topic_id=tid,
            show_banner=False,
            install_signal_handlers=False,
            auto_fund=False,
        )
        for tid in (92, 93, 94, 95, 96)
    ]
    assert all(w.client is client for w in workers)
    assert all(w.address == str(wallet_a.address()) for w in workers)
    assert all(w.install_signal_handlers is False for w in workers)

    with pytest.raises(ValueError, match="does not match injected client"):
        AlloraWorker.inferer(
            run=lambda _ctx: 1.0,
            wallet=AlloraWalletConfig(wallet=wallet_b),
            client=client,
            topic_id=92,
        )


@pytest.mark.asyncio
async def test_single_tx_manager_serializes_concurrent_topics_with_monotonic_sequences() -> None:
    wallet = LocalWallet.generate(prefix="allo")
    chain = _LaggingChain(initial_seq=10)
    mgr = TxManager(
        wallet=wallet,
        tx_client=chain,  # type: ignore[arg-type]
        auth_client=chain,  # type: ignore[arg-type]
        bank_client=chain,  # type: ignore[arg-type]
        feemarket_client=None,
        config=AlloraNetworkConfig.testnet(use_dynamic_gas_price=False),
        query_interval_secs=0,
        simulate_gas_from_start=False,
    )

    async def send_one(idx: int) -> str:
        pending = await mgr.submit_transaction(
            type_url="/cosmos.bank.v1beta1.MsgSend",
            msgs=[MsgSend(from_address=str(wallet.address()), to_address=str(wallet.address()))],
            fee_tier=FeeTier.STANDARD,
        )
        resp = await pending.wait()
        return resp.txhash

    hashes = await asyncio.gather(*(send_one(i) for i in range(5)))
    assert len(hashes) == 5
    assert chain.broadcast_seqs == [10, 11, 12, 13, 14]


def test_install_signal_handlers_false_preserves_caller_sigint_handler() -> None:
    wallet = LocalWallet.generate(prefix="allo")
    client = AlloraRPCClient(
        wallet=AlloraWalletConfig(wallet=wallet),
        network=AlloraNetworkConfig.testnet(),
        grpc_channel=_FakeGRPCChannel(),  # type: ignore[arg-type]
        events=_FakeEvents(),  # type: ignore[arg-type]
    )
    worker = AlloraWorker.inferer(
        run=lambda _ctx: 1.0,
        client=client,
        topic_id=92,
        install_signal_handlers=False,
    )

    sentinel = lambda _sig, _frame: None  # noqa: E731
    prev = signal.getsignal(signal.SIGINT)
    signal.signal(signal.SIGINT, sentinel)
    try:
        from allora_sdk.utils import Context

        worker._setup_signal_handlers(Context())
        assert signal.getsignal(signal.SIGINT) is sentinel
    finally:
        signal.signal(signal.SIGINT, prev)
