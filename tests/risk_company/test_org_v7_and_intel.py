"""Comprehensive v7.0 TDD tests: 3+3 org roster, legacy aliases, PM gold-study quant/regime overhaul, WorldMonitor & MiroFish adapters/MCP."""
from datetime import date, timedelta
import json

import httpx
import pandas as pd
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.agents.context_compact import filter_metrics_for_seat
from app.risk_company.agents.registry import (
    LEGACY_SEAT_ALIASES,
    SEAT_REGISTRY,
    load_extensions_config,
    resolve_canonical_seat_id,
)
from app.risk_company.data_providers.adapters.fred_macro import resolve_configured_fred_series
from app.risk_company.data_providers.adapters.mirofish import MIROFISH_ADAPTER
from app.risk_company.data_providers.adapters.multi_resonance import clear_resonance_cache
from app.risk_company.data_providers.adapters.worldmonitor import (
    WORLDMONITOR_ADAPTER,
    clear_worldmonitor_cache,
)
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.models import RuleConfig
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.skills.tools.builtins import PmRegimeArgs, PmRegimeDiagnosticsTool


def _make_ref_csv(path, start: date, n: int, fn):
    rows = []
    cur = start
    i = 0
    while len(rows) < n:
        if cur.weekday() < 5:
            rows.append({"date": cur.isoformat(), "value": round(fn(i), 4)})
            i += 1
        cur += timedelta(days=1)
    pd.DataFrame(rows).to_csv(path, index=False)


