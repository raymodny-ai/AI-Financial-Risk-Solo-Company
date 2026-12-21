"""Tests for LLM smart specialist dispatch, custom ad-hoc specialists, macro-pollution fix, and context compaction."""
from datetime import date
import json

import pytest

from app.risk_company.agents.risk_compliance import verify_provenance
from app.risk_company.agents.schemas import (
    ClaimRef,
    CustomSpecialistSpec,
    DispatchPlan,
    SpecialistReport,
)
from app.risk_company.agents.specialists import (
    _cross_asset_flags,
    run_specialist_briefs_with_context,
)
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, FeedEvent, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules


def _build_stock_context(tmp_path):
    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 2, 20))
    # Inject a global macro event mentioning gold/silver/ETF to ensure it does NOT pollute stock cross-asset flags
    bundle.macro_events = [
        FeedEvent(
            doc_id="MACRO-GOLD-TEST",
            date=date(2026, 2, 19),
            title="黄金与白银避险情绪升温，标普ETF资金波动",
            summary="市场关注黄金 GLD、白银 SLV 与 ETF 折溢价。",
            source="macro",
            event_type="MACRO",
        )
    ]
    bundle.events = []
    snapshot = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))
    rules = evaluate_rules(snapshot, bundle, HorizonTag.ALLOCATION)
    return bundle, snapshot, rules


def test_cross_asset_flags_ignore_global_macro_events(tmp_path):
    bundle, snapshot, _ = _build_stock_context(tmp_path)
    # Force low correlations so only keyword logic is tested
    if "Q-GEN-SPY-CORR60" in snapshot.metrics:
        snapshot.metrics["Q-GEN-SPY-CORR60"].value = 0.25
    if "Q-PORT-MAX-CORR" in snapshot.metrics:
        snapshot.metrics["Q-PORT-MAX-CORR"].value = 0.20
    if "Q-PM-TIPS-CORR60" in snapshot.metrics:
        snapshot.metrics["Q-PM-TIPS-CORR60"].value = 0.10

    state = {
        "symbol": "AAPL",
        "asset_class": "STOCK",
        "focus_note": "",
        "_snapshot": snapshot,
        "_bundle": bundle,
    }
    flags = _cross_asset_flags(state)
    assert flags["pm_light"] is False
    assert flags["etf_light"] is False


