"""Tests for StateGraph orchestrator, SQLite checkpoint recovery, concurrency cap, and HITL audit."""
from datetime import date
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.models.database import Base
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.models import (
    ReviewAudit,
    RiskCard,
    WatchlistItem,
    WorkflowCheckpoint,
    WorkflowRun,
)
from app.risk_company.orchestrator.runner import RiskWorkflowRunner, submit_human_decision


def _make_session_factory(tmp_path):
    db_path = tmp_path / "orch_test.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    return sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.mark.asyncio
async def test_radar_mode_skips_llm_and_deep_dive_hits_hitl_and_audits(tmp_path):
    feeds_dir = tmp_path / "feeds"
    ensure_seed_samples(feeds_dir)
    SessionLocal = _make_session_factory(tmp_path)

    with SessionLocal() as db:
        db.add(WatchlistItem(symbol="GLD", asset_class="PM_ETF", horizon_tag="ALLOCATION", display_name="SPDR Gold"))
        db.add(WatchlistItem(symbol="UGL", asset_class="PM_ETF", horizon_tag="ALLOCATION", display_name="2x Gold"))
        db.commit()

    router = LLMRouter(provider="none")
    runner = RiskWorkflowRunner(SessionLocal, feeds_dir, router, max_concurrent_deep_dives=2)

    radar_results = await runner.run_radar(as_of_date=date(2026, 12, 2))
    assert len(radar_results) == 2
    with SessionLocal() as db:
        ugl = db.query(WatchlistItem).filter_by(symbol="UGL").first()
        assert ugl.last_radar_status == "HIGH_RED"
        radar_runs = db.query(WorkflowRun).filter_by(mode="RADAR").all()
        assert len(radar_runs) == 2
        assert all(r.status == "RADAR_DONE" for r in radar_runs)
        # Radar only creates 1 checkpoint (quant_node) and never runs specialist/debate nodes
        for r in radar_runs:
            nodes = [cp.node_name for cp in db.query(WorkflowCheckpoint).filter_by(run_id=r.run_id).all()]
            assert nodes == ["quant_node"]

    # Deep dive on AAPL stops at PENDING_REVIEW
    run_id = await runner.run_deep_dive("AAPL", AssetClass.STOCK, HorizonTag.ALLOCATION, focus_note="检查现金流", as_of_date=date(2026, 12, 2))
    with SessionLocal() as db:
        run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
        assert run_row.status == "PENDING_REVIEW"
        card = db.query(RiskCard).filter_by(run_id=run_id).first()
        assert card is not None
        assert card.status == "PENDING_REVIEW"

        # Submit founder sign-off
        archived = submit_human_decision(db, card.card_id, decision="APPROVE", notes="基本面稳健，允许纳入候补")
        assert archived.status == "ARCHIVED"
        assert archived.human_decision == "APPROVE"
        audit = db.query(ReviewAudit).filter_by(card_id=card.card_id).first()
        assert audit is not None and len(audit.sha256_hash) == 64

        with pytest.raises(ValueError):
            submit_human_decision(db, card.card_id, decision="REJECT", notes="duplicate")


@pytest.mark.asyncio
async def test_crash_recovery_resumes_from_checkpoint_without_recomputing_completed_nodes(tmp_path, monkeypatch):
    feeds_dir = tmp_path / "feeds"
    ensure_seed_samples(feeds_dir)
    SessionLocal = _make_session_factory(tmp_path)
    router = LLMRouter(provider="none")
    runner = RiskWorkflowRunner(SessionLocal, feeds_dir, router, max_concurrent_deep_dives=2)

    # Force a simulated crash inside debate_node on first run
    import app.risk_company.orchestrator.runner as runner_mod
    original_debate = runner_mod.run_bull_bear_debate
    quant_calls = 0
    orig_quant = runner_mod.compute_quant_snapshot

    def counted_quant(*args, **kwargs):
        nonlocal quant_calls
        quant_calls += 1
        return orig_quant(*args, **kwargs)

    async def crash_once(*args, **kwargs):
        raise RuntimeError("simulated NAS power loss")

    monkeypatch.setattr(runner_mod, "compute_quant_snapshot", counted_quant)
    monkeypatch.setattr(runner_mod, "run_bull_bear_debate", crash_once)

    with pytest.raises(RuntimeError):
        await runner.run_deep_dive("GLD", AssetClass.PM_ETF, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    assert quant_calls == 1

    # Restore debate and mark run back to RUNNING as on NAS restart, then resume
    monkeypatch.setattr(runner_mod, "run_bull_bear_debate", original_debate)
    with SessionLocal() as db:
        r = db.query(WorkflowRun).filter_by(symbol="GLD", mode="DEEP_DIVE").first()
        assert r is not None
        r.status = "RUNNING"
        db.commit()

    resumed_ids = await runner.resume_interrupted_runs()
    assert len(resumed_ids) == 1
    assert quant_calls == 1  # quant_node was NOT re-executed!

    with SessionLocal() as db:
        r = db.query(WorkflowRun).filter_by(run_id=resumed_ids[0]).first()
        assert r.status == "PENDING_REVIEW"
        card = db.query(RiskCard).filter_by(run_id=r.run_id).first()
        assert card is not None


@pytest.mark.asyncio
async def test_concurrency_cap_of_two_and_partial_llm_fallback_status(tmp_path, monkeypatch):
    import asyncio
    feeds_dir = tmp_path / "feeds"
    ensure_seed_samples(feeds_dir)
    SessionLocal = _make_session_factory(tmp_path)
    router = LLMRouter(provider="none")
    runner = RiskWorkflowRunner(SessionLocal, feeds_dir, router, max_concurrent_deep_dives=2)

    active = 0
    max_active = 0
    import app.risk_company.orchestrator.runner as runner_mod
    orig_briefs = runner_mod.run_specialist_briefs

    async def slow_briefs(*args, **kwargs):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        try:
            rep, _ = await orig_briefs(*args, **kwargs)
            return rep, "LIVE"  # simulate dept 2 LIVE while dept 3/4 fall back
        finally:
            active -= 1

    monkeypatch.setattr(runner_mod, "run_specialist_briefs", slow_briefs)
    run_ids = await asyncio.gather(
        runner.run_deep_dive("AAPL", AssetClass.STOCK, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2)),
        runner.run_deep_dive("GLD", AssetClass.PM_ETF, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2)),
        runner.run_deep_dive("SPY", AssetClass.ETF, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2)),
        runner.run_deep_dive("SLV", AssetClass.PM_ETF, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2)),
    )
    assert max_active == 2

    with SessionLocal() as db:
        card = db.query(RiskCard).filter_by(run_id=run_ids[0]).first()
        assert card.llm_mode == "PARTIAL_FALLBACK"
