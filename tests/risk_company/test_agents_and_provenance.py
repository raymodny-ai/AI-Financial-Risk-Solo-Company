"""Tests for Departments 2-4: parallel specialists, bull/bear debate, 3-perspective risk & provenance."""
from datetime import date
import pytest

from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.llm.router import LLMRouter
from app.risk_company.agents.schemas import (
    ClaimRef,
    PerspectiveAssessment,
    RiskAssessmentDraft,
    RiskRating,
)
from app.risk_company.agents.specialists import run_specialist_briefs
from app.risk_company.agents.debate import run_bull_bear_debate
from app.risk_company.agents.risk_compliance import (
    run_risk_and_provenance,
    verify_provenance,
)


@pytest.mark.asyncio
async def test_parallel_specialists_debate_and_clean_provenance_offline(tmp_path):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    router = LLMRouter(provider="none")

    briefs, mode_s = await run_specialist_briefs(snap, bundle, HorizonTag.ALLOCATION, router)
    assert mode_s == "RULE_BASED_FALLBACK"
    assert 2 <= len(briefs) <= 4
    full_roles = [b.department_role for b in briefs if b.focus_mode == "FULL"]
    assert set(full_roles) == {"美股基本面与财报排雷官", "市场微结构与择时执行官", "宏观流动性与全球地缘官"}

    debate, _ = await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, router, rounds=2)
    assert len(debate.rounds) == 2
    assert len(debate.core_divergences) >= 1
    assert len(debate.downside_liquidity_triggers) >= 1

    risk_res, _ = await run_risk_and_provenance(snap, bundle, briefs, debate, rules, HorizonTag.ALLOCATION, router)
    assert len(risk_res.perspectives) == 3
    assert risk_res.provenance_passed is True
    assert risk_res.final_rating in (RiskRating.LOW_GREEN, RiskRating.MEDIUM_YELLOW)


@pytest.mark.asyncio
async def test_provenance_catches_fake_ref_mismatch_and_hard_veto_overrides_ai(tmp_path, monkeypatch):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("UGL", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    router = LLMRouter(provider="none")

    briefs, _ = await run_specialist_briefs(snap, bundle, HorizonTag.ALLOCATION, router)
    debate, _ = await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, router, rounds=1)

    issues = verify_provenance(
        [
            ClaimRef(text="Fake ref", evidence_refs=["Q-FAKE-999"]),
            ClaimRef(text="Tampered vol", evidence_refs=["Q-GEN-VOL20"], cited_values={"Q-GEN-VOL20": 999.9}),
        ],
        snap,
        bundle,
    )
    assert len(issues) == 2

    # Simulate an LLM draft trying to return LOW_GREEN despite forced_high_red=True and keeping a fake ref
    calls = 0

    async def fake_generate(*args, **kwargs):
        nonlocal calls
        calls += 1
        draft = RiskAssessmentDraft(
            perspectives=[
                PerspectiveAssessment(perspective="conservative", rating=RiskRating.LOW_GREEN, rationale="Looks fine", evidence_refs=["Q-FAKE-999"]),
                PerspectiveAssessment(perspective="neutral", rating=RiskRating.LOW_GREEN, rationale="Looks fine", evidence_refs=["Q-GEN-VOL20"]),
                PerspectiveAssessment(perspective="aggressive", rating=RiskRating.LOW_GREEN, rationale="Looks fine", evidence_refs=["Q-GEN-VOL20"]),
            ],
            executive_summary="Safe to buy",
            claims=[ClaimRef(text="All safe", evidence_refs=["Q-FAKE-999"])],
        )
        return draft, "LIVE"

    monkeypatch.setattr(router, "generate_structured", fake_generate)

    final_risk, _ = await run_risk_and_provenance(snap, bundle, briefs, debate, rules, HorizonTag.ALLOCATION, router)
    assert calls == 4  # initial split (2 calls) + 1 regeneration retry (2 calls)
    assert final_risk.regenerated is True
    assert final_risk.final_rating == RiskRating.HIGH_RED  # hard veto overrides AI
    assert final_risk.provenance_passed is False
    assert "[⚠️ 溯源未通过]" in final_risk.executive_summary


