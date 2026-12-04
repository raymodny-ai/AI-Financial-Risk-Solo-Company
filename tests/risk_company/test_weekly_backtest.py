"""Tests for Department 5 weekly cohort maturity backtest, calibration, and SQLite backup."""
from datetime import date, timedelta
import time
import pandas as pd
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.database import Base
from app.risk_company.data_providers.provider import UserFeedDataProvider, get_xnys_calendar
from app.risk_company.models import RiskCard, WorkflowRun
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