def test_v7_roster_six_seats_legacy_aliases_and_db_migration(tmp_path):
    import app.risk_company.agents.specialists  # noqa: F401

    seats = {s.seat_id: s for s in SEAT_REGISTRY.list_seats(department="specialists")}
    expected = {
        "stock_fundamentals_specialist",
        "etf_structure_specialist",
        "pm_regime_specialist",
        "microstructure_timing_specialist",
        "macro_geopolitics_specialist",
        "sentiment_catalyst_specialist",
    }
    assert expected.issubset(set(seats.keys()))
    assert seats["microstructure_timing_specialist"].default_enabled is True
    assert seats["sentiment_catalyst_specialist"].default_enabled is True

    # Legacy alias resolution
    for old_id, new_id in LEGACY_SEAT_ALIASES.items():
        assert resolve_canonical_seat_id(old_id) == new_id
        seat = SEAT_REGISTRY.get(old_id)
        assert seat is not None and seat.seat_id == new_id

    # Legacy DB rule_configs auto-migrates on load
    engine = create_engine(f"sqlite:///{tmp_path / 'mig.db'}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    with SessionLocal() as db:
        db.add(
            RuleConfig(
                config_key="extensions",
                config_value={"enabled_seats": ["stock_specialist", "options_tail_specialist", "pm_etf_specialist"]},
            )
        )
        db.commit()
        ext = load_extensions_config(db)
        assert ext["enabled_seats"] == [
            "stock_fundamentals_specialist",
            "microstructure_timing_specialist",
            "pm_regime_specialist",
        ]


@pytest.mark.asyncio
async def test_pm_gold_study_metrics_true_gsr_rules_and_dual_regime(tmp_path):
    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    ref_dir = feeds / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    start = date(2025, 1, 2)

    # True spot ounce series (~85 GSR), high TIPS >= 2.65%, VIX, Oil, HY OAS, CNY appreciation
    _make_ref_csv(ref_dir / "XAUUSD.csv", start, 280, lambda i: 2600.0 + i * 2.5)
    _make_ref_csv(ref_dir / "XAGUSD.csv", start, 280, lambda i: 30.0 + i * 0.03)
    _make_ref_csv(ref_dir / "DFII10.csv", start, 280, lambda i: 1.9 + i * 0.003)
    _make_ref_csv(ref_dir / "T10YIE.csv", start, 280, lambda i: 2.35 + (i % 5) * 0.01)
    _make_ref_csv(ref_dir / "T10Y2Y.csv", start, 280, lambda i: 0.25 + (i % 4) * 0.01)
    _make_ref_csv(ref_dir / "BAMLH0A0HYM2.csv", start, 280, lambda i: 3.1 + i * 0.004)
    _make_ref_csv(ref_dir / "DCOILWTICO.csv", start, 280, lambda i: 72.0 + (i % 10) * 0.8)
    _make_ref_csv(ref_dir / "DEXCHUS.csv", start, 280, lambda i: 7.25 - i * 0.0018)
    _make_ref_csv(ref_dir / "VIXCLS.csv", start, 280, lambda i: 16.0 + (i % 7) * 0.7)

    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("SLV", AssetClass.PM_ETF, as_of_date=date(2026, 2, 20))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))

    # 1. True ounce GSR (~80-90), NOT ~9 ETF proxy!
    assert snap.metrics["Q-PM-GSR"].value is not None
    assert 60.0 <= snap.metrics["Q-PM-GSR"].value <= 120.0
    assert "XAU/XAG" in snap.metrics["Q-PM-GSR"].label

    # 2. All newly added gold-study metrics present
    for mid in (
        "Q-PM-TIPS-LEVEL",
        "Q-PM-BREAKEVEN-10Y",
        "Q-PM-YIELD-SPREAD",
        "Q-PM-HY-OAS",
        "Q-PM-VIX-CORR60",
        "Q-PM-OIL-CORR60",
        "Q-PM-CNY-DELTA60",
    ):
        assert mid in snap.metrics and snap.metrics[mid].value is not None

    # 3. Trigger both new yellow rules: R-PM-TIPS-HIGH-ZONE & R-PM-HAVEN-VIX-INV
    snap.metrics["Q-PM-TIPS-LEVEL"].value = 2.75
    snap.metrics["Q-PM-VIX-CORR60"].value = -0.32
    snap.metrics["Q-PM-HAVEN-BREAKDOWN"].value = 1.0
    snap.metrics["Q-PM-VOL-RATIO-GLD"].value = 1.95
    snap.metrics["Q-PM-VOL-SPIKE"].value = 2.1
    rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    alert_ids = {a.rule_id for a in rules.yellow_alerts}
    assert "R-PM-TIPS-HIGH-ZONE" in alert_ids
    assert "R-PM-HAVEN-VIX-INV" in alert_ids

    # 4. Dual-dimension Regime: SLV high vol MUST NOT mask macro regime!
    tool = PmRegimeDiagnosticsTool()
    ev = await tool.run(
        PmRegimeArgs(include_structure_check=True),
        {"symbol": "SLV", "quant_snapshot": snap.model_dump(mode="json"), "_bundle": bundle},
    )
    assert "MARGIN_CALL_LIQUIDITY_SQUEEZE" in ev.summary
    assert "SILVER_INDUSTRIAL_HIGH_VOL" in ev.summary
    assert "PULSE_OVERHEAT_REVERSION" in ev.summary
    assert "TIPS=2.75%" in ev.summary


def test_fred_extra_series_extensibility(monkeypatch):
    monkeypatch.setattr(settings, "fred_extra_series", "WALCL, RRPONTSYD , WTREGEN")
    series = resolve_configured_fred_series()
    assert "DFII10" in series
    assert "T10YIE" in series
    assert "DEXCHUS" in series
    assert "BAMLH0A0HYM2" in series
    assert "WALCL" in series and "RRPONTSYD" in series and "WTREGEN" in series


