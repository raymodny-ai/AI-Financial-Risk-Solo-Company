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


@respx.mock
def test_pm_intel_feeds_sync_fx_cross_asset_cftc_cot_sge_premium_and_aisc(tmp_path):
    from app.risk_company.data_providers.adapters.pm_intel_feeds import (
        CFTC_DISAGG_URL,
        EASTMONEY_AU9999_KLINE_URL,
        PmIntelFeedsAdapter,
    )

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)

    # Build 80 trading days of mock Yahoo chart JSON for all 26 symbols
    base_ts = [int(pd.Timestamp(date(2025, 10, 1) + timedelta(days=i)).timestamp()) for i in range(120) if (date(2025, 10, 1) + timedelta(days=i)).weekday() < 5]

    def _yahoo_json(base_val, slope):
        return {
            "chart": {
                "result": [
                    {
                        "timestamp": base_ts,
                        "indicators": {"quote": [{"close": [round(base_val + i * slope, 4) for i in range(len(base_ts))]}]},
                    }
                ]
            }
        }

    # Mock specific values so we can verify exact deterministic true GSR (~86) and SGE premium!
    price_map = {
        "GC=F": (3500.0, 1.5),      # latest ~3626
        "SI=F": (40.0, 0.025),      # latest ~42.1 -> GSR ~86.1
        "CNY=X": (6.70, 0.0001),    # latest ~6.708
        "BZ=F": (82.0, 0.08),
        "HG=F": (5.2, 0.003),
        "ZAR=X": (17.5, 0.004),
        "CHF=X": (0.86, 0.0002),
        "AUDUSD=X": (0.64, 0.0002),
        "JPY=X": (158.0, 0.04),
        "510300.SS": (3.95, 0.002),
        "518880.SS": (7.30, 0.003),
    }

    def _yahoo_handler(request):
        sym = request.url.path.split("/")[-1]
        b, sl = price_map.get(sym, (50.0, 0.05))
        return httpx.Response(200, json=_yahoo_json(b, sl))

    respx.get(url__startswith="https://query1.finance.yahoo.com/v8/finance/chart/").mock(side_effect=_yahoo_handler)

    # Mock CFTC official Disaggregated COT JSON (20 weeks, latest is highest -> 100% percentile)
    cftc_rows = [
        {
            "report_date_as_yyyy_mm_dd": (date(2025, 8, 5) + timedelta(days=7 * i)).isoformat() + "T00:00:00.000",
            "m_money_positions_long_all": str(100000 + i * 2500),
            "m_money_positions_short_all": "20000",
            "open_interest_all": "450000",
        }
        for i in range(20)
    ]
    respx.get(CFTC_DISAGG_URL).mock(return_value=httpx.Response(200, json=cftc_rows))

    # Mock EastMoney SGE Au99.99 klines (~790 RMB/g vs ~782 parity -> positive ~+1.0% onshore premium)
    sge_klines = [
        f"{(date(2025, 10, 1) + timedelta(days=i)).isoformat()},{round(765.0 + i * 0.22, 2)}"
        for i in range(120)
        if (date(2025, 10, 1) + timedelta(days=i)).weekday() < 5
    ]
    respx.get(EASTMONEY_AU9999_KLINE_URL).mock(
        return_value=httpx.Response(200, json={"data": {"code": "AU9999", "klines": sge_klines}})
    )

    adapter = PmIntelFeedsAdapter(feeds_dir=feeds)
    res = adapter.sync_now(fundamentals_overrides={"aisc_usd_oz": 1580.0, "cb_ytd_tonnes": 675.0})
    assert res["ok"] is True
    assert res["yahoo_cross_asset"]["synced_count"] >= 20
    assert res["cftc_cot"]["ok"] is True
    assert res["cftc_cot"]["synced"]["CFTC_COT_GOLD"]["pctile_3y"] == 100.0
    assert res["sge_au9999"]["ok"] is True

    # Now compute QuantSnapshot for GLD and verify EVERY new deterministic metric populated!
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 2, 20))
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))

    assert 75.0 <= snap.metrics["Q-PM-GSR"].value <= 95.0
    assert "XAU/XAG" in snap.metrics["Q-PM-GSR"].label
    assert snap.metrics["Q-PM-COT-PCTILE"].value == 100.0
    assert snap.metrics["Q-PM-SGE-AU9999"].value is not None
    assert snap.metrics["Q-PM-SGE-PREM-PCT"].value is not None
    assert snap.metrics["Q-PM-CN-CSI300-CORR60"].value is not None
    assert snap.metrics["Q-PM-CB-BUYING-YTD"].value == 675.0
    assert snap.metrics["Q-PM-AISC-BENCHMARK"].value == 1580.0
    assert snap.metrics["Q-PM-AISC-MARGIN-PCT"].value > 50.0
    for mid in (
        "Q-PM-BRENT-CORR60",
        "Q-PM-USDZAR-CORR60",
        "Q-PM-USDCHF-CORR60",
        "Q-PM-AUDUSD-CORR60",
        "Q-PM-USDJPY-CORR60",
        "Q-PM-COPPER-CORR60",
        "Q-PM-PPLT-CORR60",
        "Q-PM-EEM-CORR60",
        "Q-PM-TLT-CORR60",
        "Q-PM-BTC-CORR60",
    ):
        assert mid in snap.metrics and snap.metrics[mid].value is not None


