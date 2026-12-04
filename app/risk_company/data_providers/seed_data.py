"""Deterministic offline seed sample generator covering STOCK, ETF, and PM_ETF scenarios."""
import json
from datetime import date
from pathlib import Path
from typing import List, Optional

import numpy as np
import pandas as pd

from app.risk_company.data_providers.provider import get_xnys_calendar


def _generate_gbm_bars(
    dates: List[date],
    start_price: float,
    drift_daily: float,
    vol_daily: float,
    volume_base: float,
    rng: np.random.Generator,
    nav_premium_end: Optional[float] = None,
    include_bid_ask: bool = True,
    crash_last_days: int = 0,
    shock_series: Optional[np.ndarray] = None,
) -> pd.DataFrame:
    n = len(dates)
    shocks = shock_series if shock_series is not None else rng.normal(0.0, 1.0, size=n)
    rets = drift_daily + vol_daily * shocks
    if crash_last_days > 0:
        rets[-crash_last_days:] = -0.032

    closes = start_price * np.cumprod(1.0 + rets)
    opens = closes / (1.0 + rng.normal(0.0, vol_daily * 0.35, size=n))
    spreads = np.abs(rng.normal(vol_daily * 0.9, vol_daily * 0.25, size=n)) + 0.002
    highs = np.maximum(opens, closes) * (1.0 + spreads * 0.6)
    lows = np.minimum(opens, closes) * (1.0 - spreads * 0.6)
    vols = np.maximum(10000.0, volume_base * np.exp(rng.normal(0.0, 0.25, size=n)))

    df = pd.DataFrame(
        {
            "date": [d.isoformat() for d in dates],
            "open": np.round(opens, 4),
            "high": np.round(highs, 4),
            "low": np.round(lows, 4),
            "close": np.round(closes, 4),
            "adj_close": np.round(closes, 4),
            "volume": np.round(vols, 0),
        }
    )

    if nav_premium_end is not None:
        prem = rng.normal(0.0005, 0.0015, size=n)
        prem[-3:] = nav_premium_end
        df["nav"] = np.round(closes / (1.0 + prem), 4)

    if include_bid_ask:
        half_ba = closes * 0.0004
        df["bid"] = np.round(closes - half_ba, 4)
        df["ask"] = np.round(closes + half_ba, 4)

    return df


