"""TDD offline unit & integration tests for TradingEconomics US Macro Calendar monitoring (Route A)."""
from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.agents.secretary import build_executive_briefing
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from main import app as fastapi_app

# Sanitized real DOM sample captured from NAS qoder-desktop Chromium (TZ=UTC) on zh.tradingeconomics.com/calendar
SAMPLE_TE_TABLE_HTML = """
<table><tr><td>toolbar table 0</td></tr></table>
<table id="calendar">
  <thead class="table-header">
    <tr><th>22/12/2026</th><th>现值</th><th>前次数据</th><th>市场预期值</th><th>预测</th></tr>
  </thead>
  <tbody>
    <tr data-url="/united-states/calendar" data-id="418461" data-country="united states" data-category="calendar" data-event="cb consumer confidence" data-symbol="USD CALENDAR">
      <td style="white-space: nowrap;" class=" 2026-12-22">
        <span class="event-22 calendar-date-2"> 03:00 PM </span>
      </td>
      <td class="calendar-item">
        <table><tbody><tr><td><div class="flag flag-us"></div></td><td class="calendar-iso">US</td></tr></tbody></table>
      </td>
      <td>
        <span>世界大型企业联合会消费者信心指数</span> <span class="calendar-reference">DEC</span>
      </td>
      <td><a href="/united-states/calendar"><span id="actual">92.2</span></a></td>
      <td>
        <span id="previous">102.4</span>
        <span id="revised" data-bs-toggle="tooltip" title="先前修订自 103.3">®</span>
      </td>
      <td><span id="consensus">101.6</span></td>
      <td><span id="forecast">103.7</span></td>
    </tr>
    <tr data-url="/euro-area/inflation-rate" data-id="999001" data-country="euro area" data-category="inflation rate" data-event="inflation rate yoy" data-symbol="EUCPYY">
      <td class=" 2026-12-22"><span class="calendar-date-3">10:00 AM</span></td>
      <td><table><tbody><tr><td>EA</td></tr></tbody></table></td>
      <td><a class="calendar-event" href="/euro-area/inflation-rate">欧元区通胀率同比</a> <span class="calendar-reference">NOV</span></td>
      <td><span id="actual">2.3%</span></td>
      <td><span id="previous">2.0%</span></td>
      <td><span id="consensus">2.3%</span></td>
      <td><span id="forecast">2.2%</span></td>
    </tr>
    <tr data-url="/united-states/core-pce-price-index-mom" data-id="398405" data-country="united states" data-category="core pce price index mom" data-event="core pce price index mom" data-symbol="USACPPIM">
      <td class=" 2026-12-23"><span class="event-10 calendar-date-3">01:30 PM</span></td>
      <td><table><tbody><tr><td>US</td></tr></tbody></table></td>
      <td><a class="calendar-event" href="/united-states/core-pce-price-index-mom">核心个人消费支出价格指数（环比）</a> <span class="calendar-reference">NOV</span></td>
      <td><span id="actual"></span></td>
      <td><span id="previous">0.3%</span></td>
      <td><span id="consensus">0.2%</span></td>
      <td><span id="forecast">0.3%</span></td>
    </tr>
    <tr data-url="/united-states/fomc-minutes" data-id="390613" data-country="united states" data-category="interest rate" data-event="fomc minutes" data-symbol="USAFOMC">
      <td class=" 2026-12-23"><span class="event-30 calendar-date-3">07:00 PM</span></td>
      <td><table><tbody><tr><td>US</td></tr></tbody></table></td>
      <td><a class="calendar-event" href="/united-states/fomc-minutes">联邦公开市场委员会会议纪要</a></td>
      <td><span id="actual"></span></td>
      <td><span id="previous"></span></td>
      <td><span id="consensus"></span></td>
      <td><span id="forecast"></span></td>
    </tr>
    <tr data-url="/united-states/redbook-index" data-id="397607" data-country="united states" data-category="redbook index" data-event="redbook yoy" data-symbol="UNITEDSTAREDIND">
      <td class=" 2026-12-22"><span class="event-26 calendar-date-1">01:55 PM</span></td>
      <td><table><tbody><tr><td>US</td></tr></tbody></table></td>
      <td><a class="calendar-event" href="/united-states/redbook-index">红皮书同比</a> <span class="calendar-reference">DEC/19</span></td>
      <td><span id="actual">11.6%</span></td>
      <td><span id="previous">9.8%</span></td>
      <td><span id="consensus"></span></td>
      <td><span id="forecast"></span></td>
    </tr>
  </tbody>
</table>
"""


