"""FastAPI request and response schemas for the Solo AI Risk Desk API."""
from datetime import date
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    validate_safe_symbol,
)
from app.risk_company.quant.schemas import RuleThresholdsConfig


class LoginRequest(BaseModel):
    password: str


class WatchlistCreateRequest(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=32)
    asset_class: AssetClass
    horizon_tag: HorizonTag = HorizonTag.ALLOCATION
    display_name: str = ""
    enabled: bool = True

    @field_validator("symbol")
    @classmethod
    def _check_sym(cls, v: str) -> str:
        return validate_safe_symbol(v)


class WatchlistUpdateRequest(BaseModel):
    horizon_tag: Optional[HorizonTag] = None
    display_name: Optional[str] = None
    enabled: Optional[bool] = None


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

    @field_validator("symbol")
    @classmethod
    def _check_sym(cls, v: str) -> str:
        return validate_safe_symbol(v)


class HumanDecisionRequest(BaseModel):
    decision: str  # APPROVE | WATCH | REJECT
    notes: str = ""


class BacktestRunRequest(BaseModel):
    as_of_date: Optional[date] = None


class RuleConfigUpdateRequest(BaseModel):
    thresholds: RuleThresholdsConfig
    debate_rounds: int = Field(default=2, ge=1, le=2)
    radar_cron_hour: Optional[int] = Field(default=None, ge=0, le=23)
    radar_cron_minute: Optional[int] = Field(default=None, ge=0, le=59)
