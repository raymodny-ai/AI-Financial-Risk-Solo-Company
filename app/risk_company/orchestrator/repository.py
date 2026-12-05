"""Synchronous SQLAlchemy repository helpers for workflow runs, checkpoints, and HITL audit sealing."""
from datetime import date, datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
import uuid

from sqlalchemy.orm import Session, sessionmaker

from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag, MarketDataBundle, validate_safe_symbol
from app.risk_company.models import (
    PostMortemLesson,
    ReviewAudit,
    RiskCard,
    RuleConfig,
    WatchlistItem,
    WorkflowCheckpoint,
    WorkflowRun,
)
from app.risk_company.quant.schemas import RuleThresholdsConfig


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _merge_llm_modes(modes: List[str]) -> str:
    valid = [m for m in modes if m and m not in ("ZERO_LLM_RADAR", "ZERO_LLM_VETO")]
    if not valid:
        if "ZERO_LLM_VETO" in modes:
            return "ZERO_LLM_VETO"
        return "RULE_BASED_FALLBACK"
    if "PROVENANCE_DEGRADED" in valid:
        return "PROVENANCE_DEGRADED"
    uniq = set(valid)
    if uniq == {"LIVE"}:
        return "LIVE"
    if "LIVE" in uniq or "PARTIAL_FALLBACK" in uniq:
        return "PARTIAL_FALLBACK"
    return "RULE_BASED_FALLBACK"


def load_active_rule_config(db: Session) -> tuple[RuleThresholdsConfig, int]:
    """Load persisted thresholds and debate_rounds from rule_configs table."""
    cfg_row = db.query(RuleConfig).filter_by(config_key="thresholds").first()
    debate_row = db.query(RuleConfig).filter_by(config_key="debate_rounds").first()
    thresholds = RuleThresholdsConfig(**cfg_row.config_value) if cfg_row and cfg_row.config_value else RuleThresholdsConfig()
    rounds = int(debate_row.config_value.get("rounds", 2)) if debate_row and isinstance(debate_row.config_value, dict) else 2
    return thresholds, rounds


def reconstruct_bundle(provider: UserFeedDataProvider, state: Dict[str, Any]) -> MarketDataBundle:
    as_of = date.fromisoformat(state["as_of_date"]) if state.get("as_of_date") else None
    return provider.load_bundle(
        symbol=state["symbol"],
        asset_class=AssetClass(state["asset_class"]),
        as_of_date=as_of,
    )


_VALID_OVERRIDE_CODES = {"QUANT_NOISE", "EVENT_PRICED_IN", "SCALING_IN", "MACRO_HEDGE", "OTHER"}


