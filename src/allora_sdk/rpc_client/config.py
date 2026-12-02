import logging
import os
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlparse
from cosmpy.aerial.config import NetworkConfig
from cosmpy.aerial.wallet import Wallet

logger = logging.getLogger("allora_sdk")

# Forge hosts the testnet faucet (under /api/v1/faucet). The standalone faucet
# service that `faucet_url` pointed at has been retired.
DEFAULT_FORGE_URL = "https://forge.allora.network"
TESTNET_CHAIN_ID = "allora-testnet-1"


@dataclass
class AlloraWalletConfig:
    """
    Configuration for Allora wallet access.

    At least one of the following must be provided:
    - private_key: Hex-encoded private key string.
    - mnemonic: Mnemonic phrase string.
    - mnemonic_file: Path to a file containing the mnemonic phrase.
    - wallet: An existing wallet instance. This is the abstract cosmpy ``Wallet``
      (not only ``LocalWallet``), so a custodial/remote-signing implementation
      (e.g. a Privy-backed wallet that never materializes the private key) can be
      injected here. When set, it takes precedence and ``private_key`` /
      ``mnemonic`` / ``mnemonic_file`` are IGNORED (there is no fallback chain —
      the injected wallet is used as-is).

    The address prefix can also be specified (default is "allo").
    """
    private_key: Optional[str] = None
    mnemonic: Optional[str] = None
    mnemonic_file: Optional[str] = None
    wallet: Optional[Wallet] = None
    prefix: str = "allo"

    @classmethod
    def from_env(cls, env_prefix: str | None = None) -> 'AlloraWalletConfig':
        return cls(
            private_key=os.getenv((env_prefix or "") + "PRIVATE_KEY"),
            mnemonic=os.getenv((env_prefix or "") + "MNEMONIC"),
            mnemonic_file=os.getenv((env_prefix or "") + "MNEMONIC_FILE"),
            prefix=os.getenv((env_prefix or "") + "ADDRESS_PREFIX", "allo"),
        )

    def __post_init__(self):
        if (
            self.private_key is None and
            self.mnemonic is None and
            self.mnemonic_file is None and
            self.wallet is None
        ):
            raise ValueError("No wallet credentials provided")


