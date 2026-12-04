"""
Main FastAPI application for Solo AI Risk Desk (and optional legacy routes).
"""
import asyncio
import logging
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
    if settings.enable_scheduler:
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
    logger.info("Shutting down Solo AI Risk Desk...")


app = FastAPI(
    title="1人AI财经风险分析公司工作台 (Solo AI Risk Desk)",
    description="面向美股与主流贵金属 ETF 的入场前多智能体风险评估与人工终审工作台",
    version="2.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

if not settings.debug:
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=["*"],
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

# Optionally mount legacy gold-news routes when legacy NLP packages are installed
_legacy_mounted = False
try:
    from app.api.routes import router as legacy_router

    app.include_router(
        legacy_router,
        prefix=f"/api/{settings.api_version}",
        tags=["legacy"],
    )
    _legacy_mounted = True
except ImportError as exc:
    logger.info(f"Legacy routes skipped (missing optional dependencies): {exc}")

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