def test_parse_te_table_html_filters_nested_us_and_extracts_prev_rev():
    from app.risk_company.data_providers.adapters.us_macro_calendar import (
        extract_prev_rev,
        parse_te_table_html,
    )

    assert extract_prev_rev("先前修订自 103.3") == "103.3"
    assert extract_prev_rev("Revised from -0.4%") == "-0.4%"
    assert extract_prev_rev("先前修订自 218K") == "218K"
    assert extract_prev_rev("") == ""

    rows = parse_te_table_html(SAMPLE_TE_TABLE_HTML, source_tz_offset_min=0)
    # Must keep ONLY the 4 US data-id rows (ignore Euro Area & nested flag inner <tr>)
    assert len(rows) == 4
    by_id = {r["data_id"]: r for r in rows}
    assert set(by_id.keys()) == {"418461", "398405", "390613", "397607"}

    cb = by_id["418461"]
    assert cb["date"] == "2026-12-22"
    assert cb["time_utc"] == "2026-12-22T15:00:00Z"
    assert cb["time_et"] == "2026-12-22 10:00 ET"
    assert cb["imp"] == "medium"
    assert cb["title_en"] == "CB Consumer Confidence"
    assert cb["title_zh"] == "世界大型企业联合会消费者信心指数"
    assert cb["period"] == "DEC"
    assert cb["actual"] == "92.2"
    assert cb["prev"] == "102.4"
    assert cb["prevRev"] == "103.3"
    assert cb["consensus"] == "101.6"
    assert cb["forecast"] == "103.7"

    pce = by_id["398405"]
    assert pce["imp"] == "high"
    assert pce["date"] == "2026-12-23"
    assert pce["time_utc"] == "2026-12-23T13:30:00Z"
    assert pce["time_et"] == "2026-12-23 08:30 ET"
    assert pce["actual"] == ""
    assert pce["consensus"] == "0.2%"

    fomc = by_id["390613"]
    assert fomc["imp"] == "high"
    assert fomc["time_utc"] == "2026-12-23T19:00:00Z"
    assert fomc["time_et"] == "2026-12-23 14:00 ET"

    redbook = by_id["397607"]
    assert redbook["imp"] == "low"


def test_timezone_normalization_and_official_window_check():
    from app.risk_company.data_providers.adapters.us_macro_calendar import normalize_event_timestamp

    # 1. TZ=UTC in winter (EST = UTC-5): 01:30 PM UTC -> 08:30 ET
    res_utc = normalize_event_timestamp("2026-12-23", "01:30 PM", source_tz_offset_min=0, event_en="core pce price index mom")
    assert res_utc["date"] == "2026-12-23"
    assert res_utc["time_utc"] == "2026-12-23T13:30:00Z"
    assert res_utc["time_et"] == "2026-12-23 08:30 ET"
    assert res_utc["clock_warning"] is None

    # 2. TZ=Asia/Shanghai (+480 min): 11:00 PM CST on 2026-12-22 -> 15:00Z = 10:00 ET
    res_cst = normalize_event_timestamp("2026-12-22", "11:00 PM", source_tz_offset_min=480, event_en="cb consumer confidence")
    assert res_cst["date"] == "2026-12-22"
    assert res_cst["time_utc"] == "2026-12-22T15:00:00Z"
    assert res_cst["time_et"] == "2026-12-22 10:00 ET"
    assert res_cst["clock_warning"] is None

    # 3. Cross-midnight CST (+480 min): 12:30 AM CST on 2026-12-22 -> 2026-12-21T16:30:00Z = 2026-12-21 11:30 ET
    res_mid = normalize_event_timestamp("2026-12-22", "12:30 AM", source_tz_offset_min=480, event_en="3-month bill auction")
    assert res_mid["date"] == "2026-12-21"
    assert res_mid["time_utc"] == "2026-12-21T16:30:00Z"
    assert res_mid["time_et"] == "2026-12-21 11:30 ET"

    # 4. Summer EDT (UTC-4): 12:30 PM UTC on 2026-07-15 -> 08:30 ET
    res_edt = normalize_event_timestamp("2026-07-15", "12:30 PM", source_tz_offset_min=0, event_en="core inflation rate mom")
    assert res_edt["time_utc"] == "2026-07-15T12:30:00Z"
    assert res_edt["time_et"] == "2026-07-15 08:30 ET"
    assert res_edt["clock_warning"] is None

    # 5. Implausible clock drift warning for known 08:30 ET release arriving as 11:30 ET
    res_drift = normalize_event_timestamp("2026-12-23", "04:30 PM", source_tz_offset_min=0, event_en="core pce price index mom")
    assert res_drift["clock_warning"] is not None
    assert "08:30" in res_drift["clock_warning"]