@pytest.mark.asyncio
async def test_secretary_owns_pm_data_updates_and_synthesizes_new_angles(tmp_path, monkeypatch):
    from app.risk_company.agents.secretary import build_executive_briefing, handle_secretary_chat

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    ref_dir = feeds / "reference"
    ref_dir.mkdir(parents=True, exist_ok=True)
    start = date(2025, 1, 2)
    _make_ref_csv(ref_dir / "XAUUSD.csv", start, 260, lambda i: 3200.0 + i * 1.6)
    _make_ref_csv(ref_dir / "XAGUSD.csv", start, 260, lambda i: 41.0 + i * 0.005)
    _make_ref_csv(ref_dir / "USDCNY.csv", start, 260, lambda i: 6.72)
    _make_ref_csv(ref_dir / "SGE_AU9999.csv", start, 260, lambda i: 790.0)
    _make_ref_csv(ref_dir / "CFTC_COT_GOLD.csv", start, 60, lambda i: 200000.0 - i * 1500.0)
    _make_ref_csv(ref_dir / "CFTC_COT_SILVER.csv", start, 60, lambda i: 50000.0 - i * 900.0)

    db_path = tmp_path / "sec_pm.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))

    with SessionLocal() as db:
        res = await handle_secretary_chat(
            "把央行购金更新为 820 吨、AISC 更新为 1620 美元，并整理新角度",
            db=db,
            runner=runner,
        )
        assert res["guardrail_triggered"] is False
        assert any(a["tool"] == "sync_pm_intel_feeds" for a in res["actions_taken"])
        assert "820" in res["reply"]
        assert "1620" in res["reply"]
        assert "新数据带来的新角度与观点" in res["reply"]

        briefing = build_executive_briefing(db)
        pm_snap = briefing.get("pm_intel_snapshot") or {}
        assert pm_snap.get("cb_buying_ytd_tonnes") == 820.0
        assert pm_snap.get("aisc_usd_oz") == 1620.0
        assert pm_snap.get("aisc_margin_pct") is not None and pm_snap["aisc_margin_pct"] > 50.0
        assert len(pm_snap.get("new_angles") or []) >= 2


