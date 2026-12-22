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
from app.risk_company.agents.secretary import deliver_scheduled_briefing, notify_intraday_p1_alerts
from app.risk_company.data_providers.adapters.capital_market_news import CapitalMarketNewsAdapter
from app.risk_company.data_providers.adapters.daily_macro_brief import DailyMacroBriefAdapter
from app.risk_company.data_providers.adapters.google_trends import GoogleTrendsFinanceAdapter
from app.risk_company.data_providers.adapters.intraday_sentinel import IntradaySentinelAdapter, is_us_rth_window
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

    def _load_watchlist_terms(self) -> dict[str, str]:
        with self.session_factory() as db:
            wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
            return {w.symbol: (w.display_name or w.symbol) for w in wl_rows}

    def _job_daily_asia_morning_sync(self) -> None:
        """Zero-LLM 08:00 Asia/Shanghai refresh: Google Trends + 5-source Capital News + Asia SGE/PM feeds."""
        logger.info("Scheduled job [Asia Morning 08:00 CST]: syncing Trends + Capital News + PM/SGE...")
        wl_terms = self._load_watchlist_terms()
        for label, fn in (
            ("GoogleTrends", lambda: GoogleTrendsFinanceAdapter(feeds_dir=self.runner.feeds_dir).sync_now(watchlist_terms=wl_terms)),
            ("CapitalNews", lambda: CapitalMarketNewsAdapter(feeds_dir=self.runner.feeds_dir).sync_now(watchlist_terms=wl_terms)),
            ("PmIntel", lambda: PmIntelFeedsAdapter(feeds_dir=self.runner.feeds_dir).sync_now()),
        ):
            try:
                res = fn()
                logger.info("[Asia Morning] %s sync ok=%s", label, res.get("ok"))
            except Exception as exc:
                logger.warning("[Asia Morning] %s sync failed: %s", label, exc)

    def _job_premarket_data_sync(self) -> None:
        """Zero-LLM Mon-Fri 08:15 America/New_York pre-market refresh: 5-source News + PDF + Trends + PM/SGE + 08:00 ET SOFR."""
        logger.info("Scheduled job [Pre-Market 08:15 ET]: refreshing overnight news, PDF, trends, SGE & SOFR...")
        wl_terms = self._load_watchlist_terms()
        for label, fn in (
            ("CapitalNews+PDF", lambda: CapitalMarketNewsAdapter(feeds_dir=self.runner.feeds_dir).sync_now(watchlist_terms=wl_terms)),
            ("GoogleTrends", lambda: GoogleTrendsFinanceAdapter(feeds_dir=self.runner.feeds_dir).sync_now(watchlist_terms=wl_terms)),
            ("PmIntel(Asia/EU)", lambda: PmIntelFeedsAdapter(feeds_dir=self.runner.feeds_dir).sync_now(include_cftc=False)),
            ("DailyMacro(SOFR/Cal)", lambda: DailyMacroBriefAdapter(feeds_dir=self.runner.feeds_dir).sync_now()),
        ):
            try:
                res = fn()
                logger.info("[Pre-Market 08:15 ET] %s ok=%s", label, res.get("ok"))
            except Exception as exc:
                logger.warning("[Pre-Market 08:15 ET] %s failed: %s", label, exc)

    def _job_secretary_premarket_delivery(self) -> None:
        """Mon-Fri 08:45 America/New_York (45m before open): refresh 08:30 ET FRED releases & deliver Pre-Market Briefing."""
        logger.info("Scheduled job [Pre-Market Delivery 08:45 ET]: capturing 08:30 ET macro releases & delivering Secretary Pre-Market Briefing...")
        try:
            DailyMacroBriefAdapter(feeds_dir=self.runner.feeds_dir).sync_now()
        except Exception as exc:
            logger.warning("[Pre-Market 08:45 ET] 08:30 macro refresh failed: %s", exc)
        try:
            with self.session_factory() as db:
                out = deliver_scheduled_briefing(db, edition="pre_market", feeds_dir=self.runner.feeds_dir)
            logger.info("[Pre-Market 08:45 ET] Secretary delivered: %s", out)
        except Exception as exc:
            logger.warning("[Pre-Market 08:45 ET] Secretary delivery failed: %s", exc)

    def _job_intraday_market_sentinel(self) -> None:
        """Zero-LLM Mon-Fri 09:30-16:00 ET every 20 minutes: Yahoo 5m + NQ 0DTE live + 5 breaking news wires."""
        if not is_us_rth_window():
            return
        logger.info("Scheduled job [Intraday Sentinel 20m]: running silent US RTH patrol...")
        try:
            with self.session_factory() as db:
                wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
                wl_payload = [
                    {
                        "symbol": w.symbol,
                        "display_name": w.display_name,
                        "asset_class": w.asset_class,
                        "is_holding": bool(w.is_holding),
                    }
                    for w in wl_rows
                ]
            res = IntradaySentinelAdapter(feeds_dir=self.runner.feeds_dir).patrol_now(watchlist_items=wl_payload)
            logger.info(
                "[Intraday Sentinel] ok=%s quotes=%s new_alerts=%s (P1=%s) suppressed=%s",
                res.get("ok"),
                res.get("quotes_count"),
                res.get("new_alerts_count"),
                res.get("new_p1_count"),
                res.get("suppressed_by_cooldown"),
            )
            if res.get("new_p1_count", 0) > 0:
                with self.session_factory() as db:
                    notify_intraday_p1_alerts(db, res)
        except Exception as exc:
            logger.warning("[Intraday Sentinel] patrol failed: %s", exc)

    def _job_daily_nq_gamma_brief_sync(self) -> None:
        """Zero-LLM Mon-Fri 17:00 America/New_York (1h post-close): NQ 0DTE 780-frame gamma/vanna/charm/ZGL sync."""
        logger.info("Scheduled job [Post-Close 17:00 ET]: running NQ 0DTE gamma brief deterministic sync...")
        try:
            res = NqGammaBriefAdapter(feeds_dir=self.runner.feeds_dir).sync_now()
            logger.info(
                "[Post-Close 17:00 ET] NQ Gamma ok=%s session=%s gamma_frames=%s invariant_ok=%s",
                res.get("ok"),
                res.get("session"),
                res.get("gamma_frames"),
                res.get("invariant_ok"),
            )
        except Exception as exc:
            logger.warning("[Post-Close 17:00 ET] NQ Gamma sync failed: %s", exc)

    def _job_postclose_market_and_pm_sync(self) -> None:
        """Zero-LLM Mon-Fri 17:15 America/New_York (1h15m post-close): CBOE 3-chain final Gamma + 39 FRED (Thu H.4.1) + PM 27-series & Fri CFTC COT."""
        logger.info("Scheduled job [Post-Close 17:15 ET]: syncing CBOE 3-chain Gamma + 39 FRED + PM full-stack (with CFTC COT)...")
        try:
            mb_res = DailyMacroBriefAdapter(feeds_dir=self.runner.feeds_dir).sync_now()
            logger.info(
                "[Post-Close 17:15 ET] DailyMacroBrief ok=%s as_of=%s fred_mirrored=%s",
                mb_res.get("ok"),
                mb_res.get("as_of_session"),
                mb_res.get("fred_mirrored_count"),
            )
        except Exception as exc:
            logger.warning("[Post-Close 17:15 ET] DailyMacroBrief sync failed: %s", exc)
        try:
            pm_res = PmIntelFeedsAdapter(feeds_dir=self.runner.feeds_dir).sync_now()
            logger.info("[Post-Close 17:15 ET] PmIntel ok=%s", pm_res.get("ok"))
        except Exception as exc:
            logger.warning("[Post-Close 17:15 ET] PmIntel sync failed: %s", exc)

    def _job_secretary_postclose_delivery(self) -> None:
        """Mon-Fri 18:15 America/New_York (after 18:00 daily_radar): deliver Secretary Post-Close Full Review Briefing."""
        logger.info("Scheduled job [Post-Close Delivery 18:15 ET]: delivering Secretary Post-Close Briefing...")
        try:
            with self.session_factory() as db:
                out = deliver_scheduled_briefing(db, edition="post_close", feeds_dir=self.runner.feeds_dir)
            logger.info("[Post-Close 18:15 ET] Secretary delivered: %s", out)
        except Exception as exc:
            logger.warning("[Post-Close 18:15 ET] Secretary delivery failed: %s", exc)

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
        # === Pre-Market Chain (Asia 08:00 CST -> US 08:15 ET -> Secretary Pre-Market Delivery 08:45 ET) ===
        self.scheduler.add_job(
            self._job_daily_asia_morning_sync,
            CronTrigger(hour=8, minute=0, timezone=ZoneInfo("Asia/Shanghai")),
            id="daily_asia_morning_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_premarket_data_sync,
            CronTrigger(day_of_week="mon-fri", hour=8, minute=15, timezone=ZoneInfo("America/New_York")),
            id="premarket_data_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_secretary_premarket_delivery,
            CronTrigger(day_of_week="mon-fri", hour=8, minute=45, timezone=ZoneInfo("America/New_York")),
            id="secretary_premarket_delivery",
            replace_existing=True,
        )
        # === Intraday RTH Sentinel (Mon-Fri 09:30-16:00 ET every 20 minutes: :10, :30, :50; 09:10 auto-skipped by RTH check) ===
        self.scheduler.add_job(
            self._job_intraday_market_sentinel,
            CronTrigger(day_of_week="mon-fri", hour="9-15", minute="10,30,50", timezone=ZoneInfo("America/New_York")),
            id="intraday_market_sentinel",
            replace_existing=True,
        )
        # === Post-Close Chain (17:00 NQ 0DTE -> 17:15 CBOE+FRED+PM -> 18:00 Radar -> 18:15 Secretary Post-Close Delivery) ===
        self.scheduler.add_job(
            self._job_daily_nq_gamma_brief_sync,
            CronTrigger(day_of_week="mon-fri", hour=17, minute=0, timezone=ZoneInfo("America/New_York")),
            id="daily_nq_gamma_brief_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_postclose_market_and_pm_sync,
            CronTrigger(day_of_week="mon-fri", hour=17, minute=15, timezone=ZoneInfo("America/New_York")),
            id="postclose_market_and_pm_sync",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._job_secretary_postclose_delivery,
            CronTrigger(day_of_week="mon-fri", hour=18, minute=15, timezone=ZoneInfo("America/New_York")),
            id="secretary_postclose_delivery",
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