def test_surprise_calculation_direction_and_prev_revision():
    from app.risk_company.data_providers.adapters.us_macro_calendar import compute_event_surprise

    # 1. CB Consumer Confidence big miss + downward prior revision
    s_cb = compute_event_surprise(
        event_en="cb consumer confidence",
        actual="92.2",
        consensus="101.6",
        prev="102.4",
        prev_rev="103.3",
    )
    assert s_cb["has_actual"] is True
    assert s_cb["surprise_delta"] == pytest.approx(-9.4, abs=1e-4)
    assert s_cb["significant"] is True
    assert s_cb["market_bias"] == "dovish_or_growth_miss"
    assert s_cb["prev_revision_delta"] == pytest.approx(-0.9, abs=1e-4)
    assert "下修" in s_cb["prev_revision_note"]

    # 2. Hot Core CPI MoM -> hawkish inflation shock
    s_cpi = compute_event_surprise(
        event_en="core inflation rate mom",
        actual="0.4%",
        consensus="0.2%",
        prev="0.2%",
        prev_rev="",
    )
    assert s_cpi["surprise_delta"] == pytest.approx(0.2, abs=1e-4)
    assert s_cpi["significant"] is True
    assert s_cpi["market_bias"] == "hawkish_inflation_hot"

    # 3. Initial Jobless Claims spike -> labor cooling (higher claims = weaker labor)
    s_claims = compute_event_surprise(
        event_en="initial jobless claims",
        actual="245K",
        consensus="220K",
        prev="218K",
        prev_rev="215K",
    )
    assert s_claims["surprise_delta"] == pytest.approx(25.0, abs=1e-4)
    assert s_claims["significant"] is True
    assert s_claims["market_bias"] == "labor_cooling"
    assert s_claims["prev_revision_delta"] == pytest.approx(3.0, abs=1e-4)


def test_fred_official_crosscheck_conflict_arbitration(tmp_path):
    from app.risk_company.data_providers.adapters.us_macro_calendar import crosscheck_events_with_fred

    raw_dir = tmp_path / "daily_brief_workdir" / "data" / "daily_brief"
    raw_dir.mkdir(parents=True, exist_ok=True)
    # Official FRED UNRATE latest = 4.2%
    (raw_dir / "fred_UNRATE.txt").write_text(
        "observation_date,UNRATE\n2026-10-01,4.1\n2026-11-01,4.2\n",
        encoding="utf-8",
    )
    # Official FRED ICSA latest = 218000 (218K)
    (raw_dir / "fred_ICSA.txt").write_text(
        "observation_date,ICSA\n2026-12-05,220000\n2026-12-12,218000\n",
        encoding="utf-8",
    )

    events = [
        {
            "data_id": "101",
            "date": "2026-12-04",
            "title_en": "Unemployment Rate",
            "title_zh": "失业率",
            "actual": "4.5%",
            "prev": "4.1%",
        },
        {
            "data_id": "102",
            "date": "2026-12-17",
            "title_en": "Initial Jobless Claims",
            "title_zh": "初请失业金人数",
            "actual": "218K",
            "prev": "220K",
        },
    ]

    checked = crosscheck_events_with_fred(events, fred_raw_dir=raw_dir)
    unrate_chk = next(c for c in checked if c["data_id"] == "101")
    assert unrate_chk["conflict"] is True
    assert unrate_chk["fred_series"] == "UNRATE"
    assert unrate_chk["fred_value"] == pytest.approx(4.2, abs=1e-4)
    assert unrate_chk["te_value"] == pytest.approx(4.5, abs=1e-4)
    assert unrate_chk["authoritative"] == "FRED_OFFICIAL"
    assert "[CONFLICT]" in unrate_chk["note"]

    icsa_chk = next(c for c in checked if c["data_id"] == "102")
    assert icsa_chk["conflict"] is False
    assert icsa_chk["fred_series"] == "ICSA"