@dataclass
class AlloraNetworkConfig:
    """Configuration for Allora blockchain networks."""

    chain_id: str
    url: str
    websocket_url: Optional[str] = None
    fee_denom: str = "uallo"
    fee_minimum_gas_price: float = 10.0
    # Deprecated and ignored: the standalone faucet it pointed at is retired.
    faucet_url: Optional[str] = None
    use_dynamic_gas_price: bool = True
    dynamic_gas_price_default_multiplier: float = 3.0
    gas_price_cache_ttl_secs: int = 30
    congestion_aware_fees: bool = False
    query_timeout_secs: int = 10
    grpc_max_connection_age_secs: int = 1800
    grpc_drain_window_secs: int = 5
    # Websocket subscription tuning (previously only settable by constructing
    # AlloraWebsocketSubscriber directly). event_recv_timeout_secs bounds a single
    # recv(); max_event_silence_secs gates the deaf-subscription watchdog (force a
    # reconnect+resubscribe after this long with no message). Defaults match the
    # subscriber's own, so behavior is unchanged unless overridden. Raise
    # max_event_silence_secs for subscriptions that are legitimately idle
    # longer, or set it to None/0 to disable the watchdog entirely.
    event_recv_timeout_secs: float = 30.0
    max_event_silence_secs: "float | None" = 60.0
    # Subscribe to NewBlockHeader alongside the caller's queries purely to keep
    # traffic on the wire. Without it, a subscription filtered server-side to
    # one topic is silent between events, and the watchdog above cannot tell a
    # quiet subscription from a deaf connection -- so it reconnects a healthy
    # socket, and an event arriving mid-reconnect is lost.
    websocket_heartbeat: bool = True
    # Forge base URL whose /api/v1/faucet routes the worker uses to fund a
    # low-balance testnet wallet. None disables auto-funding.
    forge_url: Optional[str] = None

    def __post_init__(self):
        if self.faucet_url:
            logger.warning(
                "AlloraNetworkConfig.faucet_url is deprecated and ignored: the standalone faucet "
                "is retired. Testnet funding now uses the Forge faucet; set forge_url instead "
                f"(default {DEFAULT_FORGE_URL})."
            )
        if self.forge_url:
            cleaned = self.forge_url.strip().rstrip("/") or None
            self.forge_url = validate_forge_url(cleaned) if cleaned else None

        # Same invariants the subscriber enforces — fail fast at config
        # construction rather than when the websocket loop starts.
        if self.event_recv_timeout_secs <= 0:
            raise ValueError(
                f"event_recv_timeout_secs must be > 0, got {self.event_recv_timeout_secs!r}"
            )
        # None/0 disables the watchdog; anything else at or below the recv
        # timeout would trip it every idle cycle, so that stays an error.
        if self.max_event_silence_secs is not None and self.max_event_silence_secs != 0:
            if self.max_event_silence_secs <= self.event_recv_timeout_secs:
                raise ValueError(
                    "max_event_silence_secs must be greater than event_recv_timeout_secs, "
                    "or None/0 to disable the watchdog "
                    f"({self.max_event_silence_secs!r} <= {self.event_recv_timeout_secs!r})"
                )

    @classmethod
    def testnet(
        cls,
        chain_id="allora-testnet-1",
        url="grpc+https://allora-grpc.testnet.allora.network:443",
        websocket_url="wss://allora-rpc.testnet.allora.network/websocket",
        faucet_url: Optional[str] = None,
        fee_denom="uallo",
        fee_minimum_gas_price=10.0,
        use_dynamic_gas_price=True,
        dynamic_gas_price_default_multiplier=3.0,
        gas_price_cache_ttl_secs=30,
        congestion_aware_fees=False,
        grpc_max_connection_age_secs=1800,
        grpc_drain_window_secs=5,
        event_recv_timeout_secs=30.0,
        max_event_silence_secs: "float | None" = 60.0,
        websocket_heartbeat=True,
        forge_url: Optional[str] = DEFAULT_FORGE_URL,
    ) -> 'AlloraNetworkConfig':
        return cls(
            chain_id=chain_id,
            url=url,
            websocket_url=websocket_url,
            forge_url=forge_url,
            faucet_url=faucet_url,
            fee_denom=fee_denom,
            fee_minimum_gas_price=fee_minimum_gas_price,
            use_dynamic_gas_price=use_dynamic_gas_price,
            dynamic_gas_price_default_multiplier=dynamic_gas_price_default_multiplier,
            gas_price_cache_ttl_secs=gas_price_cache_ttl_secs,
            congestion_aware_fees=congestion_aware_fees,
            grpc_max_connection_age_secs=grpc_max_connection_age_secs,
            grpc_drain_window_secs=grpc_drain_window_secs,
            event_recv_timeout_secs=event_recv_timeout_secs,
            max_event_silence_secs=max_event_silence_secs,
            websocket_heartbeat=websocket_heartbeat,
        )

    @classmethod
    def mainnet(
        cls,
        chain_id="allora-mainnet-1",
        url="grpc+https://allora-grpc.mainnet.allora.network:443",
        websocket_url="wss://allora-rpc.mainnet.allora.network/websocket",
        fee_denom="uallo",
        fee_minimum_gas_price=250_000_000.0,
        use_dynamic_gas_price=True,
        dynamic_gas_price_default_multiplier=3.0,
        gas_price_cache_ttl_secs=30,
        congestion_aware_fees=False,
        grpc_max_connection_age_secs=1800,
        grpc_drain_window_secs=5,
        event_recv_timeout_secs=30.0,
        max_event_silence_secs: "float | None" = 60.0,
        websocket_heartbeat=True,
    ) -> 'AlloraNetworkConfig':
        return cls(
            chain_id=chain_id,
            url=url,
            websocket_url=websocket_url,
            fee_denom=fee_denom,
            fee_minimum_gas_price=fee_minimum_gas_price,
            use_dynamic_gas_price=use_dynamic_gas_price,
            dynamic_gas_price_default_multiplier=dynamic_gas_price_default_multiplier,
            gas_price_cache_ttl_secs=gas_price_cache_ttl_secs,
            congestion_aware_fees=congestion_aware_fees,
            grpc_max_connection_age_secs=grpc_max_connection_age_secs,
            grpc_drain_window_secs=grpc_drain_window_secs,
            event_recv_timeout_secs=event_recv_timeout_secs,
            max_event_silence_secs=max_event_silence_secs,
            websocket_heartbeat=websocket_heartbeat,
        )

    @classmethod
    def local(
        cls,
        chain_id="localnet",
        websocket_url="ws://localhost:26657/websocket",
        fee_denom="uallo",
        fee_minimum_gas_price=1.0,
        use_dynamic_gas_price=False,
        dynamic_gas_price_default_multiplier=3.0,
        gas_price_cache_ttl_secs=30,
        congestion_aware_fees=False,
        query_timeout_secs=30,
        grpc_max_connection_age_secs=1800,
        grpc_drain_window_secs=5,
        port: int = 9090,
        url: str | None = None,
        event_recv_timeout_secs=30.0,
        max_event_silence_secs: "float | None" = 60.0,
        websocket_heartbeat=True,
    ) -> 'AlloraNetworkConfig':
        return cls(
            chain_id=chain_id,
            url=url or f"grpc+http://localhost:{port}",
            websocket_url=websocket_url,
            fee_denom=fee_denom,
            fee_minimum_gas_price=fee_minimum_gas_price,
            use_dynamic_gas_price=use_dynamic_gas_price,
            dynamic_gas_price_default_multiplier=dynamic_gas_price_default_multiplier,
            gas_price_cache_ttl_secs=gas_price_cache_ttl_secs,
            congestion_aware_fees=congestion_aware_fees,
            query_timeout_secs=query_timeout_secs,
            grpc_max_connection_age_secs=grpc_max_connection_age_secs,
            grpc_drain_window_secs=grpc_drain_window_secs,
            event_recv_timeout_secs=event_recv_timeout_secs,
            max_event_silence_secs=max_event_silence_secs,
            websocket_heartbeat=websocket_heartbeat,
        )

    @classmethod
    def from_env(cls, env_prefix: str | None = None) -> 'AlloraNetworkConfig':
        """Build a config from environment variables.

        ``FORGE_URL`` sets the Forge base URL used for testnet auto-funding. When
        it is unset and ``CHAIN_ID`` is ``allora-testnet-1``, it defaults to
        ``DEFAULT_FORGE_URL``; other chains get no faucet. ``FAUCET_URL`` named the
        retired standalone faucet and is ignored with a warning.
        """
        prefix = env_prefix or ""
        chain_id = require_env(prefix + "CHAIN_ID")
        return cls(
            chain_id=chain_id,
            url=require_env(prefix + "RPC_ENDPOINT"),
            websocket_url=require_env(prefix + "WEBSOCKET_ENDPOINT"),
            forge_url=_forge_url_from_env(prefix, chain_id),
            fee_denom=require_env((env_prefix or "") + "FEE_DENOM"),
            fee_minimum_gas_price=_env_float((env_prefix or "") + "FEE_MIN_GAS_PRICE", required=True),
            event_recv_timeout_secs=_env_float((env_prefix or "") + "EVENT_RECV_TIMEOUT_SECS", 30.0),
            max_event_silence_secs=_env_float((env_prefix or "") + "MAX_EVENT_SILENCE_SECS", 60.0),
            websocket_heartbeat=_env_bool((env_prefix or "") + "WEBSOCKET_HEARTBEAT", True),
        )

    def to_cosmpy_config(self) -> NetworkConfig:
        return NetworkConfig(
            chain_id=self.chain_id,
            url=self.url,
            fee_minimum_gas_price=self.fee_minimum_gas_price,
            fee_denomination=self.fee_denom,
            staking_denomination=self.fee_denom
        )



