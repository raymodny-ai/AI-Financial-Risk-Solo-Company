"""TDD tests for Phase A: MA20/60/200 metrics, 3 new playbooks, Dept 3/4 prompt upgrades, and Dept 1->2 dispatch gate."""
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.agents.debate import run_bull_bear_debate
from app.risk_company.agents.risk_compliance import run_risk_and_provenance
from app.risk_company.agents.schemas import SideArgument
from app.risk_company.agents.specialists import run_specialist_briefs
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.skills.loader import SkillLoader


def test_quant_snapshot_computes_ma20_ma60_ma200_deviation_metrics(tmp_path):
    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 2, 20))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))

    assert "Q-TECH-MA20-DEV" in snap.metrics
    assert "Q-TECH-MA60-DEV" in snap.metrics
    assert "Q-TECH-MA200-DEV" in snap.metrics
    assert snap.metrics["Q-TECH-MA20-DEV"].value is not None
    assert snap.metrics["Q-TECH-MA60-DEV"].value is not None
    assert snap.metrics["Q-TECH-MA20-DEV"].unit == "%"


def test_new_playbooks_loaded_for_stock_etf_and_macro():
    loader = SkillLoader()
    ids = {p.skill_id for p in loader.list_playbooks()}
    assert "stock_fundamentals_capex" in ids
    assert "etf_style_crowding" in ids
    assert "macro_liquidity_cycle" in ids

    stk_matched = {p.skill_id for p in loader.match_playbooks("specialists", "STOCK", [], max_count=5)}
    assert "stock_fundamentals_capex" in stk_matched
    etf_matched = {p.skill_id for p in loader.match_playbooks("specialists", "ETF", [], max_count=5)}
    assert "etf_style_crowding" in etf_matched
    assert "macro_liquidity_cycle" in etf_matched


@pytest.mark.asyncio
async def test_dept3_asymmetry_and_dept4_portfolio_hedging_prompts(tmp_path, monkeypatch):
    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 2, 20))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))
    # Force high portfolio correlation to trigger Dept 4 portfolio-level hedging instruction
    snap.metrics["Q-PORT-MAX-CORR"].value = 0.82
    snap.metrics["Q-PORT-SAME-CLASS-CNT"].value = 2
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)

    seen_debate_prompts = []
    seen_risk_prompts = []
    router = LLMRouter(provider="openai", openai_api_key="dummy")

    async def capture_gen(tier, system_prompt, user_prompt, schema_cls, fallback_fn, **kwargs):
        if schema_cls is SideArgument or "辩论主持" in system_prompt:
            seen_debate_prompts.append(system_prompt)
        elif "第 4 部门" in system_prompt:
            seen_risk_prompts.append(system_prompt)
        return fallback_fn(), "RULE_BASED_FALLBACK"

    monkeypatch.setattr(router, "generate_structured", capture_gen)
    briefs, _ = await run_specialist_briefs(snap, bundle, HorizonTag.ALLOCATION, LLMRouter(provider="none"))
    debate, _ = await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, router, rounds=2)
    await run_risk_and_provenance(snap, bundle, briefs, debate, rules, HorizonTag.ALLOCATION, router)

    assert seen_debate_prompts
    assert any("小仓试探" in p and "重仓配置" in p for p in seen_debate_prompts)
    assert seen_risk_prompts
    assert any("减仓对冲" in p or "替代" in p for p in seen_risk_prompts)


def test_dispatch_confirm_gate_pauses_and_resumes_via_api(tmp_path, monkeypatch):
    from main import app as fastapi_app

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    db_path = tmp_path / "dispatch_gate.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "desk_password", "dpass")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))

    try:
        client = TestClient(fastapi_app)
        login = client.post("/api/v1/risk/auth/login", json={"password": "dpass"})
        csrf = login.json()["csrf_token"]

        # Start manual deep-dive with dispatch confirmation gate enabled
        resp = client.post(
            "/api/v1/risk/deep-dive/run",
            headers={"X-CSRF-Token": csrf},
            json={
                "symbol": "AAPL",
                "asset_class": "STOCK",
                "horizon_tag": "ALLOCATION",
                "as_of_date": "2026-02-20",
                "wait": True,
                "require_dispatch_confirm": True,
            },
        )
        assert resp.status_code == 200
        run_id = resp.json()["run_id"]

        run_detail = client.get(f"/api/v1/risk/runs/{run_id}").json()
        assert run_detail["status"] == "AWAITING_DISPATCH"
        assert "dispatch_plan" in run_detail
        assert isinstance(run_detail["dispatch_plan"].get("selected_seats"), list)
        assert run_detail["card_id"] is None

        # Founder tweaks dispatch plan and confirms to resume Dept 2->5
        confirm = client.post(
            f"/api/v1/risk/runs/{run_id}/confirm-dispatch",
            headers={"X-CSRF-Token": csrf},
            json={
                "selected_seats": ["stock_specialist"],
                "custom_specialists": [
                    {
                        "role_name": "供应链地缘风险专家",
                        "focus_area": "核查供应链集中度与关税冲击",
                        "rationale": "创始人手动指定加派",
                    }
                ],
                "wait": True,
            },
        )
        assert confirm.status_code == 200
        resumed_detail = client.get(f"/api/v1/risk/runs/{run_id}").json()
        assert resumed_detail["status"] == "PENDING_REVIEW"
        assert resumed_detail["card_id"] is not None

        card = client.get(f"/api/v1/risk/cards/{resumed_detail['card_id']}").json()
        roles = [b["department_role"] for b in card["card_payload"]["specialist_briefs"]]
        assert "供应链地缘风险专家" in roles
    finally:
        fastapi_app.dependency_overrides.clear()