@respx.mock
def test_v7_mcp_roster_microstructure_worldmonitor_and_mirofish(tmp_path, monkeypatch):
    from main import app as fastapi_app

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    db_path = tmp_path / "v7_mcp.db"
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

    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", True)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    monkeypatch.setattr(settings, "enable_multi_resonance_adapter", True)
    monkeypatch.setattr(settings, "multi_resonance_base_url", "http://127.0.0.1:8524")
    monkeypatch.setattr(settings, "enable_worldmonitor_adapter", True)
    monkeypatch.setattr(settings, "worldmonitor_base_url", "http://127.0.0.1:3010")
    monkeypatch.setattr(settings, "worldmonitor_api_key", "wm_test_key")
    monkeypatch.setattr(settings, "enable_mirofish_adapter", True)
    monkeypatch.setattr(settings, "mirofish_base_url", "http://127.0.0.1:5001")
    clear_resonance_cache()
    clear_worldmonitor_cache()

    respx.get("http://127.0.0.1:8524/api/dashboard/scores").mock(
        return_value=httpx.Response(
            200,
            json={
                "timestamp": "2026-12-21T12:00:00Z",
                "resonance": {"total_score": 2.5},
                "dimensions": {
                    "gex": {"gex_calibrated": -1.1e9, "put_wall_level": 590.0},
                    "vix": {"vix_spot": 22.0, "state": "BACKWARDATION"},
                    "darkpool": {"dix_value": 47.3, "state": "ELEVATED"},
                    "crypto": {"score": 0.5},
                    "cross_asset": {"score": 0.5},
                },
            },
        )
    )
    respx.get("http://127.0.0.1:8524/api/gex/SPY/latest").mock(
        return_value=httpx.Response(200, json={"symbol": "SPY", "put_wall_level": 590.0})
    )
    respx.post("http://127.0.0.1:3010/api/mcp").mock(
        return_value=httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": '{"hormuz":"elevated"}'}]}},
        )
    )
    respx.get("http://127.0.0.1:5001/health").mock(
        return_value=httpx.Response(200, json={"service": "MiroFish Backend", "status": "ok"})
    )
    respx.post("http://127.0.0.1:5001/api/graph/ontology/generate").mock(
        return_value=httpx.Response(
            200,
            json={"success": True, "data": {"project_id": "proj_gold01", "ontology": {"analysis_summary": "中东航运冲击本体"}}},
        )
    )
    respx.post("http://127.0.0.1:5001/api/graph/build").mock(
        return_value=httpx.Response(200, json={"success": True, "data": {"task_id": "task_g01"}})
    )
    respx.get("http://127.0.0.1:5001/api/graph/task/task_g01").mock(
        return_value=httpx.Response(200, json={"success": True, "data": {"status": "completed", "graph_id": "graph_01"}})
    )

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))
    client = TestClient(fastapi_app)

    def _call(name, arguments=None):
        r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments or {}}},
        )
        assert r.status_code == 200
        return json.loads(r.json()["result"]["content"][0]["text"])

    try:
        # 1. Roster tool returns all 6 v7 seats
        roster = _call("risk_list_roster")
        assert roster["version"] == "v7.0"
        assert roster["seat_count"] >= 6

        # 2. Microstructure slice bundles gex + vix + darkpool + symbol_gex cleanly
        ms = _call("risk_get_8524_slice", {"scope": "microstructure", "symbol": "SPY"})
        assert set(ms["dimensions"].keys()) == {"gex", "vix", "darkpool"}
        assert ms["symbol_gex"]["put_wall_level"] == 590.0

        # 3. WorldMonitor brief returns live sections and caches subsequent call
        wm1 = _call("risk_get_worldmonitor_brief", {"focus": "commodities"})
        assert wm1["ok"] is True and wm1["cached"] is False
        assert "get_chokepoint_status" in wm1["sections"]
        wm2 = _call("risk_get_worldmonitor_brief", {"focus": "commodities"})
        assert wm2["cached"] is True

        # 4. MiroFish non-blocking submit (Tier 2) + poll
        sub = _call(
            "risk_mirofish_submit_sim",
            {"symbol": "GLD", "event_title": "霍尔木兹海峡封锁推演", "seed_markdown": "核心事实：油价飙升至115美元。"},
        )
        assert sub["ok"] is True
        assert sub["mode"] == "TIER2_SUBMITTED"
        assert sub["project_id"] == "proj_gold01"
        assert sub["task_id"] == "task_g01"
        polled = _call("risk_mirofish_poll_report", {"task_id": "task_g01"})
        assert polled["ok"] is True and polled["data"]["graph_id"] == "graph_01"

        # 5. MiroFish graceful Tier-1 seed fallback when disabled
        monkeypatch.setattr(settings, "enable_mirofish_adapter", False)
        sub_off = _call(
            "risk_mirofish_submit_sim",
            {"symbol": "SLV", "event_title": "白银挤仓测试", "seed_markdown": "种子内容"},
        )
        assert sub_off["ok"] is True and sub_off["mode"] == "TIER1_SEED_ONLY"
    finally:
        clear_resonance_cache()
        clear_worldmonitor_cache()
        fastapi_app.dependency_overrides.clear()
