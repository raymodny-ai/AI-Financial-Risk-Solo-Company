"""Pydantic schemas for unified market data bundles and HTTP feed ingestion."""
import re
from datetime import date
from enum import Enum
from typing import Any, Dict, List, Optional

import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator

SAFE_SYMBOL_RE = re.compile(r"^[A-Z0-9._-]{1,32}$")


def validate_safe_symbol(value: str) -> str:
    """Validate ticker/series identifier strictly to prevent path traversal."""
    cleaned = (value or "").strip().upper()
    if ".." in cleaned or not SAFE_SYMBOL_RE.match(cleaned):
        raise ValueError(f"非法的代码/序列标识符: {value!r}")
    return cleaned


class AssetClass(str, Enum):
    """Supported US-market asset classes."""

    STOCK = "STOCK"
    ETF = "ETF"
    PM_ETF = "PM_ETF"


class HorizonTag(str, Enum):
    """Target evaluation horizon tags."""

    ALLOCATION = "ALLOCATION"
    SWING = "SWING"


class FeedEvent(BaseModel):
    """Single news, filing, earnings, or macro calendar item."""

    doc_id: str
    date: date
    title: str
    summary: str = ""
    source: str = "UserFeed"
    event_type: str = "NEWS"
    impact_level: str = "MEDIUM"


class AssetMetadata(BaseModel):
    """Structured metadata for US stocks, ETFs, and precious metals ETFs."""

    symbol: str
    asset_class: AssetClass
    name: str = ""
    sector: str = ""

    fcf_negative_2y: bool = False
    debt_to_assets: Optional[float] = None
    audit_issue: bool = False
    sec_probe_or_restatement: bool = False
    late_filing: bool = False
    insider_net_sell_usd: Optional[float] = None
    next_earnings_date: Optional[date] = None

    benchmark_symbol: Optional[str] = None
    leverage_multiple: float = 1.0
    is_inverse: bool = False
    structure_type: Optional[str] = None
    expense_ratio: Optional[float] = None
    cr10_pct: Optional[float] = None
    top_holdings: Dict[str, float] = Field(default_factory=dict)
    constituents_earnings_within_5d_weight: Optional[float] = None

    spot_reference_symbol: Optional[str] = None
    holdings_tonnes_change_20d: Optional[float] = None
    cot_net_long_pctile: Optional[float] = None
    roll_cost_annual_pct: Optional[float] = None

    @field_validator("symbol")
    @classmethod
    def _check_symbol(cls, v: str) -> str:
        return validate_safe_symbol(v)

    @field_validator("benchmark_symbol", "spot_reference_symbol")
    @classmethod
    def _check_optional_symbol(cls, v: Optional[str]) -> Optional[str]:
        if v is None or not str(v).strip():
            return None
        return validate_safe_symbol(v)


class MarketDataBundle(BaseModel):
    """Complete input bundle passed into Department 1 and downstream agents."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    symbol: str
    asset_class: AssetClass
    bars: pd.DataFrame
    metadata: AssetMetadata
    events: List[FeedEvent] = Field(default_factory=list)
    macro_events: List[FeedEvent] = Field(default_factory=list)
    reference_series: Dict[str, pd.DataFrame] = Field(default_factory=dict)
    factors: Optional[pd.DataFrame] = None
    last_bar_date: Optional[date] = None
    expected_latest_session: Optional[date] = None
    is_stale: bool = False


class IngestBarRecord(BaseModel):
    """Single daily bar row for HTTP ingestion."""

    date: date
    open: float
    high: float
    low: float
    close: float
    adj_close: Optional[float] = None
    volume: float = 0.0
    nav: Optional[float] = None
    bid: Optional[float] = None
    ask: Optional[float] = None
    shares_outstanding: Optional[float] = None


class IngestFeedRequest(BaseModel):
    """HTTP feed push payload (POST /api/v1/risk/feeds/ingest)."""

    symbol: str
    asset_class: AssetClass
    bars: List[IngestBarRecord] = Field(default_factory=list)
    metadata: Optional[Dict[str, Any]] = None
    events: List[Dict[str, Any]] = Field(default_factory=list)
    reference_series: Dict[str, List[Dict[str, Any]]] = Field(default_factory=dict)
    macro_events: List[Dict[str, Any]] = Field(default_factory=list)

    @field_validator("symbol")
    @classmethod
    def _check_symbol(cls, v: str) -> str:
        return validate_safe_symbol(v)

    @field_validator("reference_series")
    @classmethod
    def _check_ref_keys(cls, v: Dict[str, List[Dict[str, Any]]]) -> Dict[str, List[Dict[str, Any]]]:
        return {validate_safe_symbol(k): rows for k, rows in v.items()}
