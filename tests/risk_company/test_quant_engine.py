"""Tests for Department 1 deterministic quant calculator and 3-asset veto rules."""
from datetime import date, timedelta
import pandas as pd
import pytest

from app.risk_company.data_providers.schemas import (
    AssetClass,
    AssetMetadata,
    FeedEvent,
    HorizonTag,
    MarketDataBundle,
)
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules


def test_hand_checked_drawdown_var_and_etf_premium(tmp_path):
    # Deterministic 25-day series with known drawdown (100 -> 120 -> 90 -> 96 => MDD = (120-90)/120 = 25.0%)
    closes = [100, 105, 110, 120, 115, 108, 102, 96, 90, 92, 94, 95, 96, 97, 98, 99, 100, 101, 102, 103, 104, 105, 106, 107, 108]
    rows = []
    for i, c in enumerate(closes):
        rows.append(
            {
                "date": (date(2026, 10, 1) + timedelta(days=i)).isoformat(),
                "open": float(c),
                "high": float(c) * 1.01,
                "low": float(c) * 0.99,
                "close": float(c),
                "adj_close": float(c),
                "volume": 1_000_000.0,
                "nav": float(c) / 1.04 if i == len(closes) - 1 else float(c),
            }
        )
    bundle = MarketDataBundle(
        symbol="TESTETF",
        asset_class=AssetClass.ETF,
        bars=pd.DataFrame(rows),
        metadata=AssetMetadata(symbol="TESTETF", asset_class=AssetClass.ETF, name="Test ETF"),
        is_stale=False,
    )
    snap = compute_quant_snapshot(bundle, UserFeedDataProvider(tmp_path), HorizonTag.ALLOCATION, as_of_date=date(2026, 10, 30))
    assert snap.metrics["Q-GEN-MDD"].value == pytest.approx(25.0, abs=0.05)
    assert snap.metrics["Q-ETF-PREM"].value == pytest.approx(4.0, abs=0.05)

    res = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)
    assert res.forced_high_red is True
    assert any("溢价" in t.message for t in res.red_vetoes)


def test_short_history_and_missing_optional_fields_never_crash(tmp_path):
    bars = pd.DataFrame(
        [
            {
                "date": (date(2026, 10, 1) + timedelta(days=i)).isoformat(),
                "open": 100 + i * 0.2,
                "high": 101 + i * 0.2,
                "low": 99 + i * 0.2,
                "close": 100.5 + i * 0.2,
                "adj_close": 100.5 + i * 0.2,
                "volume": 1_000_000,
            }
            for i in range(45)
        ]
    )
    bundle = MarketDataBundle(
        symbol="NEWIPO",
        asset_class=AssetClass.STOCK,
        bars=bars,
        metadata=AssetMetadata(symbol="NEWIPO", asset_class=AssetClass.STOCK, name="New IPO"),
        is_stale=False,
    )
    provider = UserFeedDataProvider(tmp_path)
    snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 11, 15))
    assert snap.metrics["Q-GEN-VOL250"].status.value == "SHORT_HISTORY"
    assert snap.metrics["Q-GEN-SPREAD"].status.value == "UNAVAILABLE_DEGRADED"
    assert snap.metrics["Q-GEN-SPREAD"].value is not None
    assert snap.metrics["Q-STK-BETA-S"].status.value == "UNAVAILABLE_DEGRADED"