@pytest.mark.asyncio
async def test_llm_dispatch_selects_seats_and_runs_custom_specialist_with_provenance(tmp_path):
    bundle, snapshot, rules = _build_stock_context(tmp_path)

    class _MockDispatchRouter(LLMRouter):
        def __init__(self):
            super().__init__(provider="openai", openai_api_key="test-key", openai_base_url="http://127.0.0.1:9999/v1")

        def is_live_configured(self) -> bool:
            return True

        async def generate_structured(self, tier, system_prompt, user_prompt, schema_cls, fallback_fn, **kwargs):
            if schema_cls is DispatchPlan:
                return (
                    DispatchPlan(
                        selected_seats=["stock_specialist"],
                        custom_specialists=[
                            CustomSpecialistSpec(
                                role_name="半导体晶圆代工与资本开支周期专家",
                                focus_area="核查高资本开支周期下的现金流与波动率放大风险",
                                rationale="系统内置工位缺少针对半导体资本开支周期的专项视角",
                            )
                        ],
                        rationale="纯科技个股，无需贵金属与ETF专家，仅派个股专职+临时半导体周期专家。",
                    ),
                    "LIVE",
                )
            if schema_cls is SpecialistReport:
                is_custom = "半导体晶圆代工" in system_prompt
                return (
                    SpecialistReport(
                        department_role="半导体晶圆代工与资本开支周期专家" if is_custom else "美股个股专职Agent",
                        focus_mode="CUSTOM" if is_custom else "FULL",
                        is_custom=is_custom,
                        summary="基于量化波动率与回撤指标完成专项排雷。",
                        key_risks=["关注高波动期回撤扩大"],
                        buffers=["具备充足日均成交额"],
                        key_assumptions=["假设无突发财报指引下修"],
                        evidence_refs=["Q-GEN-VOL20", "Q-GEN-MDD"],
                    ),
                    "LIVE",
                )
            return fallback_fn(), "RULE_BASED_FALLBACK"

        async def generate_with_tools(self, tier, system_prompt, user_prompt, schema_cls, tools, tool_context, fallback_fn, **kwargs):
            rep, mode = await self.generate_structured(tier, system_prompt, user_prompt, schema_cls, fallback_fn)
            return rep, mode, []

    router = _MockDispatchRouter()
    reports, mode, evidences, skills, dispatch_plan = await run_specialist_briefs_with_context(
        snapshot=snapshot,
        bundle=bundle,
        horizon=HorizonTag.ALLOCATION,
        router=router,
        rules=rules,
        max_custom_specialists=1,
        return_dispatch=True,
    )

    assert mode == "LIVE"
    assert dispatch_plan["selected_seats"] == ["stock_fundamentals_specialist"]
    assert len(dispatch_plan["custom_specialists"]) == 1
    assert len(reports) == 2
    roles = [r.department_role for r in reports]
    assert "美股基本面与财报排雷官" in roles
    assert "半导体晶圆代工与资本开支周期专家" in roles
    assert any(r.is_custom for r in reports)
    assert not any("贵金属" in r for r in roles)

    # Provenance verifier must accept the custom specialist report seamlessly
    issues = verify_provenance(
        claims=[ClaimRef(text="波动率受控", evidence_refs=["Q-GEN-VOL20"], cited_values={"Q-GEN-VOL20": snapshot.get_value("Q-GEN-VOL20")})],
        snapshot=snapshot,
        bundle=bundle,
        briefs=reports,
        tool_evidence=evidences,
    )
    assert issues == []


@pytest.mark.asyncio
async def test_dispatch_respects_max_custom_zero_and_offline_fallback(tmp_path):
    bundle, snapshot, rules = _build_stock_context(tmp_path)
    router = LLMRouter(provider="none")
    reports, mode, _, _, dispatch_plan = await run_specialist_briefs_with_context(
        snapshot=snapshot,
        bundle=bundle,
        horizon=HorizonTag.ALLOCATION,
        router=router,
        rules=rules,
        max_custom_specialists=0,
        return_dispatch=True,
    )
    assert mode == "RULE_BASED_FALLBACK"
    assert dispatch_plan["source"] == "deterministic_fallback"
    assert dispatch_plan["custom_specialists"] == []
    assert any("stock" in s for s in dispatch_plan["selected_seats"])


def test_compact_context_shrinks_debate_and_compliance_payloads(tmp_path):
    from app.risk_company.agents.context_compact import compact_briefs_for_llm, compact_metrics_for_llm

    bundle, snapshot, _ = _build_stock_context(tmp_path)
    full_metrics = json.dumps({k: v.model_dump() for k, v in snapshot.metrics.items()}, ensure_ascii=False)
    compact_metrics = json.dumps(compact_metrics_for_llm(snapshot), ensure_ascii=False)
    assert len(compact_metrics) < len(full_metrics) * 0.65
    # Every non-null metric ID is preserved with exact numeric value
    parsed_compact = json.loads(compact_metrics)
    for k, m in snapshot.metrics.items():
        if m.value is not None:
            assert k in parsed_compact
            assert parsed_compact[k]["v"] == m.value

    long_brief = SpecialistReport(
        department_role="美股个股专职Agent",
        focus_mode="FULL",
        summary="很长的摘要" * 120,
        key_risks=[f"风险{i}" for i in range(10)],
        buffers=[f"缓冲{i}" for i in range(8)],
        key_assumptions=[f"假设{i}" for i in range(8)],
        evidence_refs=["Q-GEN-VOL20", "Q-GEN-MDD"],
    )
    full_brief = json.dumps([long_brief.model_dump()], ensure_ascii=False)
    compact_brief = json.dumps(compact_briefs_for_llm([long_brief]), ensure_ascii=False)
    assert len(compact_brief) < len(full_brief) * 0.55
