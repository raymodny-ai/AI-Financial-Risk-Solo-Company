"""Risk cards, HITL founder sign-off, archive, weekly backtest, and rule config endpoints."""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.database import get_db
from app.risk_company.auth import verify_desk_session
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.models import PostMortemLesson, ReviewAudit, RiskCard, RuleConfig, WeeklyBacktest
from app.risk_company.orchestrator.runner import load_active_rule_config, submit_human_decision
from app.risk_company.review.backtest import apply_calibration_suggestions, run_weekly_backtest
from app.risk_company.schemas import BacktestRunRequest, HumanDecisionRequest, RuleConfigUpdateRequest

router = APIRouter()


def _serialize_card(c: RiskCard, audit: Optional[ReviewAudit] = None) -> Dict[str, Any]:
    return {
        "card_id": c.card_id,
        "run_id": c.run_id,
        "symbol": c.symbol,
        "asset_class": c.asset_class,
        "horizon_tag": c.horizon_tag,
        "as_of_date": c.as_of_date.isoformat(),
        "ai_rating": c.ai_rating,
        "forced_high_red": c.forced_high_red,
        "provenance_passed": c.provenance_passed,
        "llm_mode": c.llm_mode,
        "status": c.status,
        "human_decision": c.human_decision,
        "human_notes": c.human_notes,
        "override_reason_code": audit.override_reason_code if audit else None,
        "invalidation_plan": audit.invalidation_plan if audit else None,
        "position_size_pct": audit.position_size_pct if audit else None,
        "maturity_status": c.maturity_status,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "reviewed_at": c.reviewed_at.isoformat() if c.reviewed_at else None,
        "sha256_hash": audit.sha256_hash if audit else None,
        "card_payload": c.card_payload,
    }


@router.get("/cards/pending", dependencies=[Depends(verify_desk_session)])
def list_pending_cards(db: Session = Depends(get_db)):
    cards = db.query(RiskCard).filter_by(status="PENDING_REVIEW").order_by(RiskCard.created_at.desc()).all()
    return {"cards": [_serialize_card(c) for c in cards]}


@router.get("/cards/{card_id}", dependencies=[Depends(verify_desk_session)])
def get_card_detail(card_id: str, db: Session = Depends(get_db)):
    card = db.query(RiskCard).filter_by(card_id=card_id).first()
    if card is None:
        raise HTTPException(status_code=404, detail="体检卡不存在")
    audit = db.query(ReviewAudit).filter_by(card_id=card_id).first()
    return _serialize_card(card, audit)