def test_leveraged_pm_etf_and_troubled_stock_veto(tmp_path):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)

    ugl_bundle = provider.load_bundle("UGL", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    ugl_snap = compute_quant_snapshot(ugl_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    ugl_rules = evaluate_rules(ugl_snap, ugl_bundle, HorizonTag.ALLOCATION)
    assert ugl_rules.forced_high_red is True
    assert any("杠杆" in v.message for v in ugl_rules.red_vetoes)

    # In SWING mode, UGL is NOT automatically banned by the allocation-only leverage veto
    ugl_swing_rules = evaluate_rules(ugl_snap, ugl_bundle, HorizonTag.SWING)
    assert not any("禁止按[配置]持有" in v.message for v in ugl_swing_rules.red_vetoes)

    red_bundle = provider.load_bundle("REDFLAG", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    red_snap = compute_quant_snapshot(red_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    red_rules = evaluate_rules(red_snap, red_bundle, HorizonTag.ALLOCATION)
    assert red_rules.forced_high_red is True
    assert len(red_rules.red_vetoes) >= 2


def test_swing_earnings_and_macro_window_alerts(tmp_path):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)

    aapl_bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    aapl_bundle.metadata.next_earnings_date = date(2026, 12, 4)  # 2 XNYS sessions ahead
    snap = compute_quant_snapshot(aapl_bundle, provider, HorizonTag.SWING, as_of_date=date(2026, 12, 2))
    assert snap.metrics["Q-STK-EARN-DAYS"].value == 2
    res = evaluate_rules(snap, aapl_bundle, HorizonTag.SWING)
    assert res.forced_high_red is True

    # GLD swing macro window (CPI on 2026-12-04 -> within 3 trading days)
    gld_bundle = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    gld_bundle.macro_events = [
        FeedEvent(doc_id="DOC-CPI-NOW", date=date(2026, 12, 4), title="US CPI Release", event_type="MACRO", impact_level="HIGH")
    ]
    gld_snap = compute_quant_snapshot(gld_bundle, provider, HorizonTag.SWING, as_of_date=date(2026, 12, 2))
    gld_res = evaluate_rules(gld_snap, gld_bundle, HorizonTag.SWING)
    assert gld_res.forced_high_red is True
    assert any("宏观窗口" in v.message for v in gld_res.red_vetoes)


def test_empty_bars_and_zero_nan_prices_are_safe_and_vetoed(tmp_path):
    provider = UserFeedDataProvider(tmp_path)
    # 1. Completely empty bars -> must force HIGH_RED veto (never LOW_GREEN!)
    empty_bundle = MarketDataBundle(
        symbol="NODATA",
        asset_class=AssetClass.STOCK,
        bars=pd.DataFrame(),
        metadata=AssetMetadata(symbol="NODATA", asset_class=AssetClass.STOCK, name="Missing"),
        is_stale=True,
    )
    snap_empty = compute_quant_snapshot(empty_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    rules_empty = evaluate_rules(snap_empty, empty_bundle, HorizonTag.ALLOCATION)
    assert rules_empty.forced_high_red is True
    assert rules_empty.radar_status == "HIGH_RED"

    # 2. Bars containing zero prices & trailing NaN must not throw LinAlgError or produce NaN JSON
    import math
    rows = [
        {"date": (date(2026, 10, 1) + timedelta(days=i)).isoformat(), "open": 10.0, "high": 10.5, "low": 9.5, "close": (0.0 if i == 5 else (float("nan") if i == 24 else 10.0 + i * 0.1)), "adj_close": (0.0 if i == 5 else (float("nan") if i == 24 else 10.0 + i * 0.1)), "volume": 100_000.0}
        for i in range(25)
    ]
    dirty_bundle = MarketDataBundle(
        symbol="DIRTY",
        asset_class=AssetClass.STOCK,
        bars=pd.DataFrame(rows),
        metadata=AssetMetadata(symbol="DIRTY", asset_class=AssetClass.STOCK, name="Dirty"),
        is_stale=False,
    )
    snap_dirty = compute_quant_snapshot(dirty_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 10, 30))
    for m in snap_dirty.metrics.values():
        if m.value is not None:
            assert math.isfinite(m.value)


def test_pm_silver_vol_ratio_and_etf_swing_double_mismatch_rules(tmp_path):
    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    # Create hyper-volatile silver ETF (>2.5x GLD vol20)
    gld = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    hyper = gld.bars.copy()
    hyper["close"] = hyper["close"] * (1.0 + 0.045 * ((hyper.index % 2) * 2 - 1))
    hyper["adj_close"] = hyper["close"]
    hyper_bundle = MarketDataBundle(
        symbol="HYPERSLV",
        asset_class=AssetClass.PM_ETF,
        bars=hyper,
        metadata=AssetMetadata(symbol="HYPERSLV", asset_class=AssetClass.PM_ETF, structure_type="PHYSICAL"),
        reference_series=gld.reference_series,
        is_stale=False,
    )
    snap_h = compute_quant_snapshot(hyper_bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
    assert snap_h.metrics["Q-PM-VOL-RATIO-GLD"].value > 2.5
    res_h = evaluate_rules(snap_h, hyper_bundle, HorizonTag.ALLOCATION)
    assert any(a.rule_id == "R-PM-VOL-RATIO" for a in res_h.yellow_alerts)

    # ETF SWING double mismatch: premium & bid-ask spread both >= 2x 20D median
    etf_rows = []
    for i in range(25):
        px = 100.0
        nav = 99.8 if i < 24 else 98.0  # prem 0.2% -> 2.04%
        spread = 0.04 if i < 24 else 0.12  # spread 0.04% -> 0.12%
        etf_rows.append({"date": (date(2026, 11, 1) + timedelta(days=i)).isoformat(), "open": px, "high": px + 0.5, "low": px - 0.5, "close": px, "adj_close": px, "volume": 1_000_000.0, "nav": nav, "bid": px - spread / 2, "ask": px + spread / 2})
    etf_bundle = MarketDataBundle(
        symbol="MISMATCH",
        asset_class=AssetClass.ETF,
        bars=pd.DataFrame(etf_rows),
        metadata=AssetMetadata(symbol="MISMATCH", asset_class=AssetClass.ETF),
        is_stale=False,
    )
    snap_e = compute_quant_snapshot(etf_bundle, provider, HorizonTag.SWING, as_of_date=date(2026, 11, 30))
    res_e = evaluate_rules(snap_e, etf_bundle, HorizonTag.SWING)
    assert any(a.rule_id == "R-ETF-SWING-LIQ-MISMATCH" for a in res_e.yellow_alerts)


def test_portfolio_exposure_correlation_triggers_concentration_alert(tmp_path):
    from app.risk_company.quant.calculator import compute_portfolio_exposure

    ensure_seed_samples(tmp_path)
    provider = UserFeedDataProvider(tmp_path)
    # Use two nearly identical synthetic price series to guarantee corr >= 0.80
    rows_a = []
    rows_b = []
    for i in range(70):
        d = (date(2026, 9, 1) + timedelta(days=i)).isoformat()
        px_a = 100.0 + (i % 7) * 1.5 + i * 0.2
        px_b = 50.0 + (i % 7) * 0.75 + i * 0.1 + (0.02 if i % 2 == 0 else -0.02)
        rows_a.append({"date": d, "open": px_a, "high": px_a, "low": px_a, "close": px_a, "adj_close": px_a, "volume": 1_000_000})
        rows_b.append({"date": d, "open": px_b, "high": px_b, "low": px_b, "close": px_b, "adj_close": px_b, "volume": 1_000_000})

    bundle_b = MarketDataBundle(
        symbol="SILV2",
        asset_class=AssetClass.PM_ETF,
        bars=pd.DataFrame(rows_b),
        metadata=AssetMetadata(symbol="SILV2", asset_class=AssetClass.PM_ETF),
        is_stale=False,
    )
    # Persist holding GOLD1 bars so provider can read it
    (tmp_path / "bars" / "GOLD1.csv").write_text(pd.DataFrame(rows_a).to_csv(index=False), encoding="utf-8")

    exposure = compute_portfolio_exposure(
        bundle=bundle_b,
        holdings=[{"symbol": "GOLD1", "asset_class": "PM_ETF", "is_holding": True, "target_weight": 20.0}],
        provider=provider,
    )
    assert exposure["max_holding_corr"] >= 0.80
    assert exposure["most_correlated_symbol"] == "GOLD1"
    assert exposure["same_asset_class_count"] == 1

    snap = compute_quant_snapshot(
        bundle_b,
        provider,
        HorizonTag.ALLOCATION,
        as_of_date=date(2026, 11, 9),
        portfolio_holdings=[{"symbol": "GOLD1", "asset_class": "PM_ETF", "is_holding": True}],
    )
    assert snap.metrics["Q-PORT-MAX-CORR"].value >= 0.80
    assert snap.metrics["Q-PORT-SAME-CLASS-CNT"].value == 1.0
    rules_res = evaluate_rules(snap, bundle_b, HorizonTag.ALLOCATION)
    assert any(a.rule_id == "PORTFOLIO_CONCENTRATION_RISK" for a in rules_res.yellow_alerts)
