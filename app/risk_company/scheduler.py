"""APScheduler background jobs and safe online SQLite backup retention."""
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import SessionLocal
from app.risk_company.data_providers.adapters.capital_market_news import CapitalMarketNewsAdapter
from app.risk_company.data_providers.adapters.daily_macro_brief import DailyMacroBriefAdapter
from app.risk_company.data_providers.adapters.google_trends import GoogleTrendsFinanceAdapter
from app.risk_company.data_providers.adapters.nq_gamma_brief import NqGammaBriefAdapter
from app.risk_company.data_providers.adapters.pm_intel_feeds import PmIntelFeedsAdapter
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.models import WatchlistItem
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from app.risk_company.review.backtest import run_weekly_backtest

logger = logging.getLogger(__name__)


def backup_sqlite_db(
    db_path: str | Path,
    backups_dir: str | Path,
    keep: int = 14,
    tag: Optional[str] = None,
) -> Path:
    """Perform safe online SQLite backup (WAL-compatible) and prune old copies."""
    src_path = Path(db_path)
    if not src_path.exists():
        raise FileNotFoundError(f"Database file not found: {src_path}")

    bdir = Path(backups_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    suffix = f"_{tag}" if tag else ""
    dest_path = bdir / f"risk_desk_{ts}{suffix}.db"

    src_conn = sqlite3.connect(str(src_path))
    dst_conn = sqlite3.connect(str(dest_path))
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    existing = sorted(bdir.glob("risk_desk_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old_file in existing[keep:]:
        old_file.unlink(missing_ok=True)

    return dest_path


def _sqlite_file_from_url(database_url: str) -> Optional[Path]:
    if not database_url.startswith("sqlite:///"):
        return None
    raw = database_url.replace("sqlite:///", "", 1)
    if not raw or raw == ":memory:":
        return None
    return Path(raw)


class RiskScheduler:
    """In-process APScheduler managing daily radar, weekly deep dive, weekly backtest, and DB backups."""

    def __init__(
        self,
        runner: RiskWorkflowRunner,
        session_factory: Optional[sessionmaker] = None,
        radar_hour: Optional[int] = None,
        radar_minute: Optional[int] = None,
    ):
        self.runner = runner
        self.session_factory = session_factory or runner.session_factory or SessionLocal
        self.tz = ZoneInfo(settings.scheduler_timezone)
        self.scheduler = AsyncIOScheduler(timezone=self.tz)
        self.radar_hour = settings.radar_cron_hour if radar_hour is None else radar_hour
        self.radar_minute = settings.radar_cron_minute if radar_minute is None else radar_minute
        self._started = False

    async def _job_daily_radar(self) -> None:
        logger.info("Scheduled job: running daily lightweight radar...")
        await self.runner.run_radar()

    async def _job_weekly_deep_dive(self) -> None:
        logger.info("Scheduled job: running weekly full watchlist deep dive...")
        with self.session_factory() as db:
            items = db.query(WatchlistItem).filter_by(enabled=True).all()
            targets = [(i.symbol, AssetClass(i.asset_class), HorizonTag(i.horizon_tag)) for i in items]
        run_ids = [
            self.runner.create_deep_dive_run(sym, ac, hz, focus_note="周度全盘定期体检")
            for sym, ac, hz in targets
        ]
        if run_ids:
            await self.runner.execute_deep_dive_batch(run_ids)

    async def _job_weekly_backtest(self) -> None:
        logger.info("Scheduled job: running weekly cohort backtest...")
        with self.session_factory() as db:
            provider = UserFeedDataProvider(self.runner.feeds_dir, db_session=db)
            run_weekly_backtest(db, provider)

    def _job_daily_backup(self) -> None:
        db_file = _sqlite_file_from_url(settings.database_url)
        if db_file and db_file.exists():
            dest = backup_sqlite_db(db_file, settings.backups_dir, keep=14)
            logger.info("Scheduled SQLite backup created: %s", dest)

    def _job_daily_morning_intel_sync(self) -> None:
        """Zero-LLM 08:00 Asia/Shanghai deterministic refresh: Google Trends finance + PM full-stack intel."""
        logger.info("Scheduled job: running 08:00 Beijing Google Trends + PM intel deterministic sync...")
        try:
            with self.session_factory() as db:
                wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
                wl_terms = {w.symbol: (w.display_name or w.symbol) for w in wl_rows}
            gt_res = GoogleTrendsFinanceAdapter(feeds_dir=self.runner.feeds_dir).sync_now(watchlist_terms=wl_terms)
            logger.info(
                "Daily Google Trends sync finished: ok=%s finance=%s watchlist_hits=%s",
                gt_res.get("ok"),
                gt_res.get("finance_count"),
                gt_res.get("watchlist_hit_count"),
            )
        except Exception as exc:
            logger.warning("Daily Google Trends sync failed: %s", exc)
        try:
            pm_res = PmIntelFeedsAdapter(feeds_dir=self.runner.feeds_dir).sync_now()
            logger.info("Daily PM intel sync finished: ok=%s", pm_res.get("ok"))
        except Exception as exc:
            logger.warning("Daily PM intel sync failed: %s", exc)
        try:
            with self.session_factory() as db:
                wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
                wl_terms = {w.symbol: (w.display_name or w.symbol) for w in wl_rows}
            cn_res = CapitalMarketNewsAdapter(feeds_dir=self.runner.feeds_dir).sync_now(watchlist_terms=wl_terms)
            logger.info(
                "Daily Beijing 5-source capital news sync finished: ok=%s items=%s pdf=%s",
                cn_res.get("ok"),
                cn_res.get("item_count"),
                bool(cn_res.get("pdf_path")),
            )
        except Exception as exc:
            logger.warning("Daily Beijing capital news sync failed: %s", exc)

    def _job_daily_us_premarket_news_sync(self) -> None:
        """Zero-LLM 08:00 America/New_York deterministic 5-source capital news + dynamic A4 PDF (replaces legacy FinPanel cron)."""
        logger.info("Scheduled job: running 08:00 ET 5-source capital market news + PDF sync...")
        try:
            with self.session_factory() as db:
                wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
                wl_terms = {w.symbol: (w.display_name or w.symbol) for w in wl_rows}
            res = CapitalMarketNewsAdapter(feeds_dir=self.runner.feeds_dir).sync_now(watchlist_terms=wl_terms)
            logger.info(
                "Daily 08:00 ET capital news sync finished: ok=%s items=%s pdf=%s",
                res.get("ok"),
                res.get("item_count"),
                res.get("pdf_path"),
            )
        except Exception as exc:
            logger.warning("Daily 08:00 ET capital news sync failed: %s", exc)

    def _job_daily_nq_gamma_brief_sync(self) -> None:
        """Zero-LLM Mon-Fri 17:00 America/New_York deterministic NQ 0DTE gamma/vanna/charm/ZGL sync (replaces legacy nq-gamma-brief cron)."""
        logger.info("Scheduled job: running Mon-Fri 17:00 ET NQ 0DTE gamma brief deterministic sync...")
        try:
            res = NqGammaBriefAdapter(feeds_dir=self.runner.feeds_dir).sync_now()
            logger.info(
                "Daily NQ Gamma sync finished: ok=%s session=%s gamma_frames=%s invariant_ok=%s",
                res.get("ok"),
                res.get("session"),
                res.get("gamma_frames"),
                res.get("invariant_ok"),
            )
        except Exception as exc:
            logger.warning("Daily NQ Gamma sync failed: %s", exc)

    def _job_daily_us_macro_brief_sync(self) -> None:
        """Zero-LLM Mon-Fri 10:00 America/New_York deterministic refresh: CBOE 3-chain gamma + 39 FRED + TreasuryDirect + Calendar."""
        logger.info("Scheduled job: running Mon-Fri 10:00 ET US Daily Macro Brief deterministic sync...")
        try:
            res = DailyMacroBriefAdapter(feeds_dir=self.runner.feeds_dir).sync_now()
            logger.info(
                "Daily US Macro Brief sync finished: ok=%s as_of=%s fred_mirrored=%s",
                res.get("ok"),
                res.get("as_of_session"),
                res.get("fred_mirrored_count"),
            )
        except Exception as exc:
            logger.warning("Daily US Macro Brief sync failed: %s", exc)

    def reschedule_radar(self, hour: int, minute: int) -> None:
        self.radar_hour = hour
        self.radar_minute = minute
        if self._started:
            self.scheduler.reschedule_job(
                "daily_radar",
                trigger=CronTrigger(day_of_week="mon-fri", hour=hour, minute=minute, timezone=self.tz),
            )

    def start(self) -> None:
        if self._started:
            return
        self.scheduler.add_job(
            self._job_daily_radar,
            CronTrigger(day_of_week="mon-fri", hour=self.radar_hour, minute=self.radar_minute, timezone=self.tz),
            id="daily_radar",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_weekly_deep_dive,
            CronTrigger(day_of_week="sat", hour=settings.weekly_deep_cron_hour, minute=0, timezone=self.tz),
            id="weekly_deep_dive",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_weekly_backtest,
            CronTrigger(day_of_week="sun", hour=settings.weekly_backtest_cron_hour, minute=0, timezone=self.tz),
            id="weekly_backtest",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_daily_backup,
            CronTrigger(hour=settings.backup_cron_hour, minute=0, timezone=self.tz),
            id="daily_backup",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_daily_morning_intel_sync,
            CronTrigger(hour=8, minute=0, timezone=ZoneInfo("Asia/Shanghai")),
            id="daily_morning_intel_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_daily_us_macro_brief_sync,
            CronTrigger(day_of_week="mon-fri", hour=10, minute=0, timezone=ZoneInfo("America/New_York")),
            id="daily_us_macro_brief_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_daily_us_premarket_news_sync,
            CronTrigger(hour=8, minute=0, timezone=ZoneInfo("America/New_York")),
            id="daily_us_premarket_news_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_daily_nq_gamma_brief_sync,
            CronTrigger(day_of_week="mon-fri", hour=17, minute=0, timezone=ZoneInfo("America/New_York")),
            id="daily_nq_gamma_brief_sync",
            replace_existing=True,
        )
        self.scheduler.start()
        self._started = True

    def stop(self) -> None:
        if self._started:
            self.scheduler.shutdown(wait=False)
            self._started = False

    def get_jobs_summary(self):
        return [
            {
                "id": job.id,
                "next_run_time": job.next_run_time.isoformat() if job.next_run_time else None,
                "trigger": str(job.trigger),
            }
            for job in self.scheduler.get_jobs()
        ]