def test_ingest_writes_15col_tsv_merges_calendar_tool_and_is_idempotent(tmp_path):
    from app.risk_company.data_providers.adapters.us_macro_calendar import (
        UsMacroCalendarAdapter,
        parse_te_table_html,
    )

    feeds = tmp_path / "feeds"
    feeds.mkdir(parents=True, exist_ok=True)
    rows = parse_te_table_html(SAMPLE_TE_TABLE_HTML, source_tz_offset_min=0)

    adapter = UsMacroCalendarAdapter(feeds_dir=feeds)
    res1 = adapter.ingest_te_rows(
        rows=rows,
        slot="post_close",
        fetched_at_utc=datetime(2026, 12, 22, 22, 5, 0, tzinfo=timezone.utc),
    )
    assert res1["ok"] is True
    assert res1["us_rows_ingested"] == 4
    assert res1["released_count"] >= 1
    assert res1["calendar_tool_ok"] is True

    # Verify 15-column TSV created cleanly for calendar_tool.py
    tsv_path = Path(res1["tsv_path"])
    assert tsv_path.exists()
    with tsv_path.open("r", encoding="utf-8") as fh:
        data_lines = [ln for ln in fh if ln.strip() and not ln.startswith("#")]
    reader = list(csv.DictReader(data_lines, delimiter="\t"))
    assert len(reader) == 4
    assert list(reader[0].keys()) == [
        "date", "time_utc", "imp", "title_en", "title_zh", "symbol",
        "unit", "actual", "prev", "prevRev", "consensus", "forecast",
        "period", "url", "source",
    ]
    cb_tsv = next(r for r in reader if r["title_en"] == "CB Consumer Confidence")
    assert cb_tsv["actual"] == "92.2"
    assert cb_tsv["prevRev"] == "103.3"
    assert cb_tsv["consensus"] == "101.6"

    # Verify calendar_tool.py produced master TSV & digest Markdown
    master_tsv = feeds / "daily_brief_workdir" / "data" / "daily_brief" / "us_calendar_master.tsv"
    digest_md = feeds / "daily_brief_workdir" / "data" / "daily_brief" / "calendar_digest.md"
    assert master_tsv.exists()
    assert digest_md.exists()
    assert "CB Consumer Confidence" in master_tsv.read_text(encoding="utf-8")

    # Idempotent re-ingest must report 0 newly released events
    res2 = adapter.ingest_te_rows(
        rows=rows,
        slot="post_close",
        fetched_at_utc=datetime(2026, 12, 22, 22, 10, 0, tzinfo=timezone.utc),
    )
    assert res2["ok"] is True
    assert res2["newly_released_count"] == 0