_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_forge_url(url: str) -> str:
    """Normalize ``url`` and require HTTPS (or loopback HTTP) without query, params, fragment, or userinfo."""
    cleaned = url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("forge_url must be a valid URL with a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("forge_url must not contain userinfo (username or password)")
    if parsed.params or parsed.query or parsed.fragment or any(ch in cleaned for ch in ("?", "#", ";")):
        raise ValueError("forge_url must not contain query, params, or fragment components")
    if scheme == "https":
        return cleaned
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError(
        "forge_url must use https:// (http:// is allowed only for localhost, 127.0.0.1, or ::1)"
    )


def _forge_url_from_env(prefix: str, chain_id: str) -> Optional[str]:
    """FORGE_URL if set; the default Forge URL on testnet; otherwise None. Warns about a leftover FAUCET_URL."""
    legacy = (os.getenv(prefix + "FAUCET_URL") or "").strip()
    if legacy:
        logger.warning(
            f"{prefix}FAUCET_URL is ignored: the standalone faucet is retired. Testnet funding "
            f"now uses the Forge faucet; set {prefix}FORGE_URL to override the Forge base URL "
            f"(default {DEFAULT_FORGE_URL})."
        )
    forge_url = (os.getenv(prefix + "FORGE_URL") or "").strip()
    if forge_url:
        return forge_url
    return DEFAULT_FORGE_URL if chain_id == TESTNET_CHAIN_ID else None


def _env_bool(name: str, default: "bool | None" = None) -> "bool | None":
    """Read a boolean env var, raising on unrecognised values.

    Returning False for anything unrecognised would let a typo silently flip a
    safety-relevant knob with no signal, so only the known spellings are
    accepted. Blank counts as unset, matching _env_float: a k8s manifest that
    renders `value: ""` for an unconfigured knob must not be an error.
    """
    value = os.getenv(name)
    if value is None or not value.strip():
        return default

    normalized = value.strip().lower()
    if normalized in ("1", "true", "yes"):
        return True
    if normalized in ("0", "false", "no"):
        return False

    raise ValueError(
        f"environment variable {name} must be one of true/false/1/0/yes/no (case-insensitive), got {value!r}"
    )


def _env_float(name: str, default: float | None = None, required: bool = False) -> float:
    """Read a float env var, treating blank as unset and naming the variable on error.

    k8s manifests render `value: ""` for unconfigured knobs, so a bare float("")
    would both crash on an empty value and hide which variable was at fault.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        if required or default is None:
            raise RuntimeError(f"environment variable {name} is required")
        return default
    try:
        return float(raw)
    except ValueError:
        raise RuntimeError(f"environment variable {name} must be a number, got {raw!r}") from None


def require_env(name: str) -> str:
    value = os.getenv(name)
    if value is None:
        raise RuntimeError(f"environment variable {name} is required")
    return value
