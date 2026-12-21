"""Tests for AI AgentSeat extensibility, Playbook loader, ReadOnlyTool calling, and provenance closing."""
from datetime import date
import json

import pytest

from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules


@pytest.mark.asyncio
async def test_seat_registry_registers_core_and_disabled_options_seat(tmp_path):
    from app.risk_company.agents.registry import SEAT_REGISTRY
    from app.risk_company.agents.specialists import run_specialist_briefs

    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.SWING, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.SWING)

    seats = {s.seat_id: s for s in SEAT_REGISTRY.list_seats()}
    for core_id in (
        "pm_regime_specialist",
        "stock_fundamentals_specialist",
        "etf_structure_specialist",
        "microstructure_timing_specialist",
        "macro_geopolitics_specialist",
        "sentiment_catalyst_specialist",
    ):
        assert core_id in seats
        assert seats[core_id].default_enabled is True

    # Default run on SWING activates vertical + microstructure + macro + conditional sentiment seat
    briefs_default, _ = await run_specialist_briefs(
        snap, bundle, HorizonTag.SWING, LLMRouter(provider="none"), rules=rules
    )
    assert any(b.department_role == "市场微结构与择时执行官" for b in briefs_default)

    # Legacy alias enabled_seats=["stock_specialist"] cleanly resolves to stock_fundamentals_specialist
    briefs_only_stock, _ = await run_specialist_briefs(
        snap,
        bundle,
        HorizonTag.SWING,
        LLMRouter(provider="none"),
        rules=rules,
        enabled_seats=["stock_specialist"],
    )
    assert [b.department_role for b in briefs_only_stock] == ["美股基本面与财报排雷官"]

    # Legacy alias enabled_seats=["stock_specialist", "options_tail_specialist"] resolves seamlessly
    briefs_with_opt, _ = await run_specialist_briefs(
        snap,
        bundle,
        HorizonTag.SWING,
        LLMRouter(provider="none"),
        rules=rules,
        enabled_seats=["stock_specialist", "options_tail_specialist"],
    )
    assert [b.department_role for b in briefs_with_opt] == ["美股基本面与财报排雷官", "市场微结构与择时执行官"]


def test_playbook_loader_matches_department_asset_alerts_and_respects_limits():
    from app.risk_company.skills.loader import SKILL_LOADER

    all_pbs = SKILL_LOADER.list_playbooks()
    ids = {p.skill_id for p in all_pbs}
    assert {"gold_premium_arbitrage", "earnings_risk_checklist", "concentration_hedge"}.issubset(ids)

    pm_hits = SKILL_LOADER.match_playbooks(
        department="specialists",
        asset_class="PM_ETF",
        active_rule_ids=["R-PM-PREM"],
        max_count=2,
    )
    assert len(pm_hits) >= 1
    assert pm_hits[0].skill_id == "gold_premium_arbitrage"
    assert all(p.skill_id != "earnings_risk_checklist" for p in pm_hits)
    for p in pm_hits:
        assert len(p.body) <= p.max_chars + 32

    stk_hits = SKILL_LOADER.match_playbooks(
        department="debate",
        asset_class="STOCK",
        active_rule_ids=["R-STK-SWING-EARN"],
        max_count=1,
    )
    assert [p.skill_id for p in stk_hits] == ["earnings_risk_checklist"]


@pytest.mark.asyncio
async def test_playbook_snippets_injected_into_specialist_and_debate_prompts(tmp_path, monkeypatch):
    from app.risk_company.agents.debate import run_bull_bear_debate
    from app.risk_company.agents.schemas import SideArgument
    from app.risk_company.agents.specialists import run_specialist_briefs_with_context
    from app.risk_company.quant.schemas import RuleTrigger

    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    rules.yellow_alerts.append(
        RuleTrigger(rule_id="R-PM-PREM", severity="YELLOW_ALERT", message="溢价警戒", evidence_refs=["Q-PM-PREM"])
    )

    seen_spec_sys = []
    seen_deb_sys = []
    router = LLMRouter(provider="openai", openai_api_key="dummy")

    async def cap_gen(tier, system_prompt, user_prompt, schema_cls, fallback_fn):
        if schema_cls is SideArgument or "辩论主持" in system_prompt:
            seen_deb_sys.append(system_prompt)
            if schema_cls is SideArgument:
                side = "BULL" if "做多研究员" in system_prompt else "BEAR"
                return SideArgument(side=side, thesis="ok", key_evidence_refs=["Q-GEN-VOL20"], invalidation_triggers=["t"], confidence=0.6), "LIVE"
            return fallback_fn(), "LIVE"
        seen_spec_sys.append(system_prompt)
        return fallback_fn(), "LIVE"

    monkeypatch.setattr(router, "generate_structured", cap_gen)
    briefs, _, _, matched_skills = await run_specialist_briefs_with_context(
        snap,
        bundle,
        HorizonTag.ALLOCATION,
        router,
        rules=rules,
        enabled_seats=["pm_etf_specialist"],
        max_playbooks=2,
    )
    assert "gold_premium_arbitrage" in matched_skills
    assert any("贵金属 ETF 溢价" in s for s in seen_spec_sys)

    await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, router, rounds=1, max_playbooks=2)
    assert any("贵金属 ETF 溢价" in s for s in seen_deb_sys)


