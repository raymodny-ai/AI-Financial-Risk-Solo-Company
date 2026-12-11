"""Tests for Phase D: Precious Metals ETF specialist overhaul (GSR, Vol Spike, new rules, pm_regime_diagnostics tool, playbook)."""
from datetime import date

import pytest

from app.risk_company.agents.registry import DEFAULT_ENABLED_TOOLS, SEAT_REGISTRY
from app.risk_company.agents.risk_compliance import verify_provenance
from app.risk_company.agents.schemas import ClaimRef
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.skills.loader import SkillLoader
from app.risk_company.skills.tools.registry import TOOL_REGISTRY


def test_pm_quant_computes_gsr_and_vol_spike_and_triggers_phase_d_rules(tmp_path):
    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 2, 20))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))

    assert "Q-PM-GSR" in snap.metrics
    assert "Q-PM-GSR-Z60" in snap.metrics
    assert "Q-PM-VOL-SPIKE" in snap.metrics
    assert snap.metrics["Q-PM-GSR"].value is not None
    assert snap.metrics["Q-PM-GSR-Z60"].value is not None
    assert snap.metrics["Q-PM-VOL-SPIKE"].value is not None

    # Force extreme GSR Z-Score and pulse overheat to verify both new yellow rules trigger
    snap.metrics["Q-PM-GSR-Z60"].value = 2.45
    snap.metrics["Q-TECH-MA20-DEV"].value = 9.5
    snap.metrics["Q-PM-VOL-SPIKE"].value = 2.1
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    alert_ids = {a.rule_id for a in rules.yellow_alerts}
    assert "R-PM-GSR-EXTREME" in alert_ids
    assert "R-PM-PULSE-OVERHEAT" in alert_ids


@pytest.mark.asyncio
async def test_pm_regime_diagnostics_tool_and_provenance_integration(tmp_path):
    import app.risk_company.agents.specialists  # noqa: F401
    import app.risk_company.skills.tools.builtins  # noqa: F401

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("SLV", AssetClass.PM_ETF, as_of_date=date(2026, 2, 20))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))
    snap.metrics["Q-PM-VOL-SPIKE"].value = 2.05

    assert "pm_regime_diagnostics" in DEFAULT_ENABLED_TOOLS
    pm_seat = SEAT_REGISTRY.get("pm_etf_specialist")
    assert pm_seat is not None
    assert "pm_regime_diagnostics" in pm_seat.allowed_tools

    tool = TOOL_REGISTRY.get("pm_regime_diagnostics")
    assert tool is not None
    state = {
        "symbol": "SLV",
        "quant_snapshot": snap.model_dump(mode="json"),
        "_bundle": bundle,
    }
    ev = await tool.run(tool.args_schema(include_structure_check=True), state)
    assert ev.doc_id == "tool:pm_regime_diagnostics:SLV"
    assert "PULSE_OVERHEAT_REVERSION" in ev.summary
    assert ev.metrics["vol_spike"] == pytest.approx(2.05)

    # Verify tool evidence passes Department 4 provenance verifier cleanly
    issues = verify_provenance(
        claims=[
            ClaimRef(
                text="白银处于脉冲过热区间",
                evidence_refs=[ev.doc_id],
                cited_values={f"{ev.doc_id}.vol_spike": 2.05},
            )
        ],
        snapshot=snap,
        bundle=bundle,
        tool_evidence=[ev.model_dump()],
    )
    assert issues == []


def test_pm_macro_gsr_regime_playbook_loaded_and_matched():
    loader = SkillLoader()
    ids = {p.skill_id for p in loader.list_playbooks()}
    assert "pm_macro_gsr_regime" in ids
    matched = {p.skill_id for p in loader.match_playbooks("specialists", "PM_ETF", ["R-PM-GSR-EXTREME"], max_count=5)}
    assert "pm_macro_gsr_regime" in matched
