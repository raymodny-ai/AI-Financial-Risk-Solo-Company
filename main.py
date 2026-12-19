"""
Main FastAPI application for Solo AI Risk Desk (and optional legacy routes).
"""
import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
import time

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

from app.core.config import settings
from app.models.database import SessionLocal, create_tables
from app.risk_company.api import risk_router
from app.risk_company.mcp import mcp_router
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.models import RuleConfig, WatchlistItem
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from app.risk_company.scheduler import RiskScheduler

logging.basicConfig(
    level=getattr(logging, settings.log_level),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def _bootstrap_defaults() -> None:
    """Seed offline sample data and default watchlist on brand-new NAS deployment."""
    feeds_path = Path(settings.user_feeds_dir)
    bars_dir = feeds_path / "bars"
    if not bars_dir.exists() or not any(bars_dir.glob("*.csv")):
        ensure_seed_samples(feeds_path)

    with SessionLocal() as db:
        if db.query(WatchlistItem).count() == 0:
            defaults = [
                ("GLD", "PM_ETF", "ALLOCATION", "SPDR Gold Shares"),
                ("SLV", "PM_ETF", "ALLOCATION", "iShares Silver Trust"),
                ("UGL", "PM_ETF", "ALLOCATION", "ProShares Ultra Gold (2x)"),
                ("SPY", "ETF", "ALLOCATION", "SPDR S&P 500 ETF"),
                ("HPREM", "ETF", "ALLOCATION", "Concentrated Credit ETF (样例)"),
                ("AAPL", "STOCK", "ALLOCATION", "Apple Inc."),
                ("REDFLAG", "STOCK", "ALLOCATION", "Apex Leverage Corp (暴雷样例)"),
            ]
            for sym, ac, hz, name in defaults:
                db.add(WatchlistItem(symbol=sym, asset_class=ac, horizon_tag=hz, display_name=name))
            db.commit()


def _acquire_single_worker_lock(logs_dir: str):
    """Acquire non-blocking advisory lock so APScheduler/in-memory semaphores never run in duplicate workers."""
    if os.name == "nt":
        return None
    try:
        import fcntl

        lock_path = Path(logs_dir) / ".solo_desk_worker.lock"
        fp = open(lock_path, "w", encoding="utf-8")
        fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        fp.write(str(os.getpid()))
        fp.flush()
        return fp
    except BlockingIOError:
        logger.error("检测到多 Worker 并发启动！APScheduler 与单卡信号量仅允许 --workers 1，当前进程将跳过重复调度器。")
        return False
    except Exception as exc:
        logger.warning("单 Worker 进程锁初始化异常（忽略并继续）: %s", exc)
        return None


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    logger.info("Starting up Solo AI Risk Desk...")

    try:
        create_tables()
        logger.info("Database tables created successfully")
    except Exception as e:
        logger.error(f"Error creating database tables: {e}")

    for folder in (settings.user_feeds_dir, settings.backups_dir, settings.logs_dir):
        Path(folder).mkdir(parents=True, exist_ok=True)

    # Configure rotating file handler under logs_dir
    log_file = Path(settings.logs_dir) / "risk_desk.log"
    root_logger = logging.getLogger()
    if not any(isinstance(h, RotatingFileHandler) for h in root_logger.handlers):
        fh = RotatingFileHandler(str(log_file), maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s"))
        root_logger.addHandler(fh)

    if getattr(app.state, "risk_runner", None) is None:
        _bootstrap_defaults()
        app.state.risk_runner = RiskWorkflowRunner(
            session_factory=SessionLocal,
            feeds_dir=settings.user_feeds_dir,
            router=LLMRouter(),
            max_concurrent_deep_dives=settings.max_concurrent_deep_dives,
        )

    async def _bg_resume():
        try:
            resumed = await app.state.risk_runner.resume_interrupted_runs()
            if resumed:
                logger.info("Resumed interrupted workflow runs: %s", resumed)
        except Exception as exc:
            logger.warning("Failed resuming interrupted runs: %s", exc)

    resume_task = asyncio.create_task(_bg_resume())

    scheduler = None
    worker_lock = _acquire_single_worker_lock(settings.logs_dir)
    if settings.enable_scheduler and worker_lock is not False:
        sf = getattr(app.state, "risk_session_factory", None) or SessionLocal
        r_hour, r_min = settings.radar_cron_hour, settings.radar_cron_minute
        with sf() as db:
            s_row = db.query(RuleConfig).filter_by(config_key="scheduler").first()
            if s_row and isinstance(s_row.config_value, dict):
                r_hour = int(s_row.config_value.get("radar_cron_hour", r_hour))
                r_min = int(s_row.config_value.get("radar_cron_minute", r_min))
        scheduler = RiskScheduler(app.state.risk_runner, session_factory=sf, radar_hour=r_hour, radar_minute=r_min)
        scheduler.start()
        app.state.risk_scheduler = scheduler

    yield

    if not resume_task.done():
        resume_task.cancel()
    if scheduler is not None:
        scheduler.stop()
    if worker_lock and worker_lock is not False:
        try:
            worker_lock.close()
        except Exception:
            pass
    logger.info("Shutting down Solo AI Risk Desk...")


app = FastAPI(
    title="1人AI财经风险分析公司工作台 (Solo AI Risk Desk)",
    description="面向美股与主流贵金属 ETF 的入场前多智能体风险评估与人工终审工作台",
    version="2.0.0",
    lifespan=lifespan,
)

_allowed_origins = settings.allowed_origins_list
_allow_credentials = bool(_allowed_origins) and "*" not in _allowed_origins
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins or ["http://localhost:8080", "http://127.0.0.1:8080"],
    allow_credentials=_allow_credentials,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "X-CSRF-Token", "X-Ingest-Token", "Authorization"],
)

