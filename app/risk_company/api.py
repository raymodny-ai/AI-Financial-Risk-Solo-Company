"""FastAPI router for the Solo AI Risk Desk (mounted at /api/v1/risk)."""
import asyncio
import hmac
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.database import SessionLocal, get_db
from app.risk_company.auth import (
    SESSION_COOKIE_NAME,
    create_session_cookie,
    verify_desk_session,
    verify_ingest_token,
    verify_session_token,
)
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    IngestFeedRequest,
)
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.log_service import (
    clear_system_logs,
    read_raw_log_text,
    read_system_logs,
)
from app.risk_company.models import (
    ReviewAudit,
    RiskCard,
    RuleConfig,
    WatchlistItem,
    WeeklyBacktest,
    WorkflowRun,
)
from app.risk_company.orchestrator.runner import (
    RiskWorkflowRunner,
    load_active_rule_config,
    submit_human_decision,
)
from app.risk_company.review.backtest import (
    apply_calibration_suggestions,
    run_weekly_backtest,
)
from app.risk_company.scheduler import _sqlite_file_from_url, backup_sqlite_db
from app.risk_company.schemas import (
    BacktestRunRequest,
    DeepDiveRunRequest,
    HumanDecisionRequest,
    LoginRequest,
    RadarRunRequest,
    RuleConfigUpdateRequest,
    WatchlistCreateRequest,
    WatchlistUpdateRequest,
)

risk_router = APIRouter()


def _get_session_factory(request: Request):
    sf = getattr(request.app.state, "risk_session_factory", None)
    return sf or SessionLocal


def _get_runner(request: Request) -> RiskWorkflowRunner:
    runner = getattr(request.app.state, "risk_runner", None)
    if runner is None:
        sf = _get_session_factory(request)
        llm_router = LLMRouter()
        runner = RiskWorkflowRunner(
            session_factory=sf,
            feeds_dir=settings.user_feeds_dir,
            router=llm_router,
            max_concurrent_deep_dives=settings.max_concurrent_deep_dives,
        )
        request.app.state.risk_runner = runner
    return runner


# ---------------- Authentication ----------------

@risk_router.get("/auth/status")
async def auth_status(request: Request):
    required = bool(settings.desk_password)
    if not required:
        return {"auth_required": False, "authenticated": True}
    token = request.cookies.get(SESSION_COOKIE_NAME)
    return {"auth_required": True, "authenticated": verify_session_token(token)}


@risk_router.post("/auth/login")
async def auth_login(payload: LoginRequest, response: Response):
    if settings.desk_password and not hmac.compare_digest(payload.password, settings.desk_password):
        raise HTTPException(status_code=401, detail="密码错误")
    token = create_session_cookie(payload.password or "open")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=7 * 24 * 3600,
    )
    return {"authenticated": True}


@risk_router.post("/auth/logout")
async def auth_logout(response: Response):
    response.delete_cookie(SESSION_COOKIE_NAME)
    return {"authenticated": False}


# ---------------- Watchlist & Radar ----------------

@risk_router.get("/watchlist", dependencies=[Depends(verify_desk_session)])
async def list_watchlist(db: Session = Depends(get_db)):
    items = db.query(WatchlistItem).order_by(WatchlistItem.symbol.asc()).all()
    return {
        "items": [
            {
                "id": i.id,
                "symbol": i.symbol,
                "asset_class": i.asset_class,
                "horizon_tag": i.horizon_tag,
                "display_name": i.display_name,
                "enabled": i.enabled,
                "last_radar_status": i.last_radar_status,
                "last_radar_at": i.last_radar_at.isoformat() if i.last_radar_at else None,
                "last_data_date": i.last_data_date.isoformat() if i.last_data_date else None,
                "is_data_stale": i.is_data_stale,
                "last_radar_summary": i.last_radar_summary or {},
            }
            for i in items
        ]
    }


@risk_router.post("/watchlist", dependencies=[Depends(verify_desk_session)])
async def upsert_watchlist_item(payload: WatchlistCreateRequest, db: Session = Depends(get_db)):
    sym = payload.symbol.upper().strip()
    existing = db.query(WatchlistItem).filter_by(symbol=sym).first()
    if existing:
        existing.asset_class = payload.asset_class.value
        existing.horizon_tag = payload.horizon_tag.value
        existing.display_name = payload.display_name or existing.display_name
        existing.enabled = payload.enabled
        db.commit()
        db.refresh(existing)
        item = existing
    else:
        item = WatchlistItem(
            symbol=sym,
            asset_class=payload.asset_class.value,
            horizon_tag=payload.horizon_tag.value,
            display_name=payload.display_name or sym,
            enabled=payload.enabled,
        )
        db.add(item)
        db.commit()
        db.refresh(item)
    return {
        "symbol": item.symbol,
        "asset_class": item.asset_class,
        "horizon_tag": item.horizon_tag,
        "display_name": item.display_name,
        "enabled": item.enabled,
    }


