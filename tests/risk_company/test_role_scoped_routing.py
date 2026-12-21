"""TDD tests for role-scoped 8524 data routing, anomaly-driven seat dispatch, and GEX/VIX playbook."""
from datetime import date
import json

import httpx
import pytest
import respx

from app.core.config import settings
from app.risk_company.data_providers.adapters.multi_resonance import clear_resonance_cache
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.skills.loader import SkillLoader


def _sample_scores(gex_cal=-1.5e9, vix_state="BACKWARDATION", total_score=3.5):
    return {
        "timestamp": "2026-12-16T22:30:00",
        "resonance": {
            "total_score": total_score,
            "max_score": 5.0,
            "alert_level": "HIGH_WARNING" if total_score >= 3.0 else "NO_SIGNAL",
            "resonance_pct": round(total_score / 5.0 * 100.0, 1),
        },
        "dimensions": {
            "gex": {
                "score": 1.0 if gex_cal < 0 else 0.0,
                "state": "NEGATIVE_GAMMA" if gex_cal < 0 else "POSITIVE_GAMMA",
                "details": "spot 6893 击穿 put_wall 7000" if gex_cal < 0 else "正Gamma稳定",
                "gex_calibrated": gex_cal,
                "put_wall_level": 7000.0,
                "call_wall_level": 7250.0,
                "flip_zone_lower": 7230.5,
            },
            "vix": {
                "score": 1.0 if vix_state == "BACKWARDATION" else 0.0,
                "state": vix_state,
                "details": "近月升水倒挂" if vix_state == "BACKWARDATION" else "期限结构正常",
                "vix_spot": 28.4 if vix_state == "BACKWARDATION" else 15.2,
            },
            "crypto": {"score": 0.5, "state": "LEVERAGE_CLEANUP", "details": "BTC OI 闪崩"},
            "darkpool": {"score": 0.5, "state": "ELEVATED", "details": "暗盘买盘抬升", "dix_value": 48.2},
            "cross_asset": {"score": 0.5, "state": "RISK_OFF", "details": "跨资产避险升温"},
        },
    }


def test_role_scoped_metrics_slicing_isolates_noise_per_specialist(tmp_path, monkeypatch):
    from app.risk_company.agents.context_compact import filter_metrics_for_seat

    clear_resonance_cache()
    monkeypatch.setattr(settings, "enable_multi_resonance_adapter", True)
    monkeypatch.setattr(settings, "multi_resonance_base_url", "http://192.168.1.190:8524")

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 2, 20))

    with respx.mock:
        respx.get("http://192.168.1.190:8524/api/dashboard/scores").mock(
            return_value=httpx.Response(200, json=_sample_scores())
        )
        respx.get("http://192.168.1.190:8524/api/gex/GLD/latest").mock(
            return_value=httpx.Response(404, json={"detail": "not found"})
        )
        snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))

    # 1. microstructure_timing_specialist (and legacy alias options_tail_specialist) owns ALL 8524 microstructure: GEX + VIX + Darkpool DIX
    opt_m = filter_metrics_for_seat(snap, "microstructure_timing_specialist")
    assert "Q-GEX-CAL" in opt_m
    assert "Q-GEX-PUT-WALL" in opt_m
    assert "Q-VIX-SPOT" in opt_m
    assert "Q-DARKPOOL-DIX" in opt_m
    assert filter_metrics_for_seat(snap, "options_tail_specialist") == opt_m

    # 2. stock_fundamentals_specialist (and legacy alias stock_specialist) stays 100% free of 8524 microstructure noise
    stk_m = filter_metrics_for_seat(snap, "stock_fundamentals_specialist")
    assert "Q-DARKPOOL-DIX" not in stk_m
    assert "Q-GEX-PUT-WALL" not in stk_m
    assert "Q-VIX-BACKWARDATION" not in stk_m
    assert filter_metrics_for_seat(snap, "stock_specialist") == stk_m

    # 3. pm_regime_specialist gets Q-RES-SCORE (cross-asset haven verify), NOT darkpool DIX or SPX GEX walls
    pm_m = filter_metrics_for_seat(snap, "pm_regime_specialist")
    assert "Q-RES-SCORE" in pm_m
    assert "Q-DARKPOOL-DIX" not in pm_m
    assert "Q-GEX-PUT-WALL" not in pm_m

    # 4. macro_geopolitics_specialist gets resonance score + VIX, NOT SPX put wall level or darkpool DIX
    mac_m = filter_metrics_for_seat(snap, "macro_geopolitics_specialist")
    assert "Q-RES-SCORE" in mac_m
    assert "Q-VIX-SPOT" in mac_m
    assert "Q-DARKPOOL-DIX" not in mac_m


@pytest.mark.asyncio
async def test_dispatcher_auto_awakens_options_tail_on_gex_vix_anomaly(tmp_path, monkeypatch):
    from app.risk_company.agents.registry import SEAT_REGISTRY
    from app.risk_company.agents.specialists import run_dispatch_triage

    clear_resonance_cache()
    monkeypatch.setattr(settings, "enable_multi_resonance_adapter", True)
    monkeypatch.setattr(settings, "multi_resonance_base_url", "http://192.168.1.190:8524")

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 2, 20))

    with respx.mock:
        respx.get("http://192.168.1.190:8524/api/dashboard/scores").mock(
            return_value=httpx.Response(200, json=_sample_scores(gex_cal=-1.8e9, vix_state="BACKWARDATION", total_score=3.5))
        )
        respx.get("http://192.168.1.190:8524/api/gex/AAPL/latest").mock(
            return_value=httpx.Response(404, json={"detail": "not found"})
        )
        snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))
        rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)

    run_state = {
        "symbol": "AAPL",
        "asset_class": "STOCK",
        "horizon_tag": "ALLOCATION",
        "focus_note": "",
        "_snapshot": snap,
        "_bundle": bundle,
    }
    # Even when options_tail_specialist is default-disabled (enabled_seats=None),
    # GEX negative gamma + VIX backwardation anomaly wakes it up deterministically!
    seats, _, plan = await run_dispatch_triage(
        snapshot=snap,
        bundle=bundle,
        rules=rules,
        run_state=run_state,
        router=LLMRouter(provider="none"),
        reg=SEAT_REGISTRY,
        enabled_seats=None,
        max_custom_specialists=0,
    )
    seat_ids = [s.seat_id for s in seats]
    assert "microstructure_timing_specialist" in seat_ids
    assert "microstructure_timing_specialist" in plan["selected_seats"]


def test_gex_vix_microstructure_playbook_loaded_and_matched():
    loader = SkillLoader()
    ids = {p.skill_id for p in loader.list_playbooks()}
    assert "gex_vix_microstructure" in ids
    matched = {
        p.skill_id
        for p in loader.match_playbooks("specialists", "STOCK", ["R-GEX-NEG-WALL", "R-VIX-BACKWARDATION"], max_count=5)
    }
    assert "gex_vix_microstructure" in matched