@router.post("/cards/{card_id}/decision", dependencies=[Depends(verify_desk_session)])
def sign_off_card(card_id: str, payload: HumanDecisionRequest, db: Session = Depends(get_db)):
    try:
        card = submit_human_decision(
            db,
            card_id=card_id,
            decision=payload.decision,
            notes=payload.notes,
            override_reason_code=payload.override_reason_code.value if payload.override_reason_code else None,
            invalidation_plan=payload.invalidation_plan,
            position_size_pct=payload.position_size_pct,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        msg = str(exc)
        code = 409 if "不可重复签发" in msg else 400
        raise HTTPException(status_code=code, detail=msg)
    audit = db.query(ReviewAudit).filter_by(card_id=card_id).first()
    return _serialize_card(card, audit)


@router.get("/archive", dependencies=[Depends(verify_desk_session)])
def list_archive(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    cards = db.query(RiskCard).filter_by(status="ARCHIVED").order_by(RiskCard.reviewed_at.desc()).limit(limit).all()
    audits = {a.card_id: a for a in db.query(ReviewAudit).all()}
    return {"items": [_serialize_card(c, audits.get(c.card_id)) for c in cards]}


@router.post("/backtest/run", dependencies=[Depends(verify_desk_session)])
def trigger_weekly_backtest(
    payload: Optional[BacktestRunRequest] = None,
    db: Session = Depends(get_db),
):
    provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db)
    as_of = payload.as_of_date if payload else None
    bt = run_weekly_backtest(db, provider, as_of_date=as_of)
    return {
        "id": bt.id,
        "run_date": bt.run_date.isoformat(),
        "matured_count": bt.matured_count,
        "pending_count": bt.pending_count,
        "ai_red_hit_rate": bt.ai_red_hit_rate,
        "ai_green_miss_rate": bt.ai_green_miss_rate,
        "yellow_realized_rate": getattr(bt, "yellow_realized_rate", None),
        "human_override_win_rate": bt.human_override_win_rate,
        "override_stats_by_reason": getattr(bt, "override_stats_by_reason", None) or {},
        "details": bt.details,
        "calibration_suggestions": bt.calibration_suggestions,
        "applied": bt.applied,
    }


@router.get("/backtest/latest", dependencies=[Depends(verify_desk_session)])
def get_latest_backtest(db: Session = Depends(get_db)):
    bt = db.query(WeeklyBacktest).order_by(WeeklyBacktest.id.desc()).first()
    if bt is None:
        return {"backtest": None}
    return {
        "backtest": {
            "id": bt.id,
            "run_date": bt.run_date.isoformat(),
            "matured_count": bt.matured_count,
            "pending_count": bt.pending_count,
            "ai_red_hit_rate": bt.ai_red_hit_rate,
            "ai_green_miss_rate": bt.ai_green_miss_rate,
            "yellow_realized_rate": getattr(bt, "yellow_realized_rate", None),
            "human_override_win_rate": bt.human_override_win_rate,
            "override_stats_by_reason": getattr(bt, "override_stats_by_reason", None) or {},
            "details": bt.details,
            "calibration_suggestions": bt.calibration_suggestions,
            "applied": bt.applied,
        }
    }


@router.get("/lessons", dependencies=[Depends(verify_desk_session)])
def list_post_mortem_lessons(limit: int = Query(30, ge=1, le=100), db: Session = Depends(get_db)):
    rows = db.query(PostMortemLesson).order_by(PostMortemLesson.created_at.desc()).limit(limit).all()
    return {
        "lessons": [
            {
                "id": r.id,
                "card_id": r.card_id,
                "symbol": r.symbol,
                "asset_class": r.asset_class,
                "horizon_tag": r.horizon_tag,
                "lesson_type": r.lesson_type,
                "regime_summary": r.regime_summary,
                "lesson_text": r.lesson_text,
                "weight": r.weight,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ]
    }


@router.post("/backtest/{backtest_id}/apply", dependencies=[Depends(verify_desk_session)])
def apply_backtest_calibration(backtest_id: int, db: Session = Depends(get_db)):
    try:
        updated = apply_calibration_suggestions(db, backtest_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"applied": True, "thresholds": updated.model_dump()}


@router.get("/rules", dependencies=[Depends(verify_desk_session)])
def get_rules_config(db: Session = Depends(get_db)):
    thresholds, rounds = load_active_rule_config(db)
    sched_row = db.query(RuleConfig).filter_by(config_key="scheduler").first()
    sched_val = sched_row.config_value if sched_row and isinstance(sched_row.config_value, dict) else {}
    return {
        "thresholds": thresholds.model_dump(),
        "debate_rounds": rounds,
        "radar_cron_hour": int(sched_val.get("radar_cron_hour", settings.radar_cron_hour)),
        "radar_cron_minute": int(sched_val.get("radar_cron_minute", settings.radar_cron_minute)),
    }


@router.put("/rules", dependencies=[Depends(verify_desk_session)])
def update_rules_config(request: Request, payload: RuleConfigUpdateRequest, db: Session = Depends(get_db)):
    cfg_row = db.query(RuleConfig).filter_by(config_key="thresholds").first()
    if cfg_row is None:
        db.add(RuleConfig(config_key="thresholds", config_value=payload.thresholds.model_dump()))
    else:
        cfg_row.config_value = payload.thresholds.model_dump()

    d_row = db.query(RuleConfig).filter_by(config_key="debate_rounds").first()
    if d_row is None:
        db.add(RuleConfig(config_key="debate_rounds", config_value={"rounds": payload.debate_rounds}))
    else:
        d_row.config_value = {"rounds": payload.debate_rounds}

    sched_row = db.query(RuleConfig).filter_by(config_key="scheduler").first()
    cur_sched = dict(sched_row.config_value) if sched_row and isinstance(sched_row.config_value, dict) else {}
    r_hour = payload.radar_cron_hour if payload.radar_cron_hour is not None else int(cur_sched.get("radar_cron_hour", settings.radar_cron_hour))
    r_min = payload.radar_cron_minute if payload.radar_cron_minute is not None else int(cur_sched.get("radar_cron_minute", settings.radar_cron_minute))
    new_sched = {"radar_cron_hour": r_hour, "radar_cron_minute": r_min}
    if sched_row is None:
        db.add(RuleConfig(config_key="scheduler", config_value=new_sched))
    else:
        sched_row.config_value = new_sched

    db.commit()

    scheduler = getattr(request.app.state, "risk_scheduler", None)
    if scheduler is not None:
        scheduler.reschedule_radar(r_hour, r_min)

    return {
        "thresholds": payload.thresholds.model_dump(),
        "debate_rounds": payload.debate_rounds,
        "radar_cron_hour": r_hour,
        "radar_cron_minute": r_min,
    }