@risk_router.patch("/watchlist/{symbol}", dependencies=[Depends(verify_desk_session)])
async def update_watchlist_item(symbol: str, payload: WatchlistUpdateRequest, db: Session = Depends(get_db)):
    item = db.query(WatchlistItem).filter_by(symbol=symbol.upper()).first()
    if item is None:
        raise HTTPException(status_code=404, detail=f"观察池未找到 {symbol}")
    if payload.horizon_tag is not None:
        item.horizon_tag = payload.horizon_tag.value
    if payload.display_name is not None:
        item.display_name = payload.display_name
    if payload.enabled is not None:
        item.enabled = payload.enabled
    db.commit()
    db.refresh(item)
    return {
        "symbol": item.symbol,
        "asset_class": item.asset_class,
        "horizon_tag": item.horizon_tag,
        "display_name": item.display_name,
        "enabled": item.enabled,
    }


@risk_router.delete("/watchlist/{symbol}", dependencies=[Depends(verify_desk_session)])
async def delete_watchlist_item(symbol: str, db: Session = Depends(get_db)):
    item = db.query(WatchlistItem).filter_by(symbol=symbol.upper()).first()
    if item is None:
        raise HTTPException(status_code=404, detail=f"观察池未找到 {symbol}")
    db.delete(item)
    db.commit()
    return {"deleted": symbol.upper()}


@risk_router.post("/radar/run", dependencies=[Depends(verify_desk_session)])
async def trigger_radar(request: Request, payload: Optional[RadarRunRequest] = None):
    runner = _get_runner(request)
    syms = payload.symbols if payload else None
    as_of = payload.as_of_date if payload else None
    results = await runner.run_radar(symbols=syms, as_of_date=as_of)
    return {"count": len(results), "results": results}


# ---------------- Deep Dive & Workflow Runs ----------------

@risk_router.post("/deep-dive/run", dependencies=[Depends(verify_desk_session)])
async def trigger_deep_dive(
    request: Request,
    payload: DeepDiveRunRequest,
    background_tasks: BackgroundTasks,
):
    runner = _get_runner(request)
    run_id = runner.create_deep_dive_run(
        symbol=payload.symbol,
        asset_class=payload.asset_class,
        horizon=payload.horizon_tag,
        focus_note=payload.focus_note,
        as_of_date=payload.as_of_date,
    )
    if payload.wait:
        await runner.execute_deep_dive_run(run_id)
    else:
        background_tasks.add_task(runner.execute_deep_dive_run, run_id)
    return {"run_id": run_id, "symbol": payload.symbol.upper(), "mode": "DEEP_DIVE"}


