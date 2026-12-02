"""Public models for the Forge API Gateway client (native wire shapes)."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import List, Optional, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Network(str, Enum):
    """Gateway path segment (not a Cosmos chain id)."""

    TESTNET = "testnet"
    MAINNET = "mainnet"
    OFFCHAIN = "offchain"


def _list_null_placeholder(model: type[BaseModel], field_name: str) -> object:
    """Zero value for a null list element (Go encoding/json element zero)."""
    field = model.model_fields.get(field_name)
    if field is None:
        return {}
    origin = get_origin(field.annotation)
    args = get_args(field.annotation)
    if origin is list and args:
        elem = args[0]
        if elem is str:
            return ""
        if isinstance(elem, type) and issubclass(elem, BaseModel):
            return {}
    return {}


class _WireModel(BaseModel):
    """Gateway wire decode: ignore unknowns; JSON null behaves like an absent key (Go)."""

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _drop_nulls(cls, data: object) -> object:
        """JSON null → absent key; null list elements → element zero (preserve positions)."""
        if not isinstance(data, dict):
            return data
        cleaned: dict = {}
        for key, value in data.items():
            if value is None:
                continue
            if isinstance(value, list):
                placeholder = _list_null_placeholder(cls, key)
                cleaned[key] = [
                    placeholder if item is None else item for item in value
                ]
            else:
                cleaned[key] = value
        return cleaned


def _normalize_optional_datetime(value: Optional[datetime]) -> Optional[datetime]:
    """Map Go zero-time to None; treat naive RFC3339-ish values as UTC."""
    if value is None:
        return None
    if (value.year, value.month, value.day) == (1, 1, 1):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


class LabeledValue(_WireModel):
    """One label entry in a network-inference bundle."""

    label_name: str = ""
    value: str = ""


class WorkerInference(_WireModel):
    """One worker's labeled values (inferer or forecaster)."""

    worker: str = ""
    values: List[LabeledValue] = Field(default_factory=list)


class NetworkInference(_WireModel):
    """Forge gateway inference payload — public type equals wire JSON."""

    network: str = ""
    topic_id: int = 0
    combined_value: List[LabeledValue] = Field(default_factory=list)
    naive_value: List[LabeledValue] = Field(default_factory=list)
    label_names: List[str] = Field(default_factory=list)
    nonce: int = 0
    extra_data: str = ""
    timestamp_ms: int = 0
    consensus_time: Optional[datetime] = None
    height_tx: int = 0
    inference_block_height: str = ""
    inferer_values: List[WorkerInference] = Field(default_factory=list)
    forecaster_values: List[WorkerInference] = Field(default_factory=list)
    cached_at: Optional[datetime] = None
    next_prediction_expected_at: Optional[datetime] = None
    is_stale: bool = False
    seconds_late: Optional[float] = None
    network_inference: str = ""
    network_inference_normalized: str = ""
    token_decimals: int = 0
    timestamp: int = 0
    confidence_interval_percentiles: List[str] = Field(default_factory=list)
    confidence_interval_percentiles_normalized: List[str] = Field(
        default_factory=list
    )
    confidence_interval_values: List[str] = Field(default_factory=list)
    confidence_interval_values_normalized: List[str] = Field(default_factory=list)

    @field_validator(
        "consensus_time",
        "cached_at",
        "next_prediction_expected_at",
        mode="after",
    )
    @classmethod
    def _normalize_datetimes(
        cls, value: Optional[datetime]
    ) -> Optional[datetime]:
        return _normalize_optional_datetime(value)


class Topic(_WireModel):
    """Forge gateway catalog entry — public type equals wire JSON.

    ``latest_network_inference`` is attached client-side by ``get_topic``
    (best-effort) and is not part of the gateway topics list payload.
    """

    id: int = 0
    creator: str = ""
    metadata: str = ""
    loss_method: str = ""
    epoch_last_ended: int = 0
    epoch_length: int = 0
    ground_truth_lag: int = 0
    worker_submission_window: int = 0
    created_at: Optional[datetime] = None
    latest_network_inference: Optional[NetworkInference] = None

    @field_validator("created_at", mode="after")
    @classmethod
    def _normalize_created_at(
        cls, value: Optional[datetime]
    ) -> Optional[datetime]:
        return _normalize_optional_datetime(value)


class TopicsResponse(_WireModel):
    """Gateway ``GET /{network}/topics`` envelope (decode-only)."""

    network: str = ""
    count: int = 0
    cached_at: Optional[datetime] = None
    topics: List[Topic] = Field(default_factory=list)

    @field_validator("cached_at", mode="after")
    @classmethod
    def _normalize_cached_at(
        cls, value: Optional[datetime]
    ) -> Optional[datetime]:
        return _normalize_optional_datetime(value)


class HistoricalInference(_WireModel):
    """One past network inference.

    ``combined_value`` and ``naive_value`` are aligned by position with the
    page's ``metadata.label_names``.
    """

    timestamp_utc: Optional[datetime] = None
    height_tx: int = 0
    nonce: int = 0
    combined_value: List[str] = Field(default_factory=list)
    naive_value: List[str] = Field(default_factory=list)

    @field_validator("timestamp_utc", mode="after")
    @classmethod
    def _normalize_timestamp_utc(
        cls, value: Optional[datetime]
    ) -> Optional[datetime]:
        return _normalize_optional_datetime(value)


class HistoricalMetadata(_WireModel):
    """Metadata shared by every row of a historical page."""

    network: str = ""
    topic_id: int = 0
    label_names: List[str] = Field(default_factory=list)
    outlier_resistant: bool = False


class HistoricalPagination(_WireModel):
    """Paging state of a historical page.

    Pass ``next_cursor`` as ``cursor`` to fetch the next (older) page. It is
    ``None`` on the last page.
    """

    limit: int = 0
    next_cursor: Optional[str] = None
    rows_returned: int = 0


class HistoricalInferencesPage(_WireModel):
    """Gateway ``GET /{network}/historical/inference/{topic_id}`` response.

    Rows are ordered newest first.
    """

    metadata: HistoricalMetadata = Field(default_factory=HistoricalMetadata)
    inferences: List[HistoricalInference] = Field(default_factory=list)
    pagination: HistoricalPagination = Field(default_factory=HistoricalPagination)