def test_api_ingest_fail_closed_silent_mcp23_secretary_and_sentinel(tmp_path, monkeypatch):
    from app.risk_company.data_providers.adapters.intraday_sentinel import IntradaySentinelAdapter
    from app.risk_company.data_providers.adapters.us_macro_calendar import (
        UsMacroCalendarAdapter,
        parse_te_table_html,
    )

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)

    db_path = tmp_path / "test_cal.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    monkeypatch.setattr(settings, "ingest_token", "te-secret-token-2026")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)

    # Ensure IM push is NEVER called during TE calendar ingest (user explicitly opted out of P1 IM alerts)
    im_calls = []
    monkeypatch.setattr(
        "app.risk_company.agents.secretary.dispatch_event_notification",
        lambda *a, **kw: im_calls.append((a, kw)) or {},
    )

    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))
    client = TestClient(fastapi_app)

    rows = parse_te_table_html(SAMPLE_TE_TABLE_HTML, source_tz_offset_min=0)
    payload = {
        "slot": "post_close",
        "fetched_at_utc": "2026-12-22T22:05:00Z",
        "source_url": "https://zh.tradingeconomics.com/calendar",
        "status": "ok",
        "rows": rows,
    }

    try:
        # 1. Fail-closed auth check (no token / wrong token -> 401)
        r_no = client.post("/api/v1/risk/calendar/ingest-te", json=payload)
        assert r_no.status_code == 401
        r_bad = client.post(
            "/api/v1/risk/calendar/ingest-te",
            json=payload,
            headers={"X-Ingest-Token": "wrong"},
        )
        assert r_bad.status_code == 401

        # 2. Valid ingest succeeds silently with ZERO IM push calls
        r_ok = client.post(
            "/api/v1/risk/calendar/ingest-te",
            json=payload,
            headers={"X-Ingest-Token": "te-secret-token-2026"},
        )
        assert r_ok.status_code == 200
        body = r_ok.json()
        assert body["ok"] is True
        assert body["us_rows_ingested"] == 4
        assert body["silent_mode"] is True
        assert len(im_calls) == 0

        # 3. MCP #23 risk_get_us_macro_calendar listed & callable across scopes
        auth_hdr = {"X-Ingest-Token": "te-secret-token-2026"}
        r_list = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
            headers=auth_hdr,
        )
        assert r_list.status_code == 200
        tool_names = [t["name"] for t in r_list.json()["result"]["tools"]]
        assert "risk_get_us_macro_calendar" in tool_names
        assert len(tool_names) >= 23

        def _mcp(args):
            resp = client.post(
                "/mcp",
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "risk_get_us_macro_calendar", "arguments": args},
                },
                headers=auth_hdr,
            )
            assert resp.status_code == 200
            return json.loads(resp.json()["result"]["content"][0]["text"])

        today_view = _mcp({"scope": "today", "importance": "medium", "as_of_date": "2026-12-22"})
        assert today_view["ok"] is True
        assert len(today_view["events"]) == 1  # CB Consumer Confidence (Redbook is low)
        assert today_view["events"][0]["title_en"] == "CB Consumer Confidence"
        assert today_view["events"][0]["surprise_delta"] == pytest.approx(-9.4, abs=1e-4)

        upcoming_view = _mcp({"scope": "upcoming_10d", "importance": "high", "as_of_date": "2026-12-22"})
        assert upcoming_view["ok"] is True
        upcoming_titles = {e["title_en"] for e in upcoming_view["events"]}
        assert "Core PCE Price Index MoM" in upcoming_titles
        assert "FOMC Minutes" in upcoming_titles

        surprises_view = _mcp({"scope": "surprises", "importance": "medium", "as_of_date": "2026-12-22"})
        assert len(surprises_view["events"]) >= 1
        assert surprises_view["events"][0]["significant"] is True

        # 4. Secretary pre_market & post_close briefings incorporate US macro calendar cleanly
        with SessionLocal() as db:
            pre_b = build_executive_briefing(db, edition="pre_market", feeds_dir=feeds)
            assert "us_macro_calendar_snapshot" in pre_b
            assert "美国核心经济数据" in pre_b["summary_markdown"]

            post_b = build_executive_briefing(db, edition="post_close", feeds_dir=feeds)
            assert "us_macro_calendar_snapshot" in post_b
            assert "CB Consumer Confidence" in post_b["summary_markdown"] or "消费者信心" in post_b["summary_markdown"]

        # 5. Blocked/captcha fallback cleanly marks TE_MANUAL_CHECK without error
        r_blk = client.post(
            "/api/v1/risk/calendar/ingest-te",
            json={
                "slot": "pre_market",
                "fetched_at_utc": "2026-12-23T13:00:00Z",
                "status": "blocked_or_captcha",
                "error": "CloudFront 403 / captcha detected",
                "rows": [],
            },
            headers={"X-Ingest-Token": "te-secret-token-2026"},
        )
        assert r_blk.status_code == 200
        blk_body = r_blk.json()
        assert blk_body["status"] == "TE_MANUAL_CHECK"
        assert blk_body["fallback_used"] is True
        assert len(im_calls) == 0

        # 6. IntradaySentinel macro-window helper finds ±30m matching US release context
        adapter = UsMacroCalendarAdapter(feeds_dir=feeds)
        ctx = adapter.find_nearby_macro_events(
            now_utc=datetime(2026, 12, 22, 15, 10, 0, tzinfo=timezone.utc),
            window_minutes=30,
        )
        assert len(ctx) >= 1
        assert ctx[0]["title_en"] == "CB Consumer Confidence"
    finally:
        fastapi_app.dependency_overrides.clear()