@pytest.mark.asyncio
async def test_empty_claims_and_bad_perspective_ref_cannot_bypass_provenance(tmp_path, monkeypatch):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    router = LLMRouter(provider="none")

    briefs, _ = await run_specialist_briefs(snap, bundle, HorizonTag.ALLOCATION, router)
    debate, _ = await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, router, rounds=1)

    # Empty claims must fail provenance!
    empty_issues = verify_provenance([], snap, bundle)
    assert len(empty_issues) == 1

    # Bad perspective ref must fail provenance in run_risk_and_provenance
    async def draft_with_empty_claims(*args, **kwargs):
        return (
            RiskAssessmentDraft(
                perspectives=[
                    PerspectiveAssessment(perspective="conservative", rating=RiskRating.LOW_GREEN, rationale="ok", evidence_refs=["Q-NO-SUCH-ID"]),
                    PerspectiveAssessment(perspective="neutral", rating=RiskRating.LOW_GREEN, rationale="ok", evidence_refs=["Q-GEN-VOL20"]),
                    PerspectiveAssessment(perspective="aggressive", rating=RiskRating.LOW_GREEN, rationale="ok", evidence_refs=["Q-GEN-VOL20"]),
                ],
                executive_summary="Looks fine",
                claims=[],
            ),
            "LIVE",
        )

    monkeypatch.setattr(router, "generate_structured", draft_with_empty_claims)
    final_risk, _ = await run_risk_and_provenance(snap, bundle, briefs, debate, rules, HorizonTag.ALLOCATION, router)
    assert final_risk.provenance_passed is False
    assert "[⚠️ 溯源未通过]" in final_risk.executive_summary


@pytest.mark.asyncio
async def test_missing_data_ticker_never_formats_literal_none_percentage(tmp_path):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    # INTC has no bar CSV -> sample_days == 0 and all numeric metrics are None
    bundle = provider.load_bundle("INTC", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    router = LLMRouter(provider="none")

    briefs, _ = await run_specialist_briefs(snap, bundle, HorizonTag.ALLOCATION, router)
    debate, _ = await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, router, rounds=2)
    risk_res, _ = await run_risk_and_provenance(snap, bundle, briefs, debate, rules, HorizonTag.ALLOCATION, router)

    serialized = (
        " ".join(b.summary + " " + " ".join(b.key_risks) for b in briefs)
        + " "
        + " ".join(r.bull_argument + " " + r.bear_argument for r in debate.rounds)
        + " "
        + " ".join(debate.downside_liquidity_triggers)
        + " "
        + risk_res.executive_summary
    )
    assert "None%" not in serialized
    assert risk_res.final_rating == RiskRating.HIGH_RED


@pytest.mark.asyncio
async def test_double_provenance_failure_degrades_to_quant_only_and_quarantines_ai_text(tmp_path, monkeypatch):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    router = LLMRouter(provider="openai", openai_api_key="dummy")

    briefs, _ = await run_specialist_briefs(snap, bundle, HorizonTag.ALLOCATION, LLMRouter(provider="none"))
    debate, _ = await run_bull_bear_debate(snap, briefs, rules, HorizonTag.ALLOCATION, LLMRouter(provider="none"), rounds=1)

    async def always_hallucinate(*args, **kwargs):
        return (
            RiskAssessmentDraft(
                perspectives=[
                    PerspectiveAssessment(perspective="conservative", rating=RiskRating.LOW_GREEN, rationale="ok", evidence_refs=["Q-FAKE-1"]),
                    PerspectiveAssessment(perspective="neutral", rating=RiskRating.LOW_GREEN, rationale="ok", evidence_refs=["Q-GEN-VOL20"]),
                    PerspectiveAssessment(perspective="aggressive", rating=RiskRating.LOW_GREEN, rationale="ok", evidence_refs=["Q-GEN-VOL20"]),
                ],
                executive_summary="Hallucinated buy buy buy 999%",
                claims=[ClaimRef(text="Fake number", evidence_refs=["Q-FAKE-1"])],
            ),
            "LIVE",
        )

    monkeypatch.setattr(router, "generate_structured", always_hallucinate)
    res, mode = await run_risk_and_provenance(snap, bundle, briefs, debate, rules, HorizonTag.ALLOCATION, router)

    assert res.regenerated is True
    assert res.provenance_passed is False
    assert mode == "PROVENANCE_DEGRADED"
    assert "Hallucinated buy buy buy" not in res.executive_summary
    assert res.quarantined_raw_output is not None
    assert "Hallucinated buy buy buy" in res.quarantined_raw_output
    assert all(ref in snap.metrics for c in res.claims for ref in c.evidence_refs)


