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
    assert len(briefs) == 4
    full_roles = [b.department_role for b in briefs if b.focus_mode == "FULL"]
    assert set(full_roles) == {"股票专职Agent", "宏观联动Agent"}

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
    assert calls == 2  # initial attempt + 1 regeneration retry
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