@risk_router.post("/watchlist/deep-dive-all", dependencies=[Depends(verify_desk_session)])
async def trigger_watchlist_deep_dive_all(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    runner = _get_runner(request)
    items = db.query(WatchlistItem).filter_by(enabled=True).order_by(WatchlistItem.symbol.asc()).all()
    run_ids: List[str] = []
    for item in items:
        rid = runner.create_deep_dive_run(
            symbol=item.symbol,
            asset_class=AssetClass(item.asset_class),
            horizon=HorizonTag(item.horizon_tag),
            focus_note="观察池全盘深度体检",
        )
        run_ids.append(rid)
    if run_ids:
        background_tasks.add_task(runner.execute_deep_dive_batch, run_ids)
    return {"queued": len(run_ids), "run_ids": run_ids}


@risk_router.get("/runs", dependencies=[Depends(verify_desk_session)])
async def list_runs(
    limit: int = Query(25, ge=1, le=100),
    mode: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    q = db.query(WorkflowRun)
    if mode:
        q = q.filter(WorkflowRun.mode == mode.strip().upper())
    rows = q.order_by(WorkflowRun.started_at.desc()).limit(limit).all()
    run_ids = [r.run_id for r in rows]
    card_map = {}
    if run_ids:
        cards = db.query(RiskCard.run_id, RiskCard.card_id).filter(RiskCard.run_id.in_(run_ids)).all()
        card_map = {rid: cid for rid, cid in cards}
    return {
        "runs": [
            {
                "run_id": r.run_id,
                "symbol": r.symbol,
                "asset_class": r.asset_class,
                "horizon_tag": r.horizon_tag,
                "mode": r.mode,
                "status": r.status,
                "current_node": r.current_node,
                "llm_mode": r.llm_mode,
                "error_message": r.error_message,
                "timeline": r.timeline or [],
                "card_id": card_map.get(r.run_id),
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            }
            for r in rows
        ]
    }


@risk_router.get("/runs/{run_id}", dependencies=[Depends(verify_desk_session)])
async def get_run(run_id: str, db: Session = Depends(get_db)):
    r = db.query(WorkflowRun).filter_by(run_id=run_id).first()
    if r is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    card = db.query(RiskCard).filter_by(run_id=run_id).first()
    return {
        "run_id": r.run_id,
        "symbol": r.symbol,
        "asset_class": r.asset_class,
        "horizon_tag": r.horizon_tag,
        "mode": r.mode,
        "status": r.status,
        "current_node": r.current_node,
        "llm_mode": r.llm_mode,
        "error_message": r.error_message,
        "timeline": r.timeline or [],
        "card_id": card.card_id if card else None,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    }


# ---------------- Risk Cards & HITL ----------------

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
        "maturity_status": c.maturity_status,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "reviewed_at": c.reviewed_at.isoformat() if c.reviewed_at else None,
        "sha256_hash": audit.sha256_hash if audit else None,
        "card_payload": c.card_payload,
    }


@risk_router.get("/cards/pending", dependencies=[Depends(verify_desk_session)])
async def list_pending_cards(db: Session = Depends(get_db)):
    cards = db.query(RiskCard).filter_by(status="PENDING_REVIEW").order_by(RiskCard.created_at.desc()).all()
    return {"cards": [_serialize_card(c) for c in cards]}


@risk_router.get("/cards/{card_id}", dependencies=[Depends(verify_desk_session)])
async def get_card_detail(card_id: str, db: Session = Depends(get_db)):
    card = db.query(RiskCard).filter_by(card_id=card_id).first()
    if card is None:
        raise HTTPException(status_code=404, detail="体检卡不存在")
    audit = db.query(ReviewAudit).filter_by(card_id=card_id).first()
    return _serialize_card(card, audit)


@risk_router.post("/cards/{card_id}/decision", dependencies=[Depends(verify_desk_session)])
async def sign_off_card(card_id: str, payload: HumanDecisionRequest, db: Session = Depends(get_db)):
    try:
        card = submit_human_decision(db, card_id=card_id, decision=payload.decision, notes=payload.notes)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        msg = str(exc)
        code = 409 if "不可重复签发" in msg else 400
        raise HTTPException(status_code=code, detail=msg)
    audit = db.query(ReviewAudit).filter_by(card_id=card_id).first()
    return _serialize_card(card, audit)


# ---------------- Archive & Weekly Backtest ----------------

@risk_router.get("/archive", dependencies=[Depends(verify_desk_session)])
async def list_archive(limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)):
    cards = db.query(RiskCard).filter_by(status="ARCHIVED").order_by(RiskCard.reviewed_at.desc()).limit(limit).all()
    audits = {a.card_id: a for a in db.query(ReviewAudit).all()}
    return {"items": [_serialize_card(c, audits.get(c.card_id)) for c in cards]}


@risk_router.post("/backtest/run", dependencies=[Depends(verify_desk_session)])
async def trigger_weekly_backtest(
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
        "human_override_win_rate": bt.human_override_win_rate,
        "details": bt.details,
        "calibration_suggestions": bt.calibration_suggestions,
        "applied": bt.applied,
    }


@risk_router.get("/backtest/latest", dependencies=[Depends(verify_desk_session)])
async def get_latest_backtest(db: Session = Depends(get_db)):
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
            "human_override_win_rate": bt.human_override_win_rate,
            "details": bt.details,
            "calibration_suggestions": bt.calibration_suggestions,
            "applied": bt.applied,
        }
    }


@risk_router.post("/backtest/{backtest_id}/apply", dependencies=[Depends(verify_desk_session)])
async def apply_backtest_calibration(backtest_id: int, db: Session = Depends(get_db)):
    try:
        updated = apply_calibration_suggestions(db, backtest_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"applied": True, "thresholds": updated.model_dump()}


# ---------------- Rules, Feed Ingest & System Health ----------------

@risk_router.get("/rules", dependencies=[Depends(verify_desk_session)])
async def get_rules_config(db: Session = Depends(get_db)):
    thresholds, rounds = load_active_rule_config(db)
    sched_row = db.query(RuleConfig).filter_by(config_key="scheduler").first()
    sched_val = sched_row.config_value if sched_row and isinstance(sched_row.config_value, dict) else {}
    return {
        "thresholds": thresholds.model_dump(),
        "debate_rounds": rounds,
        "radar_cron_hour": int(sched_val.get("radar_cron_hour", settings.radar_cron_hour)),
        "radar_cron_minute": int(sched_val.get("radar_cron_minute", settings.radar_cron_minute)),
    }


