"""Tests for Department 5 weekly cohort maturity backtest, calibration, and SQLite backup."""
from datetime import date, timedelta
import time
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.database import Base
from app.risk_company.data_providers.provider import UserFeedDataProvider, get_xnys_calendar
from app.risk_company.models import PostMortemLesson, ReviewAudit, RiskCard, WeeklyBacktest, WorkflowRun
from app.risk_company.review.backtest import run_weekly_backtest
from app.risk_company.scheduler import backup_sqlite_db


def _make_session_factory(tmp_path):
    db_path = tmp_path / "bt_test.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    return db_path, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def test_weekly_backtest_ignores_immature_cards_and_scores_matured(tmp_path):
    feeds_dir = tmp_path / "feeds"
    (feeds_dir / "bars").mkdir(parents=True, exist_ok=True)
    _, SessionLocal = _make_session_factory(tmp_path)

    cal = get_xnys_calendar()
    sessions = [s.date() for s in cal.sessions_in_range(pd.Timestamp("2026-08-01"), pd.Timestamp("2026-12-02"))]
    # CRASHSTOCK: crashes -25% after 2026-08-20 (matured >=60 sessions ALLOCATION card)
    entry_alloc_date = date(2026, 8, 20)
    rows_crash = []
    for d in sessions:
        px = 100.0 if d <= entry_alloc_date else 72.0
        rows_crash.append({"date": d.isoformat(), "open": px, "high": px, "low": px, "close": px, "adj_close": px, "volume": 1_000_000})
    pd.DataFrame(rows_crash).to_csv(feeds_dir / "bars" / "CRASHSTK.csv", index=False)

    # FRESHSTK: signed off only 2 days ago (2026-11-30) as ALLOCATION -> must stay PENDING_MATURITY!
    pd.DataFrame(rows_crash).to_csv(feeds_dir / "bars" / "FRESHSTK.csv", index=False)

    with SessionLocal() as db:
        db.add(WorkflowRun(run_id="R1", symbol="CRASHSTK", asset_class="STOCK", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        db.add(WorkflowRun(run_id="R2", symbol="FRESHSTK", asset_class="STOCK", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        db.add(
            RiskCard(
                card_id="C-MATURED",
                run_id="R1",
                symbol="CRASHSTK",
                asset_class="STOCK",
                horizon_tag="ALLOCATION",
                as_of_date=entry_alloc_date,
                ai_rating="LOW_GREEN",
                status="ARCHIVED",
                human_decision="REJECT",  # Human caught what AI missed -> tighten calibration!
                card_payload={"latest_close": 100.0, "metrics": {"Q-GEN-VAR95": {"value": 1.8}}},
            )
        )
        db.add(
            RiskCard(
                card_id="C-IMMATURE",
                run_id="R2",
                symbol="FRESHSTK",
                asset_class="STOCK",
                horizon_tag="ALLOCATION",
                as_of_date=date(2026, 11, 30),
                ai_rating="LOW_GREEN",
                status="ARCHIVED",
                human_decision="APPROVE",
                card_payload={"latest_close": 72.0, "metrics": {"Q-GEN-VAR95": {"value": 1.8}}},
            )
        )
        db.commit()

        provider = UserFeedDataProvider(feeds_dir)
        bt = run_weekly_backtest(db, provider, as_of_date=date(2026, 12, 2))
        assert bt.matured_count == 1
        assert bt.pending_count == 1
        assert bt.ai_green_miss_rate == pytest.approx(1.0)
        assert bt.human_override_win_rate == pytest.approx(1.0)
        assert len(bt.calibration_suggestions) >= 1

        immature = db.query(RiskCard).filter_by(card_id="C-IMMATURE").first()
        assert immature.maturity_status == "PENDING_MATURITY"


def test_sqlite_online_backup_retains_max_copies(tmp_path):
    db_path, SessionLocal = _make_session_factory(tmp_path)
    with SessionLocal() as db:
        db.add(WorkflowRun(run_id="R-BK", symbol="GLD", asset_class="PM_ETF", horizon_tag="ALLOCATION", mode="RADAR", status="RADAR_DONE"))
        db.commit()

    backups_dir = tmp_path / "backups"
    for idx in range(5):
        p = backup_sqlite_db(db_path, backups_dir, keep=3, tag=f"t{idx}")
        assert p.exists()
        time.sleep(0.01)

    kept = sorted(backups_dir.glob("risk_desk_*.db"))
    assert len(kept) == 3


def test_preliminary_allocation_card_excluded_from_calibration_and_low_green_approve_miss_triggers_tighten(tmp_path):
    feeds_dir = tmp_path / "feeds"
    (feeds_dir / "bars").mkdir(parents=True, exist_ok=True)
    _, SessionLocal = _make_session_factory(tmp_path)

    cal = get_xnys_calendar()
    sessions = [s.date() for s in cal.sessions_in_range(pd.Timestamp("2026-08-01"), pd.Timestamp("2026-12-02"))]
    old_date = date(2026, 8, 20)     # >= 60 sessions -> MATURED
    prelim_date = date(2026, 10, 20)  # ~30 sessions -> PRELIMINARY (must NOT pollute calibration!)

    rows_crash = [{"date": d.isoformat(), "open": 100.0 if d <= old_date else 65.0, "high": 100.0, "low": 65.0, "close": 100.0 if d <= old_date else 65.0, "adj_close": 100.0 if d <= old_date else 65.0, "volume": 1_000_000} for d in sessions]
    rows_prelim = [{"date": d.isoformat(), "open": 100.0 if d <= prelim_date else 60.0, "high": 100.0, "low": 60.0, "close": 100.0 if d <= prelim_date else 60.0, "adj_close": 100.0 if d <= prelim_date else 60.0, "volume": 1_000_000} for d in sessions]
    pd.DataFrame(rows_crash).to_csv(feeds_dir / "bars" / "MATSTK.csv", index=False)
    pd.DataFrame(rows_prelim).to_csv(feeds_dir / "bars" / "PREETF.csv", index=False)

    with SessionLocal() as db:
        db.add(WorkflowRun(run_id="RM", symbol="MATSTK", asset_class="STOCK", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        db.add(WorkflowRun(run_id="RP", symbol="PREETF", asset_class="ETF", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        # AI said LOW_GREEN and founder ALSO approved -> crash realized -> must STILL trigger tighten suggestion for STOCK!
        db.add(RiskCard(card_id="C-MAT", run_id="RM", symbol="MATSTK", asset_class="STOCK", horizon_tag="ALLOCATION", as_of_date=old_date, ai_rating="LOW_GREEN", status="ARCHIVED", human_decision="APPROVE", card_payload={"latest_close": 100.0, "metrics": {"Q-GEN-VAR95": {"value": 1.5}}}))
        # Preliminary ETF (<60 sessions) -> must NOT enter matured_count or emit ETF calibration suggestion!
        db.add(RiskCard(card_id="C-PRE", run_id="RP", symbol="PREETF", asset_class="ETF", horizon_tag="ALLOCATION", as_of_date=prelim_date, ai_rating="LOW_GREEN", status="ARCHIVED", human_decision="REJECT", card_payload={"latest_close": 100.0, "metrics": {"Q-GEN-VAR95": {"value": 1.5}}}))
        db.commit()

        bt = run_weekly_backtest(db, UserFeedDataProvider(feeds_dir), as_of_date=date(2026, 12, 2))
        assert bt.matured_count == 1
        assert bt.ai_green_miss_rate == pytest.approx(1.0)
        params = [s["param"] for s in bt.calibration_suggestions]
        assert "stock_debt_to_assets_max" in params
        assert "etf_max_cr10_pct" not in params


def test_postmortem_lessons_yellow_rate_override_stats_and_symmetric_relaxation(tmp_path):
    feeds_dir = tmp_path / "feeds"
    (feeds_dir / "bars").mkdir(parents=True, exist_ok=True)
    _, SessionLocal = _make_session_factory(tmp_path)

    cal = get_xnys_calendar()
    sessions = [s.date() for s in cal.sessions_in_range(pd.Timestamp("2026-08-01"), pd.Timestamp("2026-12-02"))]
    entry_date = date(2026, 8, 20)

    # CRASH_Y: MEDIUM_YELLOW realizes big drawdown; CALM_STK: HIGH_RED overridden APPROVE holds steady
    rows_crash = [{"date": d.isoformat(), "open": 100.0 if d <= entry_date else 70.0, "high": 100.0, "low": 70.0, "close": 100.0 if d <= entry_date else 70.0, "adj_close": 100.0 if d <= entry_date else 70.0, "volume": 1_000_000} for d in sessions]
    rows_calm = [{"date": d.isoformat(), "open": 100.0, "high": 101.0, "low": 99.0, "close": 102.0 if d > entry_date else 100.0, "adj_close": 102.0 if d > entry_date else 100.0, "volume": 1_000_000} for d in sessions]
    pd.DataFrame(rows_crash).to_csv(feeds_dir / "bars" / "YELCRASH.csv", index=False)
    pd.DataFrame(rows_calm).to_csv(feeds_dir / "bars" / "CALMSTK.csv", index=False)

    with SessionLocal() as db:
        db.add(WorkflowRun(run_id="RY", symbol="YELCRASH", asset_class="STOCK", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        db.add(WorkflowRun(run_id="RC", symbol="CALMSTK", asset_class="STOCK", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        db.add(
            RiskCard(
                card_id="C-YEL",
                run_id="RY",
                symbol="YELCRASH",
                asset_class="STOCK",
                horizon_tag="ALLOCATION",
                as_of_date=entry_date,
                ai_rating="MEDIUM_YELLOW",
                status="ARCHIVED",
                human_decision="WATCH",
                card_payload={"latest_close": 100.0, "metrics": {"Q-GEN-VAR95": {"value": 1.5}}},
            )
        )
        db.add(
            RiskCard(
                card_id="C-RED-OK",
                run_id="RC",
                symbol="CALMSTK",
                asset_class="STOCK",
                horizon_tag="ALLOCATION",
                as_of_date=entry_date,
                ai_rating="HIGH_RED",
                forced_high_red=False,
                status="ARCHIVED",
                human_decision="APPROVE",
                card_payload={"latest_close": 100.0, "metrics": {"Q-GEN-VAR95": {"value": 1.5}}},
            )
        )
        db.add(
            ReviewAudit(
                card_id="C-RED-OK",
                run_id="RC",
                symbol="CALMSTK",
                ai_rating="HIGH_RED",
                human_decision="APPROVE",
                override_reason_code="EVENT_PRICED_IN",
                invalidation_plan="Stop if close < 92",
                position_size_pct=5.0,
                sha256_hash="h" * 64,
                sealed_payload={},
            )
        )
        db.commit()

        provider = UserFeedDataProvider(feeds_dir)
        bt = run_weekly_backtest(db, provider, as_of_date=date(2026, 12, 2))
        assert bt.yellow_realized_rate == pytest.approx(1.0)
        assert bt.override_stats_by_reason["EVENT_PRICED_IN"]["total"] == 1
        assert bt.override_stats_by_reason["EVENT_PRICED_IN"]["wins"] == 1
        assert bt.override_stats_by_reason["EVENT_PRICED_IN"]["win_rate"] == pytest.approx(1.0)
        # Symmetric STOCK relaxation proposed (<=10% step)
        stock_relax = [s for s in bt.calibration_suggestions if s["param"] == "stock_debt_to_assets_max" and s["proposed"] > s["current"]]
        assert len(stock_relax) == 1
        assert stock_relax[0]["proposed"] <= round(stock_relax[0]["current"] * 1.10 + 1e-6, 4)

        lessons = db.query(PostMortemLesson).order_by(PostMortemLesson.card_id.asc()).all()
        types = {l.card_id: l.lesson_type for l in lessons}
        assert types["C-YEL"] == "YELLOW_REALIZED"
        assert types["C-RED-OK"] == "FALSE_RED_OVERRIDE"

        # Running backtest again must not duplicate lessons for the same card_id
        run_weekly_backtest(db, provider, as_of_date=date(2026, 12, 2))
        assert db.query(PostMortemLesson).count() == len(lessons)


def test_relaxation_safety_cap_blocks_third_relaxation_in_30_days(tmp_path):
    feeds_dir = tmp_path / "feeds"
    (feeds_dir / "bars").mkdir(parents=True, exist_ok=True)
    _, SessionLocal = _make_session_factory(tmp_path)

    cal = get_xnys_calendar()
    sessions = [s.date() for s in cal.sessions_in_range(pd.Timestamp("2026-08-01"), pd.Timestamp("2026-12-02"))]
    entry_date = date(2026, 8, 20)
    rows_calm = [{"date": d.isoformat(), "open": 100.0, "high": 101.0, "low": 99.0, "close": 101.0, "adj_close": 101.0, "volume": 1_000_000} for d in sessions]
    pd.DataFrame(rows_calm).to_csv(feeds_dir / "bars" / "SAFEETF.csv", index=False)

    with SessionLocal() as db:
        # Simulate 2 already-applied relaxation runs in the past 30 days
        for days_ago in (18, 7):
            db.add(
                WeeklyBacktest(
                    run_date=date(2026, 12, 2) - timedelta(days=days_ago),
                    matured_count=1,
                    pending_count=0,
                    calibration_suggestions=[{"param": "etf_max_cr10_pct", "current": 60.0, "proposed": 65.0, "action": "RELAX"}],
                    applied=True,
                )
            )
        db.add(WorkflowRun(run_id="RS", symbol="SAFEETF", asset_class="ETF", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        db.add(
            RiskCard(
                card_id="C-RELAX-CAP",
                run_id="RS",
                symbol="SAFEETF",
                asset_class="ETF",
                horizon_tag="ALLOCATION",
                as_of_date=entry_date,
                ai_rating="HIGH_RED",
                forced_high_red=False,
                status="ARCHIVED",
                human_decision="APPROVE",
                card_payload={"latest_close": 100.0, "metrics": {"Q-GEN-VAR95": {"value": 1.5}}},
            )
        )
        db.commit()

        bt = run_weekly_backtest(db, UserFeedDataProvider(feeds_dir), as_of_date=date(2026, 12, 2))
        relax_props = [s for s in (bt.calibration_suggestions or []) if s.get("proposed", 0) > s.get("current", 0)]
        assert relax_props == []
