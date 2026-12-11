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
    require_dispatch_confirm: bool = False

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
    max_custom_specialists: int = Field(default=1, ge=0, le=2)


class FetchFeedRequest(BaseModel):
    """Manual online market data fetch request (Yahoo Finance v8 + Stooq fallback)."""

    symbol: str = Field(..., min_length=1, max_length=32)
    asset_class: AssetClass = AssetClass.STOCK
    force: bool = True

    @field_validator("symbol")
    @classmethod
    def _check_sym(cls, v: str) -> str:
        return validate_safe_symbol(v)


class CustomSpecialistInput(BaseModel):
    """Custom specialist entry editable by founder at the Dept 1->2 dispatch gate."""

    role_name: str = Field(..., min_length=2, max_length=64)
    focus_area: str = Field(..., min_length=4, max_length=240)
    rationale: str = Field(default="", max_length=240)


class ConfirmDispatchRequest(BaseModel):
    """Founder confirmation/override payload to resume an AWAITING_DISPATCH run."""

    selected_seats: List[str] = Field(default_factory=list)
    custom_specialists: List[CustomSpecialistInput] = Field(default_factory=list)
    rationale: str = Field(default="", max_length=320)
    wait: bool = False


class SecretaryChatRequest(BaseModel):
    """Natural-language instruction or inquiry from Founder to Secretary."""

    message: str = Field(..., min_length=1, max_length=2000)


class NotificationsConfigPayload(BaseModel):
    """Runtime IM push webhook & Feishu bot configuration (WeCom / DingTalk / Feishu)."""

    enabled: bool = False
    wecom_webhook_url: str = Field(default="", max_length=512)
    dingtalk_webhook_url: str = Field(default="", max_length=512)
    dingtalk_webhook_secret: str = Field(default="", max_length=256)
    feishu_enabled: bool = False
    feishu_app_id: str = Field(default="", max_length=128)
    feishu_app_secret: str = Field(default="", max_length=256)
    feishu_receive_id: str = Field(default="", max_length=128)
    feishu_receive_id_type: str = Field(default="chat_id", max_length=32)
    notify_on_dispatch_gate: bool = True
    notify_on_pending_card: bool = True
    notify_on_radar_alert: bool = True


class BatchDeleteRunsRequest(BaseModel):
    """Batch cancellation/deletion payload for workflow runs."""

    run_ids: List[str] = Field(..., min_length=1, max_length=100)
