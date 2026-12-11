"""SQLAlchemy ORM models for the Solo AI Risk Desk."""
from sqlalchemy import (
    Column,
    Integer,
    String,
    Text,
    DateTime,
    Date,
    Float,
    Boolean,
    ForeignKey,
)
from sqlalchemy.sql import func

from app.models.database import Base
from app.models.models import JSONColumn


class WatchlistItem(Base):
    """Watchlist targets monitored by radar and scheduled deep dives."""

    __tablename__ = "watchlist_items"

    id = Column(Integer, primary_key=True, index=True)
    symbol = Column(String(32), nullable=False, unique=True, index=True)
    asset_class = Column(String(16), nullable=False, index=True)  # STOCK | ETF | PM_ETF
    horizon_tag = Column(String(16), nullable=False, default="ALLOCATION")  # ALLOCATION | SWING
    display_name = Column(String(128), default="")
    enabled = Column(Boolean, nullable=False, default=True)
    is_holding = Column(Boolean, nullable=False, default=False)
    target_weight = Column(Float, nullable=True)
    last_radar_status = Column(String(24), default="UNKNOWN")  # LOW_GREEN | MEDIUM_YELLOW | HIGH_RED | UNKNOWN
    last_radar_at = Column(DateTime, nullable=True)
    last_data_date = Column(Date, nullable=True)
    is_data_stale = Column(Boolean, nullable=False, default=False)
    last_radar_summary = Column(JSONColumn, nullable=True)
    created_at = Column(DateTime, default=func.now())
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())


class WorkflowRun(Base):
    """Execution record for a StateGraph workflow run (radar or deep dive)."""

    __tablename__ = "workflow_runs"

    run_id = Column(String(64), primary_key=True, index=True)
    symbol = Column(String(32), nullable=False, index=True)
    asset_class = Column(String(16), nullable=False)
    horizon_tag = Column(String(16), nullable=False)
    mode = Column(String(16), nullable=False)  # RADAR | DEEP_DIVE
    status = Column(String(32), nullable=False, index=True)  # RUNNING | PENDING_REVIEW | RADAR_DONE | COMPLETED | FAILED
    current_node = Column(String(64), default="start")
    llm_mode = Column(String(32), default="RULE_BASED_FALLBACK")
    focus_note = Column(Text, default="")
    error_message = Column(Text, nullable=True)
    timeline = Column(JSONColumn, default=list)
    state_json = Column(JSONColumn, default=dict)
    started_at = Column(DateTime, default=func.now())
    finished_at = Column(DateTime, nullable=True)


class WorkflowCheckpoint(Base):
    """Step-level state checkpoint for crash recovery and execution replay."""

    __tablename__ = "workflow_checkpoints"

    id = Column(Integer, primary_key=True, index=True)
    run_id = Column(String(64), ForeignKey("workflow_runs.run_id", ondelete="CASCADE"), nullable=False, index=True)
    step_seq = Column(Integer, nullable=False)
    node_name = Column(String(64), nullable=False)
    state_snapshot = Column(JSONColumn, nullable=False)
    created_at = Column(DateTime, default=func.now())


class RiskCard(Base):
    """One-page pre-entry risk inspection card produced by the 5-department pipeline."""

    __tablename__ = "risk_cards"

    card_id = Column(String(64), primary_key=True, index=True)
    run_id = Column(String(64), ForeignKey("workflow_runs.run_id"), nullable=False, index=True)
    symbol = Column(String(32), nullable=False, index=True)
    asset_class = Column(String(16), nullable=False)
    horizon_tag = Column(String(16), nullable=False)
    as_of_date = Column(Date, nullable=False, index=True)
    ai_rating = Column(String(24), nullable=False)  # LOW_GREEN | MEDIUM_YELLOW | HIGH_RED
    forced_high_red = Column(Boolean, nullable=False, default=False)
    provenance_passed = Column(Boolean, nullable=False, default=True)
    llm_mode = Column(String(32), nullable=False, default="RULE_BASED_FALLBACK")
    status = Column(String(24), nullable=False, default="PENDING_REVIEW", index=True)  # PENDING_REVIEW | ARCHIVED
    human_decision = Column(String(24), nullable=True)  # APPROVE | WATCH | REJECT
    human_notes = Column(Text, default="")
    card_payload = Column(JSONColumn, nullable=False)
    maturity_status = Column(String(24), nullable=False, default="PENDING_MATURITY", index=True)  # PENDING_MATURITY | PRELIMINARY | MATURED
    created_at = Column(DateTime, default=func.now())
    reviewed_at = Column(DateTime, nullable=True)


