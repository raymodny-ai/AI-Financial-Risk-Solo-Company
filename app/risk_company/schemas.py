"""FastAPI request and response schemas for the Solo AI Risk Desk API."""
from datetime import date
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    validate_safe_symbol,
)
from app.risk_company.quant.schemas import RuleThresholdsConfig


class OverrideReasonCode(str, Enum):
    """Structured attribution reasons required when approving a HIGH_RED card."""

    QUANT_NOISE = "QUANT_NOISE"
    EVENT_PRICED_IN = "EVENT_PRICED_IN"
    SCALING_IN = "SCALING_IN"
    MACRO_HEDGE = "MACRO_HEDGE"
    OTHER = "OTHER"


class LoginRequest(BaseModel):
    password: str


class WatchlistCreateRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=32)
    asset_class: AssetClass
    horizon_tag: HorizonTag = HorizonTag.ALLOCATION
    display_name: str = ""
    enabled: bool = True
    is_holding: bool = False
    target_weight: Optional[float] = Field(default=None, ge=0.0, le=100.0)

    @field_validator("symbol")
    @classmethod
    def _check_sym(cls, v: str) -> str:
        return validate_safe_symbol(v)


class WatchlistUpdateRequest(BaseModel):
    horizon_tag: Optional[HorizonTag] = None
    display_name: Optional[str] = None
    enabled: Optional[bool] = None
    is_holding: Optional[bool] = None
    target_weight: Optional[float] = Field(default=None, ge=0.0, le=100.0)


class RadarRunRequest(BaseModel):
    symbols: Optional[List[str]] = None
    as_of_date: Optional[date] = None


class DeepDiveRunRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=32)
    asset_class: AssetClass
    horizon_tag: HorizonTag = HorizonTag.ALLOCATION
    focus_note: str = ""
    as_of_date: Optional[date] = None
    wait: bool = False
    bypass_hard_veto: bool = False

    @field_validator("symbol")
    @classmethod
    def _check_sym(cls, v: str) -> str:
        return validate_safe_symbol(v)


class HumanDecisionRequest(BaseModel):
    decision: str  # APPROVE | WATCH | REJECT
    notes: str = ""
    override_reason_code: Optional[OverrideReasonCode] = None
    invalidation_plan: Optional[str] = None
    position_size_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)


class BacktestRunRequest(BaseModel):
    as_of_date: Optional[date] = None


class RuleConfigUpdateRequest(BaseModel):
    thresholds: RuleThresholdsConfig
    debate_rounds: int = Field(default=2, ge=1, le=2)
    radar_cron_hour: Optional[int] = Field(default=None, ge=0, le=23)
    radar_cron_minute: Optional[int] = Field(default=None, ge=0, le=59)


class ExtensionsConfigPayload(BaseModel):
    """Runtime toggles for pluggable AI seats, read-only tools, and playbook injection."""

    enabled_seats: List[str] = Field(default_factory=list)
    enabled_tools: List[str] = Field(default_factory=list)
    max_tool_rounds_per_seat: int = Field(default=2, ge=0, le=5)
    max_playbooks_per_seat: int = Field(default=2, ge=0, le=5)