@pytest.mark.asyncio
async def test_phase2_dynamic_specialists_two_stage_debate_and_split_compliance(tmp_path, monkeypatch):
    from app.risk_company.agents.schemas import SideArgument
    from app.risk_company.data_providers.schemas import AssetMetadata, FeedEvent, MarketDataBundle

    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    base_bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    # Build isolated STOCK bundle with NO cross-asset keywords and low SPY correlation
    isolated_bundle = MarketDataBundle(
        symbol="ACME",
        asset_class=AssetClass.STOCK,
        bars=base_bundle.bars.copy(),
        metadata=AssetMetadata(symbol="ACME", asset_class=AssetClass.STOCK, name="ACME Bio"),
        events=[FeedEvent(doc_id="DOC-ACME-1", date=date(2026, 12, 1), title="临床进度更新", summary="常规研发推进", event_type="COMPANY")],
        macro_events=[],
        reference_series={},
        is_stale=False,
    )
    snap_low = compute_quant_snapshot(isolated_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    snap_low.metrics["Q-GEN-SPY-CORR60"].value = 0.12
    rules_low = evaluate_rules(snap_low, isolated_bundle, HorizonTag.ALLOCATION)

    briefs_dyn, _ = await run_specialist_briefs(snap_low, isolated_bundle, HorizonTag.ALLOCATION, LLMRouter(provider="none"))
    assert [b.department_role for b in briefs_dyn] == [
        "美股基本面与财报排雷官",
        "市场微结构与择时执行官",
        "宏观流动性与全球地缘官",
    ]

    # High SPY corr wakes LIGHT_CROSS ETF specialist
    snap_low.metrics["Q-GEN-SPY-CORR60"].value = 0.72
    briefs_high, _ = await run_specialist_briefs(snap_low, isolated_bundle, HorizonTag.ALLOCATION, LLMRouter(provider="none"))
    assert len(briefs_high) >= 4
    assert any(b.department_role == "ETF结构与组合重叠官" and b.focus_mode == "LIGHT_CROSS" for b in briefs_high)

    # Verify Debate runs Stage 1 (2 SideArgument calls: BULL & BEAR isolated) + Stage 2 (DebateTranscript)
    debate_router = LLMRouter(provider="openai", openai_api_key="k")
    seen_calls = []

    async def fake_debate_gen(tier, system_prompt, user_prompt, schema_cls, fallback_fn):
        seen_calls.append((tier.value, schema_cls.__name__, system_prompt, user_prompt))
        if schema_cls is SideArgument:
            side = "BULL" if "做多研究员" in system_prompt else "BEAR"
            return SideArgument(side=side, thesis=f"{side} thesis", key_evidence_refs=["Q-GEN-VOL20"], invalidation_triggers=["trigger"], confidence=0.7), "LIVE"
        return fallback_fn(), "LIVE"

    monkeypatch.setattr(debate_router, "generate_structured", fake_debate_gen)
    transcript, d_mode = await run_bull_bear_debate(snap_low, briefs_dyn, rules_low, HorizonTag.ALLOCATION, debate_router, rounds=2)
    assert d_mode == "LIVE"
    assert len(seen_calls) == 3
    assert seen_calls[0][1] == "SideArgument" and seen_calls[1][1] == "SideArgument"
    assert seen_calls[2][1] == "DebateTranscript" and seen_calls[2][0] == "REASONING"
    # Stage 1 prompts must not contain the opposite side's thesis
    assert "BEAR thesis" not in seen_calls[0][3]
    assert "BULL thesis" not in seen_calls[1][3]

    # Verify Dept 4 runs TWO independent calls (Conservative red-team vs Neutral+Aggressive)
    comp_router = LLMRouter(provider="openai", openai_api_key="k")
    comp_calls = []

    async def fake_comp_gen(tier, system_prompt, user_prompt, schema_cls, fallback_fn):
        comp_calls.append((schema_cls.__name__, system_prompt))
        if "红队" in system_prompt or "Conservative" in system_prompt:
            return RiskAssessmentDraft(
                perspectives=[PerspectiveAssessment(perspective="conservative", rating=RiskRating.MEDIUM_YELLOW, rationale="tail risk", evidence_refs=["Q-GEN-VOL20"])],
                executive_summary="Conservative summary",
                claims=[ClaimRef(text="Vol observed", evidence_refs=["Q-GEN-VOL20"])],
            ), "LIVE"
        return RiskAssessmentDraft(
            perspectives=[
                PerspectiveAssessment(perspective="neutral", rating=RiskRating.LOW_GREEN, rationale="balanced", evidence_refs=["Q-GEN-VOL20"]),
                PerspectiveAssessment(perspective="aggressive", rating=RiskRating.LOW_GREEN, rationale="upside", evidence_refs=["Q-GEN-VOL20"]),
            ],
            executive_summary="Neutral/Aggressive summary",
            claims=[ClaimRef(text="Neutral view", evidence_refs=["Q-GEN-VOL20"])],
        ), "LIVE"

    monkeypatch.setattr(comp_router, "generate_structured", fake_comp_gen)
    risk_res, r_mode = await run_risk_and_provenance(snap_low, isolated_bundle, briefs_dyn, transcript, rules_low, HorizonTag.ALLOCATION, comp_router)
    assert r_mode == "LIVE"
    assert len(comp_calls) == 2
    assert len(risk_res.perspectives) == 3
    assert risk_res.final_rating == RiskRating.MEDIUM_YELLOW  # Conservative YELLOW aggregated cleanly