class ReviewAudit(Base):
    """Immutable SHA-256 sealed founder sign-off audit log."""

    __tablename__ = "review_audits"

    id = Column(Integer, primary_key=True, index=True)
    card_id = Column(String(64), ForeignKey("risk_cards.card_id"), nullable=False, unique=True, index=True)
    run_id = Column(String(64), nullable=False)
    symbol = Column(String(32), nullable=False, index=True)
    ai_rating = Column(String(24), nullable=False)
    human_decision = Column(String(24), nullable=False)
    human_notes = Column(Text, default="")
    override_reason_code = Column(String(64), nullable=True)  # QUANT_NOISE | EVENT_PRICED_IN | SCALING_IN | MACRO_HEDGE | OTHER
    invalidation_plan = Column(Text, nullable=True)
    position_size_pct = Column(Float, nullable=True)
    sha256_hash = Column(String(64), nullable=False)
    sealed_payload = Column(JSONColumn, nullable=False)
    created_at = Column(DateTime, default=func.now())


class WeeklyBacktest(Base):
    """Weekly cohort settlement backtest and rule threshold calibration proposals."""

    __tablename__ = "weekly_backtests"

    id = Column(Integer, primary_key=True, index=True)
    run_date = Column(Date, nullable=False, index=True)
    matured_count = Column(Integer, nullable=False, default=0)
    pending_count = Column(Integer, nullable=False, default=0)
    ai_red_hit_rate = Column(Float, nullable=True)
    ai_green_miss_rate = Column(Float, nullable=True)
    yellow_realized_rate = Column(Float, nullable=True)
    human_override_win_rate = Column(Float, nullable=True)
    override_stats_by_reason = Column(JSONColumn, default=dict)
    details = Column(JSONColumn, default=list)
    calibration_suggestions = Column(JSONColumn, default=list)
    applied = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=func.now())


class RuleConfig(Base):
    """Editable rule threshold configuration and scheduler preferences."""

    __tablename__ = "rule_configs"

    id = Column(Integer, primary_key=True, index=True)
    config_key = Column(String(64), nullable=False, unique=True, index=True)
    config_value = Column(JSONColumn, nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now())


class PostMortemLesson(Base):
    """Structured post-mortem memory distilled from matured backtests to warn Departments 2-4."""

    __tablename__ = "post_mortem_lessons"

    id = Column(Integer, primary_key=True, index=True)
    card_id = Column(String(64), ForeignKey("risk_cards.card_id"), nullable=False, index=True)
    symbol = Column(String(32), nullable=False, index=True)
    asset_class = Column(String(32), nullable=False, index=True)
    horizon_tag = Column(String(32), nullable=False, index=True)
    lesson_type = Column(String(32), nullable=False)  # FALSE_GREEN_MISS | FALSE_RED_OVERRIDE | YELLOW_REALIZED
    regime_summary = Column(String(256), default="")
    lesson_text = Column(Text, nullable=False)
    weight = Column(Float, nullable=False, default=1.0)
    created_at = Column(DateTime, default=func.now())


class SecretaryMessage(Base):
    """Persistent bidirectional chat log between Founder and Founder Secretary."""

    __tablename__ = "secretary_messages"

    id = Column(Integer, primary_key=True, index=True)
    role = Column(String(16), nullable=False)  # user | assistant
    content = Column(Text, nullable=False)
    actions_taken = Column(JSONColumn, default=list)
    guardrail_triggered = Column(Boolean, default=False)
    created_at = Column(DateTime, default=func.now())