@pytest.mark.asyncio
async def test_tool_registry_enforces_readonly_timeout_and_cache():
    import asyncio
    from pydantic import BaseModel
    from app.risk_company.agents.schemas import ToolEvidence
    from app.risk_company.skills.tools.base import ReadOnlyTool
    from app.risk_company.skills.tools.registry import TOOL_REGISTRY, ToolRegistry

    class _Args(BaseModel):
        q: str = "x"

    class _UnsafeWriteTool(ReadOnlyTool):
        name = "unsafe_order"
        description = "writes"
        args_schema = _Args
        read_only = False

        async def run(self, args, state):
            return ToolEvidence(doc_id="tool:unsafe", tool_name=self.name, summary="no")

    reg = ToolRegistry()
    with pytest.raises(ValueError, match="read_only"):
        reg.register(_UnsafeWriteTool())

    calls = 0

    class _SlowCacheTool(ReadOnlyTool):
        name = "slow_cache"
        description = "slow"
        args_schema = _Args
        timeout_sec = 0.05
        cache_ttl_sec = 60

        async def run(self, args, state):
            nonlocal calls
            calls += 1
            if args.q == "sleep":
                await asyncio.sleep(0.25)
            return ToolEvidence(doc_id=f"tool:slow:{args.q}", tool_name=self.name, summary="ok", metrics={"cnt": float(calls)})

    t = _SlowCacheTool()
    reg.register(t)
    with pytest.raises(TimeoutError):
        await t.execute_with_cache({"q": "sleep"}, {"symbol": "GLD"})
    calls_after_timeout = calls

    ev1 = await t.execute_with_cache({"q": "fast"}, {"symbol": "GLD"})
    ev2 = await t.execute_with_cache({"q": "fast"}, {"symbol": "GLD"})
    assert ev1.doc_id == ev2.doc_id
    assert calls == calls_after_timeout + 1  # second call served from TTL cache

    builtin_names = {tool.name for tool in TOOL_REGISTRY.list_tools()}
    assert {"macro_calendar_lookup", "portfolio_corr_check"}.issubset(builtin_names)