if not settings.debug:
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=settings.allowed_hosts_list or ["localhost", "127.0.0.1", "testserver"],
    )


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start_time = time.time()
    try:
        response = await call_next(request)
        process_time = time.time() - start_time
        response.headers["X-Process-Time"] = str(process_time)
        return response
    except Exception as e:
        logger.error(f"{request.method} {request.url.path} - Error: {str(e)}")
        raise


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {str(exc)}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"error": "Internal server error", "detail": "An unexpected error occurred."},
    )


# Mount Solo AI Risk Desk API
app.include_router(
    risk_router,
    prefix=f"/api/{settings.api_version}/risk",
    tags=["risk-desk"],
)

# Mount Dual-Mode MCP Streamable HTTP endpoint (/mcp)
app.include_router(
    mcp_router,
    tags=["mcp"],
)

# Optionally mount legacy gold-news routes only when explicitly enabled
_legacy_mounted = False
if settings.enable_legacy_routes:
    try:
        from app.api.routes import router as legacy_router

        app.include_router(
            legacy_router,
            prefix=f"/api/{settings.api_version}",
            tags=["legacy"],
        )
        _legacy_mounted = True
    except ImportError as exc:
        logger.warning(f"Legacy routes skipped (missing optional dependencies): {exc}")

if not _legacy_mounted:
    @app.get(f"/api/{settings.api_version}/health")
    async def health_check_fallback():
        return {"status": "healthy", "timestamp": datetime.now().isoformat(), "version": "2.0.0"}


@app.get("/api/info")
async def api_info():
    return {
        "name": "Solo AI Risk Desk API",
        "version": "2.0.0",
        "endpoints": {
            "risk_workbench": "/api/v1/risk/system/status",
            "watchlist": "/api/v1/risk/watchlist",
            "radar": "/api/v1/risk/radar/run",
            "deep_dive": "/api/v1/risk/deep-dive/run",
            "pending_cards": "/api/v1/risk/cards/pending",
            "mcp": "/mcp",
            "health": "/api/v1/health",
        },
    }


FRONTEND_DIST = Path(__file__).resolve().parent / "frontend" / "dist"
if (FRONTEND_DIST / "assets").exists():
    app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST / "assets")), name="frontend-assets")


@app.get("/")
async def root():
    index_html = FRONTEND_DIST / "index.html"
    if index_html.exists():
        return FileResponse(str(index_html))
    return {
        "message": "Solo AI Risk Desk API",
        "version": "2.0.0",
        "docs": "/docs",
        "api_info": "/api/info",
        "health": "/api/v1/health",
    }


if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host=settings.api_host,
        port=settings.api_port,
        reload=settings.debug,
        log_level=settings.log_level.lower(),
        access_log=True,
    )
