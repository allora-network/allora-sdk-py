"""Worker scheduling configuration resolved from arguments and the environment."""

import math
import os
from typing import Optional

SUBMISSION_JITTER_ENV = "SUBMISSION_JITTER"

# Opt-in random delay before the first submission for a nonce, spread across
# processes that all wake on the same window-open event. The SDK default is 0
# (off) so existing deployments keep their timing; the Allora off-chain node
# defaults to 5 seconds.
DEFAULT_SUBMISSION_JITTER_SECS = 0.0


def _env_float(name: str) -> Optional[float]:
    """Parse an optional float environment variable, naming it on failure."""
    value = os.getenv(name)
    if not value:
        return None
    try:
        return float(value)
    except ValueError as exc:
        raise ValueError(f"environment variable {name} must be float, got {value!r}") from exc


def resolve_submission_jitter_from_env(value: Optional[float] = None) -> float:
    """Resolve the worker's opt-in submission jitter in seconds.

    Args:
        value: Explicit setting. Wins over the environment, including when 0.

    Returns:
        ``value``, else ``$SUBMISSION_JITTER``, else
        ``DEFAULT_SUBMISSION_JITTER_SECS``.

    Raises:
        ValueError: If the resolved value is not a finite, non-negative number.
    """
    if value is None:
        value = _env_float(SUBMISSION_JITTER_ENV)
    if value is None:
        return DEFAULT_SUBMISSION_JITTER_SECS
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise ValueError(
            f"submission_jitter_secs must be a finite, non-negative number of seconds, got {value!r}"
        )
    return value
