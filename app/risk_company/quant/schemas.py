"""Schemas for QuantSnapshot, QuantMetric, and RuleEvaluationResult."""
from datetime import date
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.risk_company.data_providers.schemas import AssetClass, HorizonTag


class MetricStatus(str, Enum):
    """Data quality status for deterministic quant metrics."""

    OK = "OK"
    UNAVAILABLE_DEGRADED = "UNAVAILABLE_DEGRADED"
    SHORT_HISTORY = "SHORT_HISTORY"


class QuantMetric(BaseModel):
    """Single deterministic metric anchored by unique metric_id."""

    metric_id: str
    label: str
    value: Optional[float] = None
    unit: str = ""
    status: MetricStatus = MetricStatus.OK
    note: str = ""


class QuantSnapshot(BaseModel):
    """Frozen numerical truth produced exclusively by Department 1 Python code."""

    symbol: str
    asset_class: AssetClass
    horizon: HorizonTag
    as_of_date: date
    last_bar_date: Optional[date] = None
    sample_days: int = 0
    is_data_stale: bool = False
    latest_close: Optional[float] = None
    most_correlated_symbol: Optional[str] = None
    metrics: Dict[str, QuantMetric] = Field(default_factory=dict)

    def get_value(self, metric_id: str) -> Optional[float]:
        m = self.metrics.get(metric_id)
        return m.value if m is not None else None


class RuleTrigger(BaseModel):
    """Triggered risk rule (red veto or yellow alert)."""

    rule_id: str
    severity: str  # RED_VETO | YELLOW_ALERT
    message: str
    evidence_refs: List[str] = Field(default_factory=list)


class RuleThresholdsConfig(BaseModel):
    """Configurable thresholds for the 3-asset rule engine."""

    pm_max_premium_pct: float = 1.0
    pm_silver_vol_ratio_max: float = 2.5
    pm_zscore_extreme: float = 2.5
    pm_cot_extreme_pctile: float = 90.0
    pm_swing_macro_days: int = 3
    pm_swing_prem_mad_mult: float = 3.0

    stock_debt_to_assets_max: float = 0.75
    stock_insider_sell_usd_max: float = 10_000_000.0
    stock_swing_earnings_days: int = 5
    stock_swing_min_adv20_usd: float = 5_000_000.0

    etf_max_premium_pct: float = 3.0
    etf_min_adv20_usd: float = 1_000_000.0
    etf_max_cr10_pct: float = 60.0
    etf_max_tracking_error_pct: float = 5.0
    etf_max_overlap_pct: float = 50.0
    etf_swing_constituent_earn_weight: float = 0.25


class RuleEvaluationResult(BaseModel):
    """Aggregated deterministic rule evaluation for a target."""

    symbol: str
    horizon: HorizonTag
    forced_high_red: bool = False
    radar_status: str = "LOW_GREEN"  # LOW_GREEN | MEDIUM_YELLOW | HIGH_RED
    red_vetoes: List[RuleTrigger] = Field(default_factory=list)
    yellow_alerts: List[RuleTrigger] = Field(default_factory=list)
    effective_thresholds: Dict[str, Any] = Field(default_factory=dict)