@respx.mock
def test_google_trends_adapter_fixes_all_7_bugs_and_integrates_mcp_secretary(tmp_path, monkeypatch):
    from app.risk_company.agents.secretary import build_executive_briefing
    from app.risk_company.data_providers.adapters.google_trends import (
        GoogleTrendsFinanceAdapter,
        is_latin_english,
        merge_near_duplicates,
        TrendEntry,
    )
    from main import app as fastapi_app

    # 1. Regression for Unicode punctuation bug: smart quotes ‘ ’ “ ” and em-dash — MUST pass!
    assert is_latin_english("Fed’s Warsh warns on ‘higher-for-longer’ — Treasury yields jump €10B") is True
    assert is_latin_english("日経平均株価が急落") is False

    # 2. Regression for merge_near_duplicates: single word 'gold' must NOT swallow 'gold medal olympics'
    m_res = merge_near_duplicates(
        [
            TrendEntry(geo="US", keyword="gold", traffic=50000, traffic_raw="50K+", pub_date=""),
            TrendEntry(geo="US", keyword="gold price usd", traffic=20000, traffic_raw="20K+", pub_date=""),
            TrendEntry(geo="GB", keyword="gold medal olympics", traffic=10000, traffic_raw="10K+", pub_date=""),
        ]
    )
    assert len(m_res) == 2
    assert any("gold medal olympics" == t.keyword for t in m_res)

    # 3. Regression for `earnings` typo fix, headline semantics, and dynamic WatchlistItem matching
    sample_rss = """<?xml version="1.0" encoding="UTF-8"?>
    <rss xmlns:ht="https://trends.google.com/trending/rss" version="2.0"><channel>
      <item>
        <title>NVDA earnings</title>
        <ht:approx_traffic>200K+</ht:approx_traffic>
        <pubDate>Mon, 21 Dec 2026 14:00:00 -0800</pubDate>
        <ht:news_item>
          <ht:news_item_title>Nvidia’s Q4 earnings beat — Wall Street cheers AI capex</ht:news_item_title>
          <ht:news_item_source>CNBC</ht:news_item_source>
          <ht:news_item_url>https://www.cnbc.com/2026/12/21/nvda-earnings.html</ht:news_item_url>
        </ht:news_item>
      </item>
      <item>
        <title>Hormuz oil shock</title>
        <ht:approx_traffic>100K+</ht:approx_traffic>
        <pubDate>Mon, 21 Dec 2026 15:00:00 -0800</pubDate>
        <ht:news_item>
          <ht:news_item_title>Brent crude oil surges past $95 on Strait of Hormuz tension</ht:news_item_title>
          <ht:news_item_source>Reuters</ht:news_item_source>
          <ht:news_item_url>https://www.reuters.com/world/middle-east/oil-2026/</ht:news_item_url>
        </ht:news_item>
      </item>
      <item>
        <title>lakers vs warriors</title>
        <ht:approx_traffic>500K+</ht:approx_traffic>
        <pubDate>Mon, 21 Dec 2026 16:00:00 -0800</pubDate>
        <ht:news_item>
          <ht:news_item_title>Lakers beat Warriors in overtime thriller</ht:news_item_title>
          <ht:news_item_source>ESPN</ht:news_item_source>
          <ht:news_item_url>https://www.espn.com/nba/story/123</ht:news_item_url>
        </ht:news_item>
      </item>
    </channel></rss>"""

    respx.get(url__startswith="https://trends.google.com/trending/rss").mock(
        return_value=httpx.Response(200, text=sample_rss)
    )

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    adapter = GoogleTrendsFinanceAdapter(feeds_dir=feeds)
    res = adapter.sync_now(geos=["US", "GB"], watchlist_terms={"NVDA": "NVIDIA Corporation"})
    assert res["ok"] is True
    assert res["finance_count"] == 2
    assert res["watchlist_hit_count"] == 1
    assert res["items"][0]["keyword"] == "NVDA earnings"
    assert "NVDA" in res["items"][0]["watchlist_hits"]
    # Smart quote + em-dash headline preserved!
    assert "Nvidia’s Q4 earnings beat — Wall Street" in res["items"][0]["news"][0]["title"]

    # 4. Verify atomic preservation when upstream fails (must NOT wipe cached snapshot!)
    respx.get(url__startswith="https://trends.google.com/trending/rss").mock(
        return_value=httpx.Response(503, text="Service Unavailable")
    )
    fail_res = adapter.sync_now(geos=["US"])
    assert fail_res["ok"] is False
    assert adapter.load_latest()["finance_count"] == 2

    # 5. Verify MCP tool `risk_get_google_trends_finance` & Secretary briefing integration
    db_path = tmp_path / "gt_mcp.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", True)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))
    try:
        client = TestClient(fastapi_app)
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "risk_get_google_trends_finance", "arguments": {"query": "NVDA"}},
            },
        )
        assert r.status_code == 200
        payload = json.loads(r.json()["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["matched_count"] == 1
        assert payload["items"][0]["keyword"] == "NVDA earnings"

        with SessionLocal() as db:
            brief = build_executive_briefing(db)
            assert brief["google_trends_snapshot"]["finance_count"] == 2
            assert "Google Trends" in brief["summary_markdown"]
    finally:
        fastapi_app.dependency_overrides.clear()


def test_daily_macro_brief_adapter_compact_slicing_fred_mirror_mcp_and_secretary(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.models.database import Base, get_db
    from app.risk_company.agents.secretary import build_executive_briefing
    from app.risk_company.data_providers.adapters.daily_macro_brief import DailyMacroBriefAdapter
    from app.risk_company.data_providers.adapters.fred_macro import _FRED_HEADERS
    from app.risk_company.llm.router import LLMRouter
    from app.risk_company.orchestrator.runner import RiskWorkflowRunner
    from main import app as fastapi_app

    # 1. Verify FRED anti-bot fix: no browser User-Agent in _FRED_HEADERS
    assert "User-Agent" not in _FRED_HEADERS

    feeds = tmp_path / "feeds"
    adapter = DailyMacroBriefAdapter(feeds_dir=feeds)
    adapter.raw_dir.mkdir(parents=True, exist_ok=True)

    # 2. Seed sample FRED .txt files and verify atomic mirror into reference/{SID}.csv
    (adapter.raw_dir / "fred_DFII10.txt").write_text(
        "observation_date,DFII10\n2026-12-17,2.71\n2026-12-18,.\n2026-12-21,2.68\n",
        encoding="utf-8",
    )
    (adapter.raw_dir / "fred_SOFR.txt").write_text(
        "observation_date,SOFR\n2026-12-18,4.35\n2026-12-21,4.39\n",
        encoding="utf-8",
    )
    mirror_res = adapter.mirror_fred_to_reference()
    assert mirror_res["mirrored_count"] == 2
    assert (feeds / "reference" / "DFII10.csv").exists()
    df_dfii = pd.read_csv(feeds / "reference" / "DFII10.csv")
    assert list(df_dfii.columns) == ["date", "value"]
    assert float(df_dfii["value"].iloc[-1]) == 2.68

    # 3. Seed realistic brief_data.json (including 200-point profile arrays to verify stripping!) + calendar_digest.md
    sample_brief = {
        "generated": "2026-12-21T10:05:00",
        "as_of_session": "2026-12-18",
        "session_status": "normal",
        "run_date_ny": "2026-12-21",
        "prices": {
            "NDX": {"close": 21500.0, "date": "2026-12-18", "stale": False, "chg1": -0.8, "chg5": 1.1, "chg20": 2.4, "dd_from_hi_52w": -3.2, "rv20": 18.5, "last10": [["2026-12-18", -0.8]] * 10},
            "GLD": {"close": 335.5, "date": "2026-12-18", "stale": False, "chg1": 0.6, "chg5": -1.2, "chg20": -2.5, "dd_from_hi_52w": -5.1, "rv20": 21.0, "last10": [["2026-12-18", 0.6]] * 10},
        },
        "cross": {"QQQ_GLD_20d": 0.52, "QQQ_GLD_60d": 0.31},
        "rates": {
            "SOFR": 4.39, "SOFR_date": "2026-12-18", "IORB": 4.35, "spread_bp": 4,
            "spread_series": [["2026-12-18", 4]] * 45,
            "run_days": 5, "longest_run_days": 9,
            "WALCL_T": 6.81, "WALCL_chg_4w_B": -35.0,
            "WRESBAL_T": 2.95, "WRESBAL_chg_4w_B": -82.5,
            "TGA_T": 0.88, "TGA_chg_4w_B": 65.0,
            "DFII10": 2.68, "DGS10": 4.65, "DGS2": 4.32, "T10Y2Y": 0.33, "T10YIE": 1.97,
            "HY_OAS": 3.12, "HY_pct_rank_52w": 22.0,
        },
        "gamma": {
            "GLD": {
                "spot": 335.5, "chain_ts": "2026-12-18 16:15:00", "used": 1200, "chain_total": 1800,
                "net_bs": -420_000_000.0, "calls_bs": 600_000_000.0, "puts_bs": -1_020_000_000.0, "net_cboe": -410_000_000.0,
                "flips": [[339.0, "neg->pos"]],
                "put_walls": [[330.0, -350_000_000.0], [325.0, -220_000_000.0]],
                "call_walls": [[345.0, 290_000_000.0]],
                "per_expiry": [["2026-12-24", -180_000_000.0]],
                "profile": [[300.0 + i, float(i)] for i in range(200)],
            },
            "NDX": {
                "spot": 21500.0, "chain_ts": "2026-12-18 16:15:00", "used": 2500, "chain_total": 4000,
                "net_bs": -1_500_000_000.0, "calls_bs": 1_000_000_000.0, "puts_bs": -2_500_000_000.0, "net_cboe": -1_480_000_000.0,
                "flips": [[21800.0, "neg->pos"]], "put_walls": [[21000.0, -900_000_000.0]], "call_walls": [[22000.0, 700_000_000.0]], "per_expiry": [["2026-12-24", -600_000_000.0]],
                "profile": [[20000.0 + i * 10, float(i)] for i in range(200)],
            },
            "QQQ": {
                "spot": 522.0, "chain_ts": "2026-12-18 16:15:00", "used": 2200, "chain_total": 3500,
                "net_bs": -1_100_000_000.0, "calls_bs": 900_000_000.0, "puts_bs": -2_000_000_000.0, "net_cboe": -1_050_000_000.0,
                "flips": [[530.0, "neg->pos"]], "put_walls": [[510.0, -600_000_000.0]], "call_walls": [[535.0, 500_000_000.0]], "per_expiry": [["2026-12-24", -450_000_000.0]],
                "profile": [[480.0 + i, float(i)] for i in range(200)],
            },
        },
        "combined": {"ratio": 41.188, "net": -2_600_000_000.0, "flip_qqq": [530.2], "flip_ndx": [21838]},
    }
    (adapter.raw_dir / "brief_data.json").write_text(json.dumps(sample_brief), encoding="utf-8")
    (adapter.raw_dir / "calendar_digest.md").write_text(
        "# 美国宏观数据与财政日历汇总\n\n## 一、FRED 官方一手宏观基准表\n| 通胀 | `CPIAUCSL` | +3.7% |\n\n## 三、未来 10 个交易日美国宏观事件与财政部拍卖/交割窗口\n| 公布日 | 重要度 | 指标原名 | 预期 | 前值 | 说明 |\n| :--- | :--- | :--- | :--- | :--- | :--- |\n| 2026-12-22 | medium | 5-Year TIPS Auction | - | 2.367% | 5年期TIPS拍卖 |\n| 2026-12-23 | high | Core PCE Price Index YoY | 3.3% | 3.3% | 核心PCE同比 |\n",
        encoding="utf-8",
    )

    # 4. Verify role-scoped compact slicing & zero profile/spread_series bloat
    liq = adapter.get_compact_summary(scope="liquidity")
    assert liq["ok"] is True
    assert "rates" in liq and "gamma" not in liq and "calendar" not in liq
    assert "spread_series" not in liq["rates"]
    assert "last10" not in liq["benchmark_prices"]["GLD"]
    assert any("SOFR-IORB" in s for s in liq["risk_signals"])

    gam = adapter.get_compact_summary(scope="gamma")
    assert gam["ok"] is True
    assert "gamma" in gam and "rates" not in gam
    assert "profile" not in gam["gamma"]["GLD"]
    assert gam["gamma"]["GLD"]["net_bs_B"] == -0.42
    assert gam["combined_ndx_qqq"]["net_B"] == -2.6

    cal = adapter.get_compact_summary(scope="calendar")
    assert cal["ok"] is True
    assert "Core PCE" in cal["calendar"]["upcoming_10d_markdown"]
    assert "5-Year TIPS Auction" in cal["calendar"]["upcoming_10d_markdown"]

    # 5. Verify MCP #19 tool call + Secretary daily_macro_brief_snapshot
    db_path = tmp_path / "dmb_mcp.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", True)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))
    try:
        client = TestClient(fastapi_app)
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "risk_get_daily_macro_brief", "arguments": {"scope": "gamma", "refresh": False}},
            },
        )
        assert r.status_code == 200
        payload = json.loads(r.json()["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["gamma"]["GLD"]["net_bs_B"] == -0.42

        with SessionLocal() as db:
            brief = build_executive_briefing(db)
            assert brief["daily_macro_brief_snapshot"]["sofr_iorb_spread_bp"] == 4
            assert brief["daily_macro_brief_snapshot"]["gld_net_gamma_B"] == -0.42
            assert "SOFR-IORB" in brief["summary_markdown"]
    finally:
        fastapi_app.dependency_overrides.clear()


@respx.mock
def test_capital_market_news_5source_adapter_dynamic_pdf_mcp_and_secretary(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from pathlib import Path
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.models.database import Base, get_db
    from app.risk_company.agents.secretary import build_executive_briefing
    from app.risk_company.data_providers.adapters.capital_market_news import (
        CapitalMarketNewsAdapter,
        FX678_KX_URL,
        FXSTREET_RSS_URL,
        INVESTINGLIVE_RSS_URL,
        KITCO_NEWS_URL,
        SINA_7X24_URL,
        TE_GNEWS_RSS_URL,
        parse_fx678_html,
        parse_kitco_html,
    )
    from app.risk_company.llm.router import LLMRouter
    from app.risk_company.orchestrator.runner import RiskWorkflowRunner
    from main import app as fastapi_app

    now_utc = datetime.now(timezone.utc)
    iso_est = now_utc.strftime("%Y-%m-%dT%H:%M:%S+0000")
    rfc_now = now_utc.strftime("%a, %d %b %Y %H:%M:%S GMT")
    bj_ts14 = (now_utc + timedelta(hours=8)).strftime("%Y%m%d%H%M%S")
    bj_day8 = bj_ts14[:8]
    bj_fmt = (now_utc + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")

    # 1. Mock all 5 sources cleanly
    kitco_nd = {
        "props": {
            "pageProps": {
                "dehydratedState": {
                    "queries": [
                        {
                            "queryKey": ["newsLandingPage"],
                            "state": {
                                "data": {
                                    "queue": {
                                        "items": [
                                            {
                                                "title": "Gold and silver prices ease as 10-year Treasury yields climb above 5% ahead of PCE",
                                                "urlAlias": "/news/article/test-gold-yields",
                                                "updatedAt": iso_est,
                                                "teaserSnippet": "Spot gold and silver fell while US 10-year Treasury yields and DXY rose.",
                                            }
                                        ]
                                    }
                                }
                            },
                        }
                    ]
                }
            }
        }
    }
    kitco_html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(kitco_nd)}</script></html>'
    il_rss = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
        <item><title>Federal Reserve officials weigh January rate hike as inflation stays sticky</title>
        <link>https://www.investinglive.com/news/fed-hike</link><pubDate>{rfc_now}</pubDate>
        <description>Fed speakers signal caution on rate cuts while DXY and Nasdaq futures react.</description></item>
    </channel></rss>"""
    fxs_rss = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
        <item><title>Bitcoin rebounds above 95k as NVDA leads Nasdaq tech rally</title>
        <link>https://www.fxstreet.com/news/btc-ndx</link><pubDate>{rfc_now}</pubDate>
        <description>Risk appetite lifts Bitcoin, S&amp;P 500 and Nasdaq.</description></item>
    </channel></rss>"""
    te_rss = f"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>
        <item><title>United States 10Y Treasury Yield rises - Trading Economics</title>
        <link>https://tradingeconomics.com/united-states/government-bond-yield</link><pubDate>{rfc_now}</pubDate>
        <description>US 10Y Treasury yield climbs on fiscal supply.</description></item>
    </channel></rss>"""
    fx678_html = f'<a href="https://www.fx678.com/C/{bj_day8}/{bj_ts14}1234.html">黄金与原油盘中波动：中东局势与美债收益率共振施压金价</a>'
    sina_json = {
        "result": {
            "data": {
                "feed": {
                    "list": [
                        {
                            "rich_text": "【美联储流动性观察】隔夜回购利率SOFR走高，美元指数短线走强。",
                            "create_time": bj_fmt,
                            "docurl": "https://finance.sina.com.cn/7x24/test",
                        }
                    ]
                }
            }
        }
    }

    # Verify timezone conversion accuracy on Kitco (-0500 -> +5h) & fx678 (Beijing -> -8h)
    tz_kitco = parse_kitco_html(
        '<html><script id="__NEXT_DATA__">{"props":{"pageProps":{"dehydratedState":{"queries":[{"state":{"data":{"q":{"items":[{"title":"Gold hits fresh level in NY trade","urlAlias":"/news/article/tz","updatedAt":"2026-12-21T09:00:00-0500"}]}}}}]}}}}</script></html>'
    )
    assert tz_kitco[0]["published_at"] == "2026-12-21T14:00:00Z"
    tz_fx = parse_fx678_html('<a href="https://www.fx678.com/C/20261221/202612211600009999.html">黄金与美元走势快讯测试条目</a>')
    assert tz_fx[0]["published_at"] == "2026-12-21T08:00:00Z"

    respx.get(KITCO_NEWS_URL).mock(return_value=httpx.Response(200, text=kitco_html))
    respx.get(INVESTINGLIVE_RSS_URL).mock(return_value=httpx.Response(200, text=il_rss))
    respx.get(FXSTREET_RSS_URL).mock(return_value=httpx.Response(200, text=fxs_rss))
    respx.get(TE_GNEWS_RSS_URL).mock(return_value=httpx.Response(200, text=te_rss))
    respx.get(FX678_KX_URL).mock(return_value=httpx.Response(200, text=fx678_html))
    respx.get(SINA_7X24_URL).mock(return_value=httpx.Response(200, json=sina_json))

    feeds = tmp_path / "feeds"
    adapter = CapitalMarketNewsAdapter(feeds_dir=feeds)
    res = adapter.sync_now(watchlist_terms={"NVDA": "Nvidia", "GLD": "Gold"})
    assert res["ok"] is True
    assert res["item_count"] == 6
    assert res["en_count"] == 4 and res["cn_count"] == 2
    assert res["watchlist_hit_count"] >= 1
    assert Path(res["markdown_path"]).exists()
    assert "不含任何市场方向判断" in Path(res["markdown_path"]).read_text(encoding="utf-8")
    # Dynamic date file naming (never hardcoded 2026-12-03!)
    assert res["date"] in Path(res["markdown_path"]).name
    if res.get("pdf_path"):
        assert Path(res["pdf_path"]).exists()
        assert Path(res["pdf_path"]).stat().st_size > 2000

    # 2. Verify MCP #20 tool (`risk_get_capital_market_news`) + asset filtering + Secretary briefing integration
    db_path = tmp_path / "cn_mcp.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", True)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))
    try:
        client = TestClient(fastapi_app)
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "risk_get_capital_market_news", "arguments": {"asset": "XAU", "refresh": False}},
            },
        )
        assert r.status_code == 200
        payload = json.loads(r.json()["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["matched_count"] >= 2
        assert all("XAU" in it["affected_assets"] for it in payload["items"])

        with SessionLocal() as db:
            brief = build_executive_briefing(db)
            assert brief["capital_news_snapshot"]["item_count"] == 6
            assert "资本市场 5 源新闻简报" in brief["summary_markdown"]
    finally:
        fastapi_app.dependency_overrides.clear()


@respx.mock
def test_nq_gamma_brief_adapter_invariants_redlines_mcp_and_secretary(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from pathlib import Path
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.models.database import Base, get_db
    from app.risk_company.agents.secretary import build_executive_briefing
    from app.risk_company.data_providers.adapters.nq_gamma_brief import (
        NIUBI_HISTORY_URL,
        NIUBI_SNAPSHOT_URL,
        NqGammaBriefAdapter,
        compute_nq_gamma_report,
    )
    from app.risk_company.llm.router import LLMRouter
    from app.risk_company.orchestrator.runner import RiskWorkflowRunner
    from main import app as fastapi_app

    # 1. Verify empty gamma frames returns clean FATAL without IndexError crash
    empty_sum, _ = compute_nq_gamma_report({"gamma": None}, {"trading_session_id": "NQ-2026-12-21-RTH", "frames": []})
    assert empty_sum["ok"] is False
    assert any("没有任何带 gamma" in f for f in empty_sum["fatal"])

    # 2. Build 24 synthetic 30s frames (12 positive then 12 negative -> 1 clean regime flip)
    t_start = datetime(2026, 12, 21, 14, 30, 0, tzinfo=timezone.utc)
    frames = []
    for i in range(24):
        ts = (t_start + timedelta(seconds=30 * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
        g_val = 2_000_000.0 if i < 12 else -1_500_000.0
        # Put a reliable ZGL on frame 10 (distance 120 <= 300) and an unreliable ZGL (distance 1400 > 300) on later frames
        zgl_root = 27880.0 if i <= 10 else 29400.0
        frames.append(
            {
                "input_as_of": ts,
                "current_forward": 28000.0,
                "atm_iv": 0.62 if i == 23 else 0.18,
                "gamma": {
                    "net_usd_per_1pct": g_val,
                    "profile": {"strikes": [27500.0, 28000.0, 28500.0], "total_usd_per_1pct": [g_val * 0.2, g_val * 0.5, g_val * 0.3]},
                },
                "vanna": {
                    "net_usd_per_1vol_point": 50_000.0,
                    "profile": {"strikes": [28000.0], "total_usd_per_1vol_point": [50_000.0]},
                },
                "charm": {
                    "net_usd_per_day": -80_000.0,
                    "profile": {"strikes": [28000.0], "total_usd_per_day": [-80_000.0]},
                },
                "zgl": {"baseline_selected_root": zgl_root, "iv_sensitivity_band": {"low": 27820.0, "high": 27940.0}},
                "regime": {"label": "positive_gamma" if g_val > 0 else "negative_gamma", "p_positive_gamma": 0.9 if g_val > 0 else 0.1},
                "structure_levels": {"support": 27600.0, "resistance": 28300.0},
            }
        )

    # 3. Verify mathematical invariant catches drift when net != sum(profile)
    bad_frames = json.loads(json.dumps(frames))
    bad_frames[0]["gamma"]["net_usd_per_1pct"] = 9_999_999.0
    bad_sum, _ = compute_nq_gamma_report({"gamma": None}, {"trading_session_id": "NQ-2026-12-21-RTH", "frames": bad_frames})
    assert bad_sum["ok"] is False
    assert bad_sum["invariant_violations"] == 1

    # 4. Mock live API & verify full sync_now + red-line notes + MCP #21 + Secretary integration
    respx.get(NIUBI_SNAPSHOT_URL).mock(return_value=httpx.Response(200, json={"gamma": None}))
    respx.get(NIUBI_HISTORY_URL).mock(
        return_value=httpx.Response(200, json={"trading_session_id": "NQ-2026-12-21-RTH", "frames": frames})
    )

    feeds = tmp_path / "feeds"
    adapter = NqGammaBriefAdapter(feeds_dir=feeds)
    res = adapter.sync_now()
    assert res["ok"] is True
    assert res["invariant_ok"] is True
    assert res["gamma_frames"] == 24
    assert res["flips"] == 1
    assert res["iv_divergent"] is True
    assert res["zgl_reliable_frames"] == 11
    assert res["last_reliable_zgl"]["level"] == 27880.0
    assert any("snapshot.gamma=null" in n for n in res["notes"])
    assert any("临到期 IV 发散" in n for n in res["notes"])
    assert Path(res["markdown_path"]).exists()

    db_path = tmp_path / "nqg_mcp.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", True)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))
    try:
        client = TestClient(fastapi_app)
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "risk_get_nq_gamma_brief", "arguments": {"refresh": False}},
            },
        )
        assert r.status_code == 200
        payload = json.loads(r.json()["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["session"] == "NQ-2026-12-21-RTH"
        assert "严禁混用" in payload["methodology_guard"]

        with SessionLocal() as db:
            brief = build_executive_briefing(db)
            assert brief["nq_gamma_snapshot"]["session"] == "NQ-2026-12-21-RTH"
            assert brief["nq_gamma_snapshot"]["flips"] == 1
            assert "NQ 0DTE" in brief["summary_markdown"]

            # Verify Pre-Market vs Post-Close split & scheduled delivery archive
            from app.risk_company.agents.secretary import deliver_scheduled_briefing

            pre = build_executive_briefing(db, edition="pre_market", feeds_dir=feeds)
            post = build_executive_briefing(db, edition="post_close", feeds_dir=feeds)
            assert pre["edition"] == "pre_market" and "美股开盘前晨报" in pre["summary_markdown"]
            assert "NQ 0DTE" not in pre["summary_markdown"]
            assert post["edition"] == "post_close" and "美股收盘后全量复盘简报" in post["summary_markdown"]
            assert "NQ 0DTE" in post["summary_markdown"]
            assert len(pre["delivery_schedule"]) >= 8

            deliv = deliver_scheduled_briefing(db, edition="post_close", feeds_dir=feeds)
            assert deliv["ok"] is True
            assert Path(deliv["archive_path"]).exists()
            assert Path(deliv["latest_path"]).exists()
    finally:
        fastapi_app.dependency_overrides.clear()


@respx.mock
def test_intraday_sentinel_3pillars_flip_dedupe_cooldown_mcp_and_p1_notify(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from fastapi.testclient import TestClient

    from app.core.config import settings
    from app.models.database import Base, get_db
    from app.risk_company.agents.secretary import build_executive_briefing, notify_intraday_p1_alerts
    from app.risk_company.data_providers.adapters.capital_market_news import (
        FX678_KX_URL,
        INVESTINGLIVE_RSS_URL,
        KITCO_NEWS_URL,
        SINA_7X24_URL,
    )
    from app.risk_company.data_providers.adapters.intraday_sentinel import (
        IntradaySentinelAdapter,
        is_us_rth_window,
    )
    from app.risk_company.data_providers.adapters.nq_gamma_brief import NIUBI_SNAPSHOT_URL
    from app.risk_company.llm.router import LLMRouter
    from app.risk_company.models import SecretaryMessage
    from app.risk_company.orchestrator.runner import RiskWorkflowRunner
    from main import app as fastapi_app

    # 1. RTH window check (Tue 10:30 ET = 15:30Z -> True; Tue 09:10 ET = 14:10Z -> False; Sat -> False)
    rth_t = datetime(2026, 12, 22, 15, 30, 0, tzinfo=timezone.utc)
    assert is_us_rth_window(rth_t) is True
    assert is_us_rth_window(datetime(2026, 12, 22, 14, 10, 0, tzinfo=timezone.utc)) is False
    assert is_us_rth_window(datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)) is False

    # 2. Mock Yahoo 5m (GLD -3.2% P1 shock, ^VIX +10% P2 surge, others flat)
    def _yh_mock(request):
        sym = request.url.path.split("/")[-1]
        if sym == "GLD":
            closes = [330.0, 329.0, 327.0, 324.0, 320.5]
            prev, cur = 331.29, 320.5
        elif sym in ("%5EVIX", "^VIX"):
            closes = [21.0, 21.5, 22.0, 22.5, 23.2]
            prev, cur = 21.0, 23.2
        else:
            closes = [100.0, 100.1, 100.2, 100.1, 100.2]
            prev, cur = 100.0, 100.2
        return httpx.Response(
            200,
            json={
                "chart": {
                    "result": [
                        {
                            "meta": {
                                "regularMarketPrice": cur,
                                "chartPreviousClose": prev,
                                "regularMarketTime": int(rth_t.timestamp()),
                            },
                            "indicators": {"quote": [{"close": closes}]},
                        }
                    ]
                }
            },
        )

    respx.get(url__startswith="https://query1.finance.yahoo.com/v8/finance/chart/").mock(side_effect=_yh_mock)

    # Mock NQ 0DTE snapshot: patrol 1 positive_gamma -> patrol 2 flips to negative_gamma!
    nq_calls = {"n": 0}

    def _nq_mock(request):
        nq_calls["n"] += 1
        if nq_calls["n"] == 1:
            return httpx.Response(
                200,
                json={
                    "input_as_of": "2026-12-22T15:30:00Z",
                    "current_forward": 27800.0,
                    "atm_iv": 0.22,
                    "gamma": {"net_usd_per_1pct": 5_000_000.0},
                    "regime": {"label": "positive_gamma"},
                    "zgl": {"baseline_selected_root": 27720.0},
                },
            )
        return httpx.Response(
            200,
            json={
                "input_as_of": "2026-12-22T15:50:00Z",
                "current_forward": 27700.0,
                "atm_iv": 0.25,
                "gamma": {"net_usd_per_1pct": -18_000_000.0},
                "regime": {"label": "negative_gamma"},
                "zgl": {"baseline_selected_root": 27720.0},
            },
        )

    respx.get(NIUBI_SNAPSHOT_URL).mock(side_effect=_nq_mock)

    # Mock breaking news wires
    bj_fmt = (rth_t + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
    respx.get(SINA_7X24_URL).mock(
        return_value=httpx.Response(
            200,
            json={
                "result": {
                    "data": {
                        "feed": {
                            "list": [
                                {
                                    "rich_text": "【突发】霍尔木兹海峡航运紧张升级，国际原油短线飙升。",
                                    "create_time": bj_fmt,
                                    "docurl": "https://finance.sina.com.cn/7x24/hormuz",
                                }
                            ]
                        }
                    }
                }
            },
        )
    )
    respx.get(FX678_KX_URL).mock(return_value=httpx.Response(200, text="<html></html>"))
    respx.get(INVESTINGLIVE_RSS_URL).mock(return_value=httpx.Response(200, text="<rss><channel></channel></rss>"))
    respx.get(KITCO_NEWS_URL).mock(return_value=httpx.Response(200, text="<html></html>"))

    feeds = tmp_path / "feeds"
    adapter = IntradaySentinelAdapter(feeds_dir=feeds, cooldown_minutes=30)

    # Patrol #1: emits GLD P1 shock + VIX P2 + Hormuz P1 breaking news
    p1 = adapter.patrol_now(
        watchlist_items=[{"symbol": "GLD", "display_name": "黄金ETF", "asset_class": "PM_ETF", "is_holding": True}],
        now_utc=rth_t,
        include_worldmonitor=False,
    )
    assert p1["ok"] is True
    assert p1["new_p1_count"] >= 2
    assert any(a["symbol"] == "GLD" and a["severity"] == "P1" for a in p1["new_alerts"])
    assert any(a["category"] == "breaking_news" and a["severity"] == "P1" for a in p1["new_alerts"])

    # Patrol #2 (+20 min, inside 30m cooldown): GLD/VIX/Hormuz suppressed, NEW NQ positive->negative P1 flip fires!
    p2 = adapter.patrol_now(
        watchlist_items=[{"symbol": "GLD", "display_name": "黄金ETF", "asset_class": "PM_ETF", "is_holding": True}],
        now_utc=rth_t + timedelta(minutes=20),
        include_worldmonitor=False,
    )
    assert p2["suppressed_by_cooldown"] >= 2
    assert any(a["category"] == "nq_0dte_gamma" and a["severity"] == "P1" and "翻转" in a["title"] for a in p2["new_alerts"])
    # Hormuz news deduplicated by seen_news so NOT re-emitted
    assert not any(a["category"] == "breaking_news" for a in p2["new_alerts"])

    # 3. Verify MCP #22 tool + P1 Secretary notification + Briefing snapshot
    db_path = tmp_path / "sentinel_mcp.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", True)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))
    try:
        client = TestClient(fastapi_app)
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "risk_get_intraday_sentinel", "arguments": {"severity": "P1", "refresh": False}},
            },
        )
        assert r.status_code == 200
        payload = json.loads(r.json()["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert payload["today_p1_count"] >= 3
        assert all(a["severity"] == "P1" for a in payload["alerts"])

        with SessionLocal() as db:
            nres = notify_intraday_p1_alerts(db, p2)
            assert nres["notified"] is True and nres["count"] >= 1
            assert db.query(SecretaryMessage).count() == 1
            brief = build_executive_briefing(db, edition="post_close", feeds_dir=feeds)
            assert brief["intraday_sentinel_snapshot"]["today_p1_count"] >= 3
            assert "盘中哨兵当日异动回放" in brief["summary_markdown"]
    finally:
        fastapi_app.dependency_overrides.clear()


def test_qoder_10_agent_team_zero_trust_permission_matrix():
    """Verify all 10 Qoder custom agents have valid YAML frontmatter & strict zero-trust tool isolation."""
    from pathlib import Path
    import yaml

    agents_dir = Path(__file__).resolve().parents[2] / ".qoder" / "agents"
    expected_names = {
        "秘书",
        "美股基本面官",
        "ETF结构官",
        "贵金属结构官",
        "微结构择时官",
        "宏观地缘官",
        "舆情推演官",
        "多方立论官",
        "空方红队官",
        "合规溯源官",
    }
    found = {}
    for md_path in sorted(agents_dir.glob("*.md")):
        raw = md_path.read_text(encoding="utf-8")
        assert raw.startswith("---\n"), f"{md_path.name} missing YAML frontmatter"
        parts = raw.split("---", 2)
        assert len(parts) == 3, f"{md_path.name} malformed YAML frontmatter"
        meta = yaml.safe_load(parts[1])
        assert meta["name"] == md_path.stem
        found[meta["name"]] = meta

    assert set(found.keys()) == expected_names

    # 1. Zero-Trust Universal Lock: ALL 10 agents MUST physically block Write, Edit, Bash, risk_submit_decision
    universal_blocked = {"Write", "Edit", "Bash", "mcp__solo-ai-risk-desk__risk_submit_decision"}
    for name, meta in found.items():
        tools = set(meta.get("tools") or [])
        disallowed = set(meta.get("disallowedTools") or [])
        assert universal_blocked.issubset(disallowed), f"{name} missing universal disallowedTools"
        assert tools.isdisjoint(universal_blocked), f"{name} illegally allows blocked tool"

    # 2. Strict per-seat capability boundaries
    assert found["多方立论官"]["tools"] == []
    assert found["多方立论官"]["mcpServers"] == []
    assert set(found["空方红队官"]["tools"]) == {"mcp__solo-ai-risk-desk__risk_get_lessons"}

    # Only 舆情推演官 holds MiroFish submit permission
    mirofish_holders = [n for n, m in found.items() if "mcp__solo-ai-risk-desk__risk_mirofish_submit_sim" in (m.get("tools") or [])]
    assert mirofish_holders == ["舆情推演官"]

    # Only 合规溯源官 holds risk_save_card & risk_verify_provenance
    save_holders = [n for n, m in found.items() if "mcp__solo-ai-risk-desk__risk_save_card" in (m.get("tools") or [])]
    verify_holders = [n for n, m in found.items() if "mcp__solo-ai-risk-desk__risk_verify_provenance" in (m.get("tools") or [])]
    assert save_holders == ["合规溯源官"]
    assert verify_holders == ["合规溯源官"]

    # Fundamentals & ETF seats MUST NOT have 8524 or options tools
    for seat in ("美股基本面官", "ETF结构官"):
        t = set(found[seat]["tools"])
        assert "mcp__solo-ai-risk-desk__risk_get_8524_slice" not in t
        assert "mcp__solo-ai-risk-desk__risk_get_daily_macro_brief" not in t
        assert "mcp__solo-ai-risk-desk__risk_get_nq_gamma_brief" not in t