@risk_router.put("/rules", dependencies=[Depends(verify_desk_session)])
async def update_rules_config(request: Request, payload: RuleConfigUpdateRequest, db: Session = Depends(get_db)):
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


@risk_router.post("/feeds/ingest", dependencies=[Depends(verify_ingest_token)])
async def ingest_feed_data(
    request: Request,
    payload: IngestFeedRequest,
    auto_radar: bool = Query(False),
    db: Session = Depends(get_db),
):
    provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db)
    saved = provider.save_ingested_feed(payload)
    if auto_radar:
        runner = _get_runner(request)
        await runner.run_radar(symbols=[payload.symbol.upper()])
    return {"status": "ok", **saved}


@risk_router.post("/system/backup", dependencies=[Depends(verify_desk_session)])
async def trigger_manual_backup():
    db_file = _sqlite_file_from_url(settings.database_url)
    if db_file is None or not db_file.exists():
        raise HTTPException(status_code=400, detail="当前数据库不是本地 SQLite 文件，无法执行文件备份")
    dest = await asyncio.to_thread(backup_sqlite_db, db_file, settings.backups_dir, 14, "manual")
    return {"backup_file": str(dest)}


@risk_router.post("/system/seed", dependencies=[Depends(verify_desk_session)])
async def reseed_samples(db: Session = Depends(get_db)):
    seeded = ensure_seed_samples(settings.user_feeds_dir)
    defaults = [
        ("GLD", "PM_ETF", "ALLOCATION", "SPDR Gold Shares"),
        ("SLV", "PM_ETF", "ALLOCATION", "iShares Silver Trust"),
        ("UGL", "PM_ETF", "ALLOCATION", "ProShares Ultra Gold (2x)"),
        ("SPY", "ETF", "ALLOCATION", "SPDR S&P 500 ETF"),
        ("HPREM", "ETF", "ALLOCATION", "Concentrated Credit ETF (样例)"),
        ("AAPL", "STOCK", "ALLOCATION", "Apple Inc."),
        ("REDFLAG", "STOCK", "ALLOCATION", "Apex Leverage Corp (暴雷样例)"),
    ]
    added = 0
    for sym, ac, hz, name in defaults:
        if db.query(WatchlistItem).filter_by(symbol=sym).first() is None:
            db.add(WatchlistItem(symbol=sym, asset_class=ac, horizon_tag=hz, display_name=name))
            added += 1
    db.commit()
    return {"seeded_symbols": seeded, "watchlist_added": added}


@risk_router.get("/system/status", dependencies=[Depends(verify_desk_session)])
async def get_system_status(request: Request, db: Session = Depends(get_db)):
    provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db)
    available = provider.list_available_symbols()
    backups = sorted(Path(settings.backups_dir).glob("risk_desk_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    scheduler = getattr(request.app.state, "risk_scheduler", None)
    router = LLMRouter()
    return {
        "llm_provider": settings.llm_provider,
        "llm_live_configured": router.is_live_configured(),
        "fast_model": settings.fast_model,
        "reasoning_model": settings.reasoning_model,
        "feeds_dir": str(Path(settings.user_feeds_dir).resolve()),
        "available_feed_symbols": available,
        "pending_cards_count": db.query(RiskCard).filter_by(status="PENDING_REVIEW").count(),
        "archived_cards_count": db.query(RiskCard).filter_by(status="ARCHIVED").count(),
        "latest_backup": str(backups[0].name) if backups else None,
        "backup_count": len(backups),
        "scheduler_jobs": scheduler.get_jobs_summary() if scheduler else [],
        "timezone": settings.scheduler_timezone,
    }


@risk_router.get("/system/logs", dependencies=[Depends(verify_desk_session)])
async def get_system_logs(
    limit: int = Query(200, ge=1, le=1000),
    level: str = Query("ALL"),
    q: str = Query(""),
):
    return await asyncio.to_thread(read_system_logs, settings.logs_dir, limit, level, q)


@risk_router.get("/system/logs/download", dependencies=[Depends(verify_desk_session)])
async def download_system_logs():
    content = await asyncio.to_thread(read_raw_log_text, settings.logs_dir)
    return PlainTextResponse(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="risk_desk.log"'},
    )


@risk_router.post("/system/logs/clear", dependencies=[Depends(verify_desk_session)])
async def truncate_system_logs():
    return await asyncio.to_thread(clear_system_logs, settings.logs_dir)