@pytest.mark.asyncio
async def test_router_generate_with_tools_native_openai_sse_and_provenance(tmp_path):
    import httpx
    import respx
    from app.risk_company.agents.risk_compliance import verify_provenance
    from app.risk_company.agents.schemas import ClaimRef, SpecialistReport, ToolEvidence
    from app.risk_company.llm.router import ModelTier
    from app.risk_company.skills.tools.registry import TOOL_REGISTRY

    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))

    macro_tool = TOOL_REGISTRY.get("macro_calendar_lookup")
    assert macro_tool is not None

    router = LLMRouter(
        provider="openai",
        openai_base_url="http://mock-qwen:8095/v1",
        openai_api_key="",
        fast_model="qwen3.8-flash-next-custom-iq4xs",
        max_calls_per_run=6,
        use_stream=True,
    )

    sse_turn_1 = (
        'data: {"choices":[{"index":0,"delta":{"role":"assistant","tool_calls":[{"index":0,"id":"call_macro_1","type":"function","function":{"name":"macro_calendar_lookup","arguments":"{\\"days_"}}]}}]}\n\n'
        'data: {"choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"ahead\\": 30}"}}]},"finish_reason":"tool_calls"}]}\n\n'
        "data: [DONE]\n\n"
    )
    final_json = json.dumps(
        {
            "department_role": "宏观联动Agent",
            "focus_mode": "FULL",
            "summary": "已通过工具查询未来30天宏观窗口。",
            "key_risks": ["存在一级宏观事件窗口"],
            "buffers": ["量化阈值有效"],
            "key_assumptions": ["数据按时投喂"],
            "evidence_refs": ["tool:macro_calendar:GLD", "Q-GEN-VOL20"],
        },
        ensure_ascii=False,
    )
    sse_turn_2 = (
        f'data: {{"choices":[{{"index":0,"delta":{{"content":{json.dumps(final_json)}}},"finish_reason":"stop"}}],"usage":{{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150}}}}\n\n'
        "data: [DONE]\n\n"
    )

    captured_requests = []
    with respx.mock:
        route = respx.post("http://mock-qwen:8095/v1/chat/completions")

        def _handler(request):
            body = json.loads(request.content.decode("utf-8"))
            captured_requests.append(body)
            if len(captured_requests) == 1:
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_turn_1.encode("utf-8"))
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse_turn_2.encode("utf-8"))

        route.mock(side_effect=_handler)
        report, mode, evidences = await router.generate_with_tools(
            tier=ModelTier.FAST,
            system_prompt="你是宏观分析员",
            user_prompt="请评估 GLD",
            schema_cls=SpecialistReport,
            tools=[macro_tool],
            fallback_fn=lambda: SpecialistReport(department_role="宏观联动Agent", summary="fb"),
            max_tool_rounds=1,
            state={"symbol": "GLD", "as_of_date": "2026-12-02", "_bundle": bundle},
        )

    assert mode == "LIVE"
    assert len(captured_requests) == 2
    assert "tools" in captured_requests[0] and captured_requests[0]["tool_choice"] == "auto"
    assert "tools" not in captured_requests[1]
    assert captured_requests[1]["messages"][-1]["role"] == "tool"
    assert captured_requests[1]["messages"][-1]["tool_call_id"] == "call_macro_1"
    assert len(evidences) == 1
    ev_obj = ToolEvidence(**evidences[0])
    assert ev_obj.doc_id == "tool:macro_calendar:GLD"
    assert router.calls_used == 2

    # Provenance verification must accept valid tool evidence & catch tampered metric values
    valid_issues = verify_provenance(
        claims=[
            ClaimRef(
                text="工具核实宏观事件计数",
                evidence_refs=[ev_obj.doc_id],
                cited_values={f"{ev_obj.doc_id}.high_impact_count": ev_obj.metrics["high_impact_count"]},
            )
        ],
        snapshot=snap,
        bundle=bundle,
        tool_evidence=evidences,
    )
    assert valid_issues == []

    bad_issues = verify_provenance(
        claims=[
            ClaimRef(
                text="篡改工具返回数量",
                evidence_refs=[ev_obj.doc_id],
                cited_values={f"{ev_obj.doc_id}.high_impact_count": 999.0},
            )
        ],
        snapshot=snap,
        bundle=bundle,
        tool_evidence=evidences,
    )
    assert len(bad_issues) == 1


def test_extensions_registry_and_config_api_roundtrip(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.core.config import settings
    from app.models.database import Base, get_db
    from app.risk_company.orchestrator.runner import RiskWorkflowRunner
    from main import app as fastapi_app

    db_path = tmp_path / "ext_api.db"
    feeds_dir = tmp_path / "feeds"
    ensure_seed_samples(feeds_dir)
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

    monkeypatch.setattr(settings, "desk_password", "extpass")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds_dir, LLMRouter(provider="none"))

    try:
        client = TestClient(fastapi_app)
        assert client.get("/api/v1/risk/registry").status_code == 401
        login = client.post("/api/v1/risk/auth/login", json={"password": "extpass"})
        csrf = login.json()["csrf_token"]

        reg = client.get("/api/v1/risk/registry")
        assert reg.status_code == 200
        body = reg.json()
        seat_map = {s["seat_id"]: s for s in body["seats"]}
        assert seat_map["microstructure_timing_specialist"]["default_enabled"] is True
        assert "microstructure_timing_specialist" in body["config"]["enabled_seats"]
        assert "sentiment_catalyst_specialist" in seat_map
        assert len(body["playbooks"]) >= 3
        assert len(body["tools"]) >= 2

        upd = client.put(
            "/api/v1/risk/config/extensions",
            headers={"X-CSRF-Token": csrf},
            json={
                "enabled_seats": ["stock_specialist", "macro_specialist", "options_tail_specialist"],
                "enabled_tools": ["macro_calendar_lookup", "portfolio_corr_check"],
                "max_tool_rounds_per_seat": 1,
                "max_playbooks_per_seat": 3,
            },
        )
        assert upd.status_code == 200
        assert "microstructure_timing_specialist" in upd.json()["config"]["enabled_seats"]
        assert upd.json()["config"]["max_tool_rounds_per_seat"] == 1

        rel = client.post("/api/v1/risk/skills/reload", headers={"X-CSRF-Token": csrf})
        assert rel.status_code == 200
        assert rel.json()["reloaded"] >= 3
    finally:
        fastapi_app.dependency_overrides.clear()