def ensure_seed_samples(feeds_dir: str | Path, end_date: date = date(2026, 12, 2)) -> List[str]:
    """Create deterministic offline seed data if files do not yet exist."""
    root = Path(feeds_dir)
    for sub in ("bars", "reference", "factors", "metadata", "events"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    cal = get_xnys_calendar()
    sessions = cal.sessions_in_range(pd.Timestamp("2025-10-01"), pd.Timestamp(end_date))
    dates = [s.date() for s in sessions[-270:]]
    n = len(dates)
    rng = np.random.default_rng(20261202)

    market_shock = rng.normal(0.0, 1.0, size=n)
    gold_shock = -0.25 * market_shock + rng.normal(0.0, 0.95, size=n)
    size_shock = rng.normal(0.0, 0.7, size=n)
    value_shock = rng.normal(0.0, 0.65, size=n)

    specs = [
        ("SPY", 560.0, 0.0004, 0.009, 65_000_000, 0.0002, True, 0, market_shock),
        ("IWM", 220.0, 0.0003, 0.012, 30_000_000, 0.0003, True, 0, 0.85 * market_shock + 0.5 * size_shock),
        ("IWD", 185.0, 0.0003, 0.009, 4_000_000, 0.0002, True, 0, 0.9 * market_shock + 0.45 * value_shock),
        ("IWF", 390.0, 0.0005, 0.011, 3_500_000, 0.0002, True, 0, 0.95 * market_shock - 0.45 * value_shock),
        ("GLD", 245.0, 0.00045, 0.0095, 8_500_000, 0.0008, True, 0, gold_shock),
        ("SLV", 29.0, 0.0003, 0.017, 18_000_000, 0.0012, True, 0, 1.45 * gold_shock + 0.3 * rng.normal(0, 1, n)),
        ("UGL", 98.0, 0.0007, 0.019, 450_000, 0.0020, True, 0, 2.0 * gold_shock),
        ("AAPL", 230.0, 0.0005, 0.013, 45_000_000, None, True, 0, 1.1 * market_shock + 0.4 * rng.normal(0, 1, n)),
        ("REDFLAG", 42.0, -0.0012, 0.026, 1_800_000, None, False, 6, 1.3 * market_shock + rng.normal(0, 1, n)),
        ("HPREM", 34.0, 0.0002, 0.016, 120_000, 0.042, True, 0, 0.9 * market_shock + 0.6 * rng.normal(0, 1, n)),
    ]

    seeded: List[str] = []
    for sym, p0, drift, vol, vol_base, prem, ba, crash_n, shock in specs:
        bar_path = root / "bars" / f"{sym}.csv"
        if not bar_path.exists():
            df = _generate_gbm_bars(
                dates, p0, drift, vol, vol_base, rng,
                nav_premium_end=prem, include_bid_ask=ba,
                crash_last_days=crash_n, shock_series=shock,
            )
            df.to_csv(bar_path, index=False)
        seeded.append(sym)

    # Reference series
    xau_closes = 2650.0 * np.cumprod(1.0 + 0.00045 + 0.0095 * gold_shock)
    tips_vals = 1.85 + np.cumsum(-0.004 * gold_shock + rng.normal(0.0, 0.015, size=n))
    dxy_vals = 104.0 + np.cumsum(-0.08 * gold_shock + rng.normal(0.0, 0.25, size=n))
    vix_vals = np.clip(16.0 + np.cumsum(-0.6 * market_shock + rng.normal(0.0, 0.4, size=n)), 11.0, 48.0)

    for rname, arr in [("XAUUSD", xau_closes), ("DFII10", tips_vals), ("DTWEXBGS", dxy_vals), ("VIX", vix_vals)]:
        rpath = root / "reference" / f"{rname}.csv"
        if not rpath.exists():
            pd.DataFrame({"date": [d.isoformat() for d in dates], "value": np.round(arr, 4)}).to_csv(rpath, index=False)

    # Fama-French 3-factor sample
    ff_path = root / "factors" / "us_ff3.csv"
    if not ff_path.exists():
        pd.DataFrame(
            {
                "date": [d.isoformat() for d in dates],
                "mkt_rf": np.round(0.0004 + 0.009 * market_shock, 6),
                "smb": np.round(0.005 * size_shock, 6),
                "hml": np.round(0.005 * value_shock, 6),
                "rf": np.full(n, 0.00018),
            }
        ).to_csv(ff_path, index=False)

    # Metadata files
    metas = {
        "GLD": {
            "symbol": "GLD", "asset_class": "PM_ETF", "name": "SPDR Gold Shares", "sector": "Precious Metals",
            "benchmark_symbol": "XAUUSD", "spot_reference_symbol": "XAUUSD", "structure_type": "PHYSICAL",
            "expense_ratio": 0.004, "holdings_tonnes_change_20d": 12.4, "cot_net_long_pctile": 64.0,
        },
        "SLV": {
            "symbol": "SLV", "asset_class": "PM_ETF", "name": "iShares Silver Trust", "sector": "Precious Metals",
            "benchmark_symbol": "XAUUSD", "spot_reference_symbol": "XAUUSD", "structure_type": "PHYSICAL",
            "expense_ratio": 0.005, "holdings_tonnes_change_20d": -45.0, "cot_net_long_pctile": 78.0,
        },
        "UGL": {
            "symbol": "UGL", "asset_class": "PM_ETF", "name": "ProShares Ultra Gold (2x)", "sector": "Leveraged Metals",
            "benchmark_symbol": "GLD", "leverage_multiple": 2.0, "structure_type": "LEVERAGED",
            "expense_ratio": 0.0095,
        },
        "SPY": {
            "symbol": "SPY", "asset_class": "ETF", "name": "SPDR S&P 500 ETF Trust", "sector": "US Broad Equity",
            "benchmark_symbol": "SPY", "structure_type": "EQUITY_ETF", "expense_ratio": 0.0009,
            "cr10_pct": 34.5, "top_holdings": {"AAPL": 7.1, "MSFT": 6.6, "NVDA": 6.4, "AMZN": 3.8},
        },
        "AAPL": {
            "symbol": "AAPL", "asset_class": "STOCK", "name": "Apple Inc.", "sector": "Technology",
            "fcf_negative_2y": False, "debt_to_assets": 0.42, "audit_issue": False,
            "sec_probe_or_restatement": False, "late_filing": False, "insider_net_sell_usd": 1200000.0,
            "next_earnings_date": "2027-01-28",
        },
        "REDFLAG": {
            "symbol": "REDFLAG", "asset_class": "STOCK", "name": "Apex Leverage Corp (Risk Sample)", "sector": "Industrials",
            "fcf_negative_2y": True, "debt_to_assets": 0.86, "audit_issue": False,
            "sec_probe_or_restatement": True, "late_filing": True, "insider_net_sell_usd": 24500000.0,
            "next_earnings_date": "2026-12-07",
        },
        "HPREM": {
            "symbol": "HPREM", "asset_class": "ETF", "name": "Concentrated Niche Credit ETF (Risk Sample)", "sector": "High Yield / Thematic",
            "benchmark_symbol": "SPY", "structure_type": "SECTOR_ETF", "expense_ratio": 0.0085,
            "cr10_pct": 72.0, "top_holdings": {"AAPL": 12.0, "MSFT": 11.0, "NVDA": 10.0, "REDFLAG": 8.0},
            "constituents_earnings_within_5d_weight": 0.31,
        },
    }
    for sym, meta in metas.items():
        mpath = root / "metadata" / f"{sym}.json"
        if not mpath.exists():
            mpath.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # Events & macro calendar
    events_map = {
        "GLD": [
            {"doc_id": "DOC-GLD-001", "date": "2026-12-01", "title": "央行购金数据维持高位，实物黄金 ETF 连续净流入", "summary": "全球央行季度净购金维持历史均值上方，支撑中长线配置需求。", "source": "MacroDigest", "event_type": "NEWS", "impact_level": "MEDIUM"},
        ],
        "UGL": [
            {"doc_id": "DOC-UGL-001", "date": "2026-12-01", "title": "2x 杠杆黄金 ETF 存在日内再平衡与波动率损耗", "summary": "长期持有杠杆衍生品 ETF 在震荡行情中将持续偏离双倍现货回报。", "source": "ProductMemo", "event_type": "NEWS", "impact_level": "HIGH"},
        ],
        "AAPL": [
            {"doc_id": "DOC-AAPL-001", "date": "2026-12-01", "title": "服务业务现金流稳健，短期无重大监管立案风险", "summary": "自由现金流充裕，资本开支与回购节奏可控。", "source": "EquityBrief", "event_type": "NEWS", "impact_level": "LOW"},
        ],
        "REDFLAG": [
            {"doc_id": "DOC-RF-001", "date": "2026-11-30", "title": "公司提交 NT 10-K 延迟披露通知并披露 SEC 会计询问", "summary": "因收入确认审查推迟年报，连续两年自由现金流为负且大股东近期密集减持。", "source": "SEC Filing", "event_type": "FILING", "impact_level": "HIGH"},
        ],
        "HPREM": [
            {"doc_id": "DOC-HP-001", "date": "2026-12-01", "title": "场内溢价率扩大至 4.2%，底层高收益成分成交萎缩", "summary": "二级市场追高情绪推升溢价，但前十大持仓占比达 72% 且底层变现周期拉长。", "source": "ETFFlow", "event_type": "NEWS", "impact_level": "HIGH"},
        ],
    }
    for sym, evs in events_map.items():
        epath = root / "events" / f"{sym}.json"
        if not epath.exists():
            epath.write_text(json.dumps(evs, ensure_ascii=False, indent=2), encoding="utf-8")

    macro_path = root / "events" / "macro.json"
    if not macro_path.exists():
        macro_evs = [
            {"doc_id": "DOC-MACRO-001", "date": "2026-12-10", "title": "美国 11 月 CPI 通胀数据公布", "summary": "直接影响美债实际利率与美元短期方向，黄金与高估值科技股波动窗口。", "source": "MacroCalendar", "event_type": "MACRO", "impact_level": "HIGH"},
            {"doc_id": "DOC-MACRO-002", "date": "2026-12-16", "title": "美联储 FOMC 利率决议与点阵图", "summary": "议息决议窗口期可能引发利率预期重定价。", "source": "MacroCalendar", "event_type": "MACRO", "impact_level": "HIGH"},
        ]
        macro_path.write_text(json.dumps(macro_evs, ensure_ascii=False, indent=2), encoding="utf-8")

    return seeded
