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
    PostMortemLesson,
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


@pytest.mark.asyncio
async def test_async_checkpointer_and_thread_offloaded_db_writes(tmp_path):
    import asyncio
    from app.risk_company.orchestrator.graph import END, StateGraph

    called = []

    async def async_cp(step, node, state):
        await asyncio.sleep(0.01)
        called.append((step, node, state["v"]))

    g = StateGraph()
    g.add_node("n1", lambda st: {"v": st["v"] + 1})
    g.set_entry_point("n1")
    g.add_edge("n1", END)
    compiled = g.compile()

    out = await compiled.run({"v": 10}, checkpointer=async_cp)
    assert out["v"] == 11
    assert called == [(1, "n1", 11)]


@pytest.mark.asyncio
async def test_hard_veto_fast_reject_bypass_and_override_attribution(tmp_path, monkeypatch):
    feeds_dir = tmp_path / "feeds"
    ensure_seed_samples(feeds_dir)
    SessionLocal = _make_session_factory(tmp_path)
    router = LLMRouter(provider="none")
    runner = RiskWorkflowRunner(SessionLocal, feeds_dir, router, max_concurrent_deep_dives=2)

    import app.risk_company.orchestrator.runner as runner_mod
    dept2_calls = 0
    orig_briefs = runner_mod.run_specialist_briefs

    async def count_briefs(*args, **kwargs):
        nonlocal dept2_calls
        dept2_calls += 1
        return await orig_briefs(*args, **kwargs)

    monkeypatch.setattr(runner_mod, "run_specialist_briefs", count_briefs)

    # UGL triggers forced_high_red -> FAST_VETO skips departments 2-4
    fast_run_id = await runner.run_deep_dive("UGL", AssetClass.PM_ETF, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    assert dept2_calls == 0

    with SessionLocal() as db:
        fast_run = db.query(WorkflowRun).filter_by(run_id=fast_run_id).first()
        assert fast_run.status == "PENDING_REVIEW"
        assert fast_run.llm_mode == "ZERO_LLM_VETO"
        fast_card = db.query(RiskCard).filter_by(run_id=fast_run_id).first()
        assert fast_card.ai_rating == "HIGH_RED"
        assert fast_card.card_payload.get("card_mode") == "FAST_VETO"

        # HIGH_RED + APPROVE requires override_reason_code and invalidation_plan
        with pytest.raises(ValueError):
            submit_human_decision(db, fast_card.card_id, decision="APPROVE", notes="try bypass")

        archived = submit_human_decision(
            db,
            fast_card.card_id,
            decision="APPROVE",
            notes="对冲组合系统风险",
            override_reason_code="MACRO_HEDGE",
            invalidation_plan="若真实利率突破2.5%立即清仓",
            position_size_pct=5.0,
        )
        assert archived.status == "ARCHIVED"
        audit = db.query(ReviewAudit).filter_by(card_id=fast_card.card_id).first()
        assert audit.override_reason_code == "MACRO_HEDGE"
        assert audit.invalidation_plan == "若真实利率突破2.5%立即清仓"
        assert audit.position_size_pct == 5.0
        assert audit.sealed_payload["override_reason_code"] == "MACRO_HEDGE"

    # Appeal / bypass_hard_veto=True executes full 5 departments
    appeal_run_id = await runner.run_deep_dive(
        "UGL",
        AssetClass.PM_ETF,
        HorizonTag.ALLOCATION,
        as_of_date=date(2026, 12, 2),
        bypass_hard_veto=True,
    )
    assert dept2_calls == 1
    with SessionLocal() as db:
        appeal_card = db.query(RiskCard).filter_by(run_id=appeal_run_id).first()
        assert appeal_card.card_payload.get("card_mode") == "FULL_PIPELINE"


@pytest.mark.asyncio
async def test_postmortem_lessons_injected_into_new_deep_dive_run(tmp_path, monkeypatch):
    feeds_dir = tmp_path / "feeds"
    ensure_seed_samples(feeds_dir)
    SessionLocal = _make_session_factory(tmp_path)

    with SessionLocal() as db:
        db.add(WorkflowRun(run_id="R-HIST", symbol="GLD", asset_class="PM_ETF", horizon_tag="ALLOCATION", mode="DEEP_DIVE", status="COMPLETED"))
        db.add(
            RiskCard(
                card_id="C-HIST-1",
                run_id="R-HIST",
                symbol="GLD",
                asset_class="PM_ETF",
                horizon_tag="ALLOCATION",
                as_of_date=date(2026, 8, 1),
                ai_rating="LOW_GREEN",
                status="ARCHIVED",
                human_decision="APPROVE",
                card_payload={},
            )
        )
        db.add(
            PostMortemLesson(
                card_id="C-HIST-1",
                symbol="GLD",
                asset_class="PM_ETF",
                horizon_tag="ALLOCATION",
                lesson_type="FALSE_GREEN_MISS",
                regime_summary="回撤 15% / 阈 12%",
                lesson_text="黄金在高实际利率斜率下出现回撤，须严格核查 DFII10",
                weight=1.5,
            )
        )
        db.commit()

    captured_prompts = []
    router = LLMRouter(provider="openai", openai_api_key="dummy")

    async def capture_gen(self, tier, system_prompt, user_prompt, schema_cls, fallback_fn):
        captured_prompts.append(system_prompt)
        return fallback_fn(), "RULE_BASED_FALLBACK"

    monkeypatch.setattr(LLMRouter, "generate_structured", capture_gen)
    runner = RiskWorkflowRunner(SessionLocal, feeds_dir, router=router)
    run_id = await runner.run_deep_dive("GLD", AssetClass.PM_ETF, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))

    with SessionLocal() as db:
        run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
        assert len(run_row.state_json.get("historical_lessons", [])) == 1
    assert len(captured_prompts) >= 5
    assert all("【历史误判警示】" in p for p in captured_prompts)
