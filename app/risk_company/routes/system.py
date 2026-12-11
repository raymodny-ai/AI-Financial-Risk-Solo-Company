"""Feed ingestion, SQLite backups, seed samples, status, and backend logs endpoints."""
import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.database import get_db
from app.risk_company.auth import verify_desk_session, verify_ingest_token
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import IngestFeedRequest
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.log_service import clear_system_logs, read_raw_log_text, read_system_logs
from app.risk_company.models import RiskCard, WatchlistItem
from app.risk_company.routes.deps import get_runner
from app.risk_company.scheduler import _sqlite_file_from_url, backup_sqlite_db
from app.risk_company.schemas import FetchFeedRequest

router = APIRouter()


@router.post("/feeds/ingest", dependencies=[Depends(verify_ingest_token)])
async def ingest_feed_data(
    request: Request,
    payload: IngestFeedRequest,
    auto_radar: bool = Query(False),
    db: Session = Depends(get_db),
):
    provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db)
    saved = await asyncio.to_thread(provider.save_ingested_feed, payload)
    if auto_radar:
        runner = get_runner(request)
        await runner.run_radar(symbols=[payload.symbol.upper()])
    return {"status": "ok", **saved}


@router.post("/feeds/fetch", dependencies=[Depends(verify_desk_session)])
def fetch_feed_online(
    payload: FetchFeedRequest,
    db: Session = Depends(get_db),
):
    """Manually fetch latest daily OHLCV bars online and cache to user_feeds/bars/."""
    provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db, auto_fetch=True)
    result = provider.ensure_market_data(
        symbol=payload.symbol,
        asset_class=payload.asset_class,
        force=payload.force,
    )
    return {"status": "ok" if result.get("fetched") else "skipped", **result}


@router.post("/system/backup", dependencies=[Depends(verify_desk_session)])
async def trigger_manual_backup():
    db_file = _sqlite_file_from_url(settings.database_url)
    if db_file is None or not db_file.exists():
        raise HTTPException(status_code=400, detail="当前数据库不是本地 SQLite 文件，无法执行文件备份")
    dest = await asyncio.to_thread(backup_sqlite_db, db_file, settings.backups_dir, 14, "manual")
    return {"backup_file": str(dest)}


@router.post("/system/seed", dependencies=[Depends(verify_desk_session)])
def reseed_samples(db: Session = Depends(get_db)):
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


@router.get("/system/status", dependencies=[Depends(verify_desk_session)])
def get_system_status(request: Request, db: Session = Depends(get_db)):
    provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db)
    available = provider.list_available_symbols()
    backups = sorted(Path(settings.backups_dir).glob("risk_desk_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    scheduler = getattr(request.app.state, "risk_scheduler", None)
    router_cfg = LLMRouter()
    return {
        "llm_provider": settings.llm_provider,
        "llm_live_configured": router_cfg.is_live_configured(),
        "fast_model": settings.fast_model,
        "reasoning_model": settings.reasoning_model,
        "feeds_dir": str(Path(settings.user_feeds_dir).resolve()),
        "auto_market_fetch_enabled": settings.enable_auto_market_fetch,
        "available_feed_symbols": available,
        "pending_cards_count": db.query(RiskCard).filter_by(status="PENDING_REVIEW").count(),
        "archived_cards_count": db.query(RiskCard).filter_by(status="ARCHIVED").count(),
        "latest_backup": str(backups[0].name) if backups else None,
        "backup_count": len(backups),
        "scheduler_jobs": scheduler.get_jobs_summary() if scheduler else [],
        "timezone": settings.scheduler_timezone,
    }


@router.get("/system/logs", dependencies=[Depends(verify_desk_session)])
async def get_system_logs(
    limit: int = Query(200, ge=1, le=1000),
    level: str = Query("ALL"),
    q: str = Query(""),
):
    return await asyncio.to_thread(read_system_logs, settings.logs_dir, limit, level, q)


@router.get("/system/logs/download", dependencies=[Depends(verify_desk_session)])
async def download_system_logs():
    content = await asyncio.to_thread(read_raw_log_text, settings.logs_dir)
    return PlainTextResponse(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="risk_desk.log"'},
    )


@router.post("/system/logs/clear", dependencies=[Depends(verify_desk_session)])
async def truncate_system_logs():
    return await asyncio.to_thread(clear_system_logs, settings.logs_dir)