def submit_human_decision(
    db: Session,
    card_id: str,
    decision: str,
    notes: str = "",
    override_reason_code: Optional[str] = None,
    invalidation_plan: Optional[str] = None,
    position_size_pct: Optional[float] = None,
) -> RiskCard:
    """Record founder HITL decision, enforce HIGH_RED override attribution, and seal SHA-256 ReviewAudit."""
    norm_dec = decision.upper().strip()
    if norm_dec not in {"APPROVE", "WATCH", "REJECT"}:
        raise ValueError(f"不支持的裁决类型: {decision}")

    card = db.query(RiskCard).filter_by(card_id=card_id).first()
    if card is None:
        raise LookupError(f"找不到体检卡: {card_id}")
    if card.status != "PENDING_REVIEW":
        raise ValueError(f"体检卡 {card_id} 状态为 {card.status}，不可重复签发")

    norm_reason = override_reason_code.strip().upper() if override_reason_code else None
    norm_plan = invalidation_plan.strip() if invalidation_plan else None
    if norm_reason and norm_reason not in _VALID_OVERRIDE_CODES:
        raise ValueError(f"不支持的覆写归因标签: {override_reason_code}")

    if card.ai_rating == "HIGH_RED" and norm_dec == "APPROVE":
        if not norm_reason or not norm_plan:
            raise ValueError("红灯卡片强制放行必须提供覆写归因标签 (override_reason_code) 与失效/止损条件 (invalidation_plan)")

    now = _utc_now_naive()
    card.status = "ARCHIVED"
    card.human_decision = norm_dec
    card.human_notes = notes
    card.reviewed_at = now

    run_row = db.query(WorkflowRun).filter_by(run_id=card.run_id).first()
    if run_row is not None:
        run_row.status = "COMPLETED"
        run_row.current_node = "archive_audit_node"
        run_row.finished_at = now
        tl = list(run_row.timeline or [])
        tl.append({"node": "human_review", "status": "DONE", "detail": f"创始人签发: {norm_dec}", "ts": now.isoformat()})
        run_row.timeline = tl

    sealed_payload = {
        "card_id": card.card_id,
        "run_id": card.run_id,
        "symbol": card.symbol,
        "asset_class": card.asset_class,
        "horizon_tag": card.horizon_tag,
        "as_of_date": card.as_of_date.isoformat(),
        "ai_rating": card.ai_rating,
        "forced_high_red": card.forced_high_red,
        "provenance_passed": card.provenance_passed,
        "human_decision": norm_dec,
        "human_notes": notes,
        "override_reason_code": norm_reason,
        "invalidation_plan": norm_plan,
        "position_size_pct": position_size_pct,
        "reviewed_at": now.isoformat(),
        "card_payload": card.card_payload,
    }
    canonical = json.dumps(sealed_payload, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    audit = ReviewAudit(
        card_id=card.card_id,
        run_id=card.run_id,
        symbol=card.symbol,
        ai_rating=card.ai_rating,
        human_decision=norm_dec,
        human_notes=notes,
        override_reason_code=norm_reason,
        invalidation_plan=norm_plan,
        position_size_pct=position_size_pct,
        sha256_hash=digest,
        sealed_payload=sealed_payload,
    )
    db.add(audit)
    db.commit()
    db.refresh(card)
    return card


class WorkflowRepository:
    """Encapsulates synchronous SQLAlchemy persistence operations (meant to be offloaded via asyncio.to_thread)."""

    def __init__(self, session_factory: sessionmaker, feeds_dir: Path):
        self.session_factory = session_factory
        self.feeds_dir = feeds_dir

    def save_checkpoint(self, run_id: str, step: int, node_name: str, state: Dict[str, Any]) -> None:
        with self.session_factory() as db:
            db.add(
                WorkflowCheckpoint(
                    run_id=run_id,
                    step_seq=step,
                    node_name=node_name,
                    state_snapshot=state,
                )
            )
            run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
            if run_row is not None:
                run_row.current_node = node_name
                run_row.llm_mode = state.get("llm_mode", run_row.llm_mode)
                run_row.timeline = state.get("timeline", [])
                run_row.state_json = state
            db.commit()

    def load_quant_context(self, state: Dict[str, Any]) -> Tuple[UserFeedDataProvider, RuleThresholdsConfig, Dict[str, Any], MarketDataBundle]:
        as_of = date.fromisoformat(state["as_of_date"]) if state.get("as_of_date") else None
        with self.session_factory() as db:
            provider = UserFeedDataProvider(self.feeds_dir, db_session=db)
            thresholds, _ = load_active_rule_config(db)
            watchlist_syms = [w.symbol for w in db.query(WatchlistItem).filter_by(enabled=True).all()]
            holdings_map = provider.load_watchlist_holdings_map(watchlist_syms)
            bundle = provider.load_bundle(state["symbol"], AssetClass(state["asset_class"]), as_of_date=as_of)
            return provider, thresholds, holdings_map, bundle

    def load_portfolio_holdings(self) -> List[Dict[str, Any]]:
        """Load enabled watchlist holdings flagged with is_holding=True for correlation checks."""
        with self.session_factory() as db:
            rows = db.query(WatchlistItem).filter_by(enabled=True, is_holding=True).all()
            return [
                {
                    "symbol": r.symbol,
                    "asset_class": r.asset_class,
                    "is_holding": bool(r.is_holding),
                    "target_weight": r.target_weight,
                }
                for r in rows
            ]

    def load_bundle_for_state(self, state: Dict[str, Any]) -> MarketDataBundle:
        with self.session_factory() as db:
            provider = UserFeedDataProvider(self.feeds_dir, db_session=db)
            return reconstruct_bundle(provider, state)

    def persist_risk_card(
        self,
        run_id: str,
        symbol: str,
        asset_class: str,
        horizon_tag: str,
        as_of_date: date,
        ai_rating: str,
        forced_high_red: bool,
        provenance_passed: bool,
        llm_mode: str,
        build_payload_fn,
    ) -> Tuple[str, Dict[str, Any]]:
        with self.session_factory() as db:
            existing_card = db.query(RiskCard).filter_by(run_id=run_id).first()
            card_id = existing_card.card_id if existing_card is not None else f"CARD-{symbol}-{uuid.uuid4().hex[:8].upper()}"
            payload = build_payload_fn(card_id)
            if existing_card is None:
                db.add(
                    RiskCard(
                        card_id=card_id,
                        run_id=run_id,
                        symbol=symbol,
                        asset_class=asset_class,
                        horizon_tag=horizon_tag,
                        as_of_date=as_of_date,
                        ai_rating=ai_rating,
                        forced_high_red=forced_high_red,
                        provenance_passed=provenance_passed,
                        llm_mode=llm_mode,
                        status="PENDING_REVIEW",
                        card_payload=payload,
                    )
                )
                db.commit()
            return card_id, payload

    def load_enabled_targets(self, symbols: Optional[List[str]]) -> List[Tuple[str, str, str]]:
        with self.session_factory() as db:
            q = db.query(WatchlistItem).filter_by(enabled=True)
            if symbols:
                upper_syms = [validate_safe_symbol(s) for s in symbols]
                q = q.filter(WatchlistItem.symbol.in_(upper_syms))
            items = q.order_by(WatchlistItem.symbol.asc()).all()
            return [(i.symbol, i.asset_class, i.horizon_tag) for i in items]

    def create_radar_run(self, run_id: str, sym: str, asset_cls: str, horizon_tag: str, init_state: Dict[str, Any]) -> None:
        with self.session_factory() as db:
            db.add(
                WorkflowRun(
                    run_id=run_id,
                    symbol=sym,
                    asset_class=asset_cls,
                    horizon_tag=horizon_tag,
                    mode="RADAR",
                    status="RUNNING",
                    llm_mode="ZERO_LLM_RADAR",
                    state_json=init_state,
                )
            )
            db.commit()

    def complete_radar_run(self, run_id: str, sym: str, snap: Dict[str, Any], rule_eval: Dict[str, Any]) -> None:
        now = _utc_now_naive()
        last_bar = date.fromisoformat(snap["last_bar_date"]) if snap.get("last_bar_date") else None
        with self.session_factory() as db:
            run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
            if run_row:
                run_row.status = "RADAR_DONE"
                run_row.finished_at = now
            item = db.query(WatchlistItem).filter_by(symbol=sym).first()
            if item:
                item.last_radar_status = rule_eval["radar_status"]
                item.last_radar_at = now
                item.last_data_date = last_bar
                item.is_data_stale = bool(snap.get("is_data_stale", False))
                item.last_radar_summary = {
                    "vol20": (snap["metrics"].get("Q-GEN-VOL20") or {}).get("value"),
                    "mdd": (snap["metrics"].get("Q-GEN-MDD") or {}).get("value"),
                    "var95": (snap["metrics"].get("Q-GEN-VAR95") or {}).get("value"),
                    "prem": (snap["metrics"].get("Q-ETF-PREM") or snap["metrics"].get("Q-PM-PREM") or {}).get("value"),
                    "red_count": len(rule_eval["red_vetoes"]),
                    "yellow_count": len(rule_eval["yellow_alerts"]),
                    "red_vetoes": rule_eval["red_vetoes"],
                    "yellow_alerts": rule_eval["yellow_alerts"],
                }
            db.commit()

    def fail_run(self, run_id: str, error_message: str, mark_finished: bool = False) -> None:
        with self.session_factory() as db:
            run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
            if run_row:
                run_row.status = "FAILED"
                run_row.error_message = error_message
                if mark_finished:
                    run_row.finished_at = _utc_now_naive()
                db.commit()

    def load_run_state(self, run_id: str) -> Dict[str, Any]:
        with self.session_factory() as db:
            run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
            if run_row is None:
                raise LookupError(f"WorkflowRun not found: {run_id}")
            return dict(run_row.state_json or {})

    def finish_deep_dive_run(self, run_id: str, final_state: Dict[str, Any]) -> None:
        with self.session_factory() as db:
            run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
            if run_row:
                run_row.status = "PENDING_REVIEW" if final_state.get("_interrupted_before") == "human_review" else "COMPLETED"
                run_row.state_json = final_state
                run_row.timeline = final_state.get("timeline", [])
                run_row.llm_mode = final_state.get("llm_mode", run_row.llm_mode)
                db.commit()

    def create_deep_dive_run(
        self,
        symbol: str,
        asset_class: AssetClass,
        horizon: HorizonTag,
        focus_note: str = "",
        as_of_date: Optional[date] = None,
        bypass_hard_veto: bool = False,
    ) -> str:
        sym = validate_safe_symbol(symbol)
        run_id = f"DEEP-{sym}-{uuid.uuid4().hex[:8].upper()}"
        with self.session_factory() as db:
            from app.risk_company.agents.registry import load_extensions_config

            _, debate_rounds = load_active_rule_config(db)
            ext_cfg = load_extensions_config(db)
            lessons = (
                db.query(PostMortemLesson)
                .filter_by(asset_class=asset_class.value, horizon_tag=horizon.value)
                .order_by(PostMortemLesson.weight.desc(), PostMortemLesson.created_at.desc())
                .limit(3)
                .all()
            )
            lessons_payload = [
                {
                    "symbol": ls.symbol,
                    "lesson_type": ls.lesson_type,
                    "regime_summary": ls.regime_summary,
                    "lesson_text": ls.lesson_text,
                }
                for ls in lessons
            ]
            init_state = {
                "run_id": run_id,
                "symbol": sym,
                "asset_class": asset_class.value,
                "horizon_tag": horizon.value,
                "mode": "DEEP_DIVE",
                "focus_note": focus_note,
                "as_of_date": as_of_date.isoformat() if as_of_date else None,
                "debate_rounds": debate_rounds,
                "bypass_hard_veto": bypass_hard_veto,
                "card_mode": "FULL_PIPELINE",
                "historical_lessons": lessons_payload,
                "enabled_seats": ext_cfg["enabled_seats"],
                "enabled_tools": ext_cfg["enabled_tools"],
                "max_tool_rounds_per_seat": ext_cfg["max_tool_rounds_per_seat"],
                "max_playbooks_per_seat": ext_cfg["max_playbooks_per_seat"],
                "matched_skills": [],
                "tool_evidence": [],
                "extension_telemetry": [],
                "dept_llm_modes": [],
                "llm_mode": "RULE_BASED_FALLBACK",
                "timeline": [],
            }
            db.add(
                WorkflowRun(
                    run_id=run_id,
                    symbol=sym,
                    asset_class=asset_class.value,
                    horizon_tag=horizon.value,
                    mode="DEEP_DIVE",
                    status="RUNNING",
                    focus_note=focus_note,
                    state_json=init_state,
                )
            )
            db.commit()
        return run_id

    def prepare_recovery_candidates(self, next_node_fn, end_sentinel: str) -> List[Tuple[str, Optional[str], int]]:
        """Fail stale RUNNING radars and inspect checkpoints for interrupted DEEP_DIVE runs."""
        actions: List[Tuple[str, Optional[str], int]] = []
        with self.session_factory() as db:
            stale_radars = db.query(WorkflowRun).filter_by(status="RUNNING", mode="RADAR").all()
            for sr in stale_radars:
                sr.status = "FAILED"
                sr.error_message = "进程重启中断"
                sr.finished_at = _utc_now_naive()
            running = db.query(WorkflowRun).filter_by(status="RUNNING", mode="DEEP_DIVE").all()
            candidates = [r.run_id for r in running]
            db.commit()

        for run_id in candidates:
            with self.session_factory() as db:
                last_cp = (
                    db.query(WorkflowCheckpoint)
                    .filter_by(run_id=run_id)
                    .order_by(WorkflowCheckpoint.step_seq.desc())
                    .first()
                )
                run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                if last_cp is not None and run_row is not None:
                    run_row.state_json = last_cp.state_snapshot
                    next_node = next_node_fn(last_cp.node_name, last_cp.state_snapshot)
                    step_seq = last_cp.step_seq
                    if next_node == "human_review":
                        run_row.status = "PENDING_REVIEW"
                        db.commit()
                        actions.append((run_id, "human_review", step_seq))
                        continue
                    db.commit()
                else:
                    next_node = None
                    step_seq = 0

                if next_node != end_sentinel:
                    actions.append((run_id, next_node, step_seq))

        return actions
