"""Department 1 deterministic quantitative risk metrics calculator (zero LLM usage)."""
import math
from datetime import date
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from app.risk_company.data_providers.provider import (
    UserFeedDataProvider,
    count_xnys_sessions_between,
)
from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    MarketDataBundle,
)
from app.risk_company.quant.schemas import MetricStatus, QuantMetric, QuantSnapshot


def _clean_float(val: Optional[float], digits: int = 3) -> Optional[float]:
    if val is None or not math.isfinite(float(val)):
        return None
    return round(float(val), digits)


def _positive_series(series: pd.Series) -> pd.Series:
    s = pd.to_numeric(series, errors="coerce")
    return s.where(s > 0.0, np.nan)


def _finite_returns(series: pd.Series) -> pd.Series:
    r = _positive_series(series).pct_change()
    return r.replace([np.inf, -np.inf], np.nan)


def _ann_vol(rets: pd.Series, window: int) -> tuple[Optional[float], MetricStatus]:
    clean = rets.replace([np.inf, -np.inf], np.nan).dropna()
    if len(clean) < 5:
        return None, MetricStatus.SHORT_HISTORY
    if len(clean) < window:
        val = _clean_float(float(clean.std(ddof=1) * np.sqrt(252) * 100.0))
        return val, MetricStatus.SHORT_HISTORY
    val = _clean_float(float(clean.iloc[-window:].std(ddof=1) * np.sqrt(252) * 100.0))
    return val, MetricStatus.OK if val is not None else MetricStatus.UNAVAILABLE_DEGRADED


def _drawdown_stats(prices: pd.Series) -> tuple[Optional[float], Optional[float], Optional[int]]:
    clean = _positive_series(prices).dropna().astype(float)
    if len(clean) < 2:
        return None, None, None
    running_max = clean.cummax()
    dd = (running_max - clean) / running_max * 100.0
    mdd = _clean_float(float(dd.max()))
    cur_dd = _clean_float(float(dd.iloc[-1]))

    underwater = clean < running_max
    max_streak = 0
    cur_streak = 0
    for flag in underwater:
        if flag:
            cur_streak += 1
            if cur_streak > max_streak:
                max_streak = cur_streak
        else:
            cur_streak = 0
    return mdd, cur_dd, int(max_streak)


def _var_es(rets: pd.Series, alpha_pct: float) -> tuple[Optional[float], Optional[float]]:
    clean = rets.replace([np.inf, -np.inf], np.nan).dropna().to_numpy(dtype=float)
    if len(clean) < 10:
        return None, None
    q = float(np.percentile(clean, 100.0 - alpha_pct))
    var_val = max(0.0, -q * 100.0)
    tail = clean[clean <= q]
    es_val = max(0.0, -float(tail.mean()) * 100.0) if len(tail) > 0 else var_val
    return _clean_float(var_val), _clean_float(es_val)


def _corwin_schultz_spread_series(bars: pd.DataFrame) -> pd.Series:
    """Estimate daily effective bid-ask spread (%) series from daily high/low prices."""
    if not {"high", "low"}.issubset(bars.columns) or len(bars) < 5:
        return pd.Series(dtype=float)
    h = _positive_series(bars["high"]).to_numpy(dtype=float)
    l = _positive_series(bars["low"]).to_numpy(dtype=float)
    valid = np.isfinite(h) & np.isfinite(l) & (h >= l)
    denom = 3.0 - 2.0 * np.sqrt(2.0)
    vals = []
    for i in range(1, len(h)):
        if not (valid[i] and valid[i - 1]):
            continue
        b = (np.log(h[i] / l[i]) ** 2) + (np.log(h[i - 1] / l[i - 1]) ** 2)
        h2 = max(h[i], h[i - 1])
        l2 = min(l[i], l[i - 1])
        g = np.log(h2 / l2) ** 2
        alpha = (np.sqrt(2.0 * b) - np.sqrt(b)) / denom - np.sqrt(g / denom)
        s = 2.0 * (np.exp(alpha) - 1.0) / (1.0 + np.exp(alpha))
        if np.isfinite(s):
            vals.append(max(0.0, s * 100.0))
    return pd.Series(vals, dtype=float)


def _ols_factors(
    asset_df: pd.DataFrame,
    factors_df: Optional[pd.DataFrame],
    spy_df: Optional[pd.DataFrame],
) -> Dict[str, QuantMetric]:
    """Run FF3 OLS regression with finite-value sanitization and proxy/single-factor fallback."""
    metrics: Dict[str, QuantMetric] = {}
    adf = asset_df[["date", "ret"]].replace([np.inf, -np.inf], np.nan).dropna().copy()
    if len(adf) < 20:
        for mid, lbl in [
            ("Q-STK-BETA-M", "市场因子 β"),
            ("Q-STK-BETA-S", "规模因子 β (SMB)"),
            ("Q-STK-BETA-V", "价值因子 β (HML)"),
            ("Q-STK-IDIO-VOL", "特质残差年化波动率"),
        ]:
            metrics[mid] = QuantMetric(metric_id=mid, label=lbl, value=None, status=MetricStatus.SHORT_HISTORY)
        return metrics

    if factors_df is not None and not factors_df.empty and "mkt_rf" in factors_df.columns:
        clean_f = factors_df.replace([np.inf, -np.inf], np.nan).dropna()
        merged = adf.merge(clean_f, on="date", how="inner").replace([np.inf, -np.inf], np.nan).dropna()
        if len(merged) >= 20:
            rf = merged["rf"].to_numpy(dtype=float) if "rf" in merged.columns else 0.0
            y = merged["ret"].to_numpy(dtype=float) - rf
            cols = [c for c in ("mkt_rf", "smb", "hml") if c in merged.columns]
            X = np.column_stack([np.ones(len(merged))] + [merged[c].to_numpy(dtype=float) for c in cols])
            if np.all(np.isfinite(X)) and np.all(np.isfinite(y)):
                coef, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
                resid = y - X @ coef
                idio = _clean_float(float(np.std(resid, ddof=1) * np.sqrt(252) * 100.0))
                b_m = _clean_float(float(coef[1]))
                b_s = _clean_float(float(coef[cols.index("smb") + 1])) if "smb" in cols else None
                b_v = _clean_float(float(coef[cols.index("hml") + 1])) if "hml" in cols else None

                metrics["Q-STK-BETA-M"] = QuantMetric(metric_id="Q-STK-BETA-M", label="市场因子 β", value=b_m, status=MetricStatus.OK if b_m is not None else MetricStatus.UNAVAILABLE_DEGRADED)
                metrics["Q-STK-BETA-S"] = QuantMetric(metric_id="Q-STK-BETA-S", label="规模因子 β (SMB)", value=b_s, status=MetricStatus.OK if b_s is not None else MetricStatus.UNAVAILABLE_DEGRADED)
                metrics["Q-STK-BETA-V"] = QuantMetric(metric_id="Q-STK-BETA-V", label="价值因子 β (HML)", value=b_v, status=MetricStatus.OK if b_v is not None else MetricStatus.UNAVAILABLE_DEGRADED)
                metrics["Q-STK-IDIO-VOL"] = QuantMetric(metric_id="Q-STK-IDIO-VOL", label="特质残差年化波动率", value=idio, unit="%", status=MetricStatus.OK if idio is not None else MetricStatus.UNAVAILABLE_DEGRADED)
                return metrics

    if spy_df is not None and not spy_df.empty:
        s = spy_df[["date", "value"]].copy()
        s["spy_ret"] = _finite_returns(s["value"])
        merged = adf.merge(s[["date", "spy_ret"]].dropna(), on="date", how="inner")
        if len(merged) >= 20:
            y = merged["ret"].to_numpy(dtype=float)
            x = merged["spy_ret"].to_numpy(dtype=float)
            X = np.column_stack([np.ones(len(merged)), x])
            if np.all(np.isfinite(X)) and np.all(np.isfinite(y)):
                coef, _, _, _ = np.linalg.lstsq(X, y, rcond=None)
                resid = y - X @ coef
                idio = _clean_float(float(np.std(resid, ddof=1) * np.sqrt(252) * 100.0))
                b_m = _clean_float(float(coef[1]))
                metrics["Q-STK-BETA-M"] = QuantMetric(metric_id="Q-STK-BETA-M", label="市场因子 β (单因子降级)", value=b_m, status=MetricStatus.OK if b_m is not None else MetricStatus.UNAVAILABLE_DEGRADED)
                metrics["Q-STK-BETA-S"] = QuantMetric(metric_id="Q-STK-BETA-S", label="规模因子 β (SMB)", value=None, status=MetricStatus.UNAVAILABLE_DEGRADED, note="缺少规模因子序列")
                metrics["Q-STK-BETA-V"] = QuantMetric(metric_id="Q-STK-BETA-V", label="价值因子 β (HML)", value=None, status=MetricStatus.UNAVAILABLE_DEGRADED, note="缺少价值因子序列")
                metrics["Q-STK-IDIO-VOL"] = QuantMetric(metric_id="Q-STK-IDIO-VOL", label="特质残差年化波动率", value=idio, unit="%", status=MetricStatus.OK if idio is not None else MetricStatus.UNAVAILABLE_DEGRADED)
                return metrics

    for mid, lbl in [
        ("Q-STK-BETA-M", "市场因子 β"),
        ("Q-STK-BETA-S", "规模因子 β (SMB)"),
        ("Q-STK-BETA-V", "价值因子 β (HML)"),
        ("Q-STK-IDIO-VOL", "特质残差年化波动率"),
    ]:
        metrics[mid] = QuantMetric(metric_id=mid, label=lbl, value=None, status=MetricStatus.UNAVAILABLE_DEGRADED)
    return metrics


def _corr_and_beta(asset_df: pd.DataFrame, ref_df: Optional[pd.DataFrame], window: int = 60, is_diff: bool = False) -> tuple[Optional[float], Optional[float], Optional[float]]:
    if asset_df.empty or ref_df is None or ref_df.empty:
        return None, None, None
    r = ref_df[["date", "value"]].copy()
    r["value"] = pd.to_numeric(r["value"], errors="coerce")
    r["r_chg"] = r["value"].diff() if is_diff else _finite_returns(r["value"])
    merged = asset_df[["date", "ret"]].replace([np.inf, -np.inf], np.nan).dropna().merge(
        r[["date", "value", "r_chg"]].replace([np.inf, -np.inf], np.nan).dropna(), on="date", how="inner"
    )
    if len(merged) < 15:
        return None, None, None
    sub = merged.iloc[-window:] if len(merged) >= window else merged
    if sub["ret"].std() == 0 or sub["r_chg"].std() == 0:
        return 0.0, 0.0, _clean_float(float(sub["value"].iloc[-1] - sub["value"].iloc[0]), 4)
    corr = _clean_float(float(sub["ret"].corr(sub["r_chg"])))
    cov = float(np.cov(sub["ret"], sub["r_chg"])[0, 1])
    var_r = float(np.var(sub["r_chg"], ddof=1))
    beta = _clean_float(cov / var_r) if var_r > 0 else 0.0
    delta = _clean_float(float(sub["value"].iloc[-1] - sub["value"].iloc[0]), 4)
    return corr, beta, delta


def compute_portfolio_exposure(
    bundle: MarketDataBundle,
    holdings: Optional[List[Dict[str, Any]]],
    provider: UserFeedDataProvider,
    window: int = 60,
) -> Dict[str, Any]:
    """Compute rolling correlation exposure of bundle against existing portfolio holdings (0 Token)."""
    target_sym = bundle.symbol.upper()
    active_holdings = [
        h for h in (holdings or [])
        if h.get("is_holding", True) and str(h.get("symbol", "")).upper() and str(h.get("symbol", "")).upper() != target_sym
    ]
    same_asset_class_count = sum(
        1 for h in active_holdings if str(h.get("asset_class", "")).upper() == bundle.asset_class.value
    )
    if not active_holdings or bundle.bars is None or bundle.bars.empty or "close" not in bundle.bars.columns:
        return {
            "max_holding_corr": None,
            "most_correlated_symbol": None,
            "same_asset_class_count": same_asset_class_count,
        }

    bars = bundle.bars.copy()
    if "date" in bars.columns:
        bars["date"] = pd.to_datetime(bars["date"]).dt.date
    bars["close"] = _positive_series(bars["close"])
    bars = bars.dropna(subset=["close"]).reset_index(drop=True)
    if bars.empty:
        return {
            "max_holding_corr": None,
            "most_correlated_symbol": None,
            "same_asset_class_count": same_asset_class_count,
        }
    bars["adj_close"] = _positive_series(bars.get("adj_close", bars["close"])).fillna(bars["close"])
    bars["ret"] = _finite_returns(bars["adj_close"])

    best_corr: Optional[float] = None
    best_sym: Optional[str] = None
    for h in active_holdings:
        h_sym = str(h.get("symbol", "")).upper()
        try:
            ref_df = provider.load_reference_series(h_sym)
        except Exception:
            ref_df = pd.DataFrame()
        corr, _, _ = _corr_and_beta(bars, ref_df, window=window, is_diff=False)
        if corr is not None and (best_corr is None or corr > best_corr):
            best_corr = corr
            best_sym = h_sym

    return {
        "max_holding_corr": best_corr,
        "most_correlated_symbol": best_sym,
        "same_asset_class_count": same_asset_class_count,
    }


def compute_quant_snapshot(
    bundle: MarketDataBundle,
    provider: UserFeedDataProvider,
    horizon: HorizonTag,
    watchlist_holdings: Optional[Dict[str, Dict[str, float]]] = None,
    as_of_date: Optional[date] = None,
    portfolio_holdings: Optional[List[Dict[str, Any]]] = None,
) -> QuantSnapshot:
    """Compute all deterministic risk metrics for STOCK, ETF, or PM_ETF."""
    eff_date = as_of_date or bundle.expected_latest_session or date.today()
    bars = bundle.bars.copy() if bundle.bars is not None else pd.DataFrame()
    metrics: Dict[str, QuantMetric] = {}

    if not bars.empty and "close" in bars.columns:
        bars["close"] = _positive_series(bars["close"])
        bars = bars.dropna(subset=["close"]).reset_index(drop=True)

    if bars.empty:
        return QuantSnapshot(
            symbol=bundle.symbol,
            asset_class=bundle.asset_class,
            horizon=horizon,
            as_of_date=eff_date,
            last_bar_date=bundle.last_bar_date,
            sample_days=0,
            is_data_stale=True,
            metrics=metrics,
        )

    bars["adj_close"] = _positive_series(bars.get("adj_close", bars["close"])).fillna(bars["close"])
    bars["volume"] = pd.to_numeric(bars.get("volume", 0.0), errors="coerce").fillna(0.0).clip(lower=0.0)
    bars["ret"] = _finite_returns(bars["adj_close"])
    sample_days = len(bars)
    latest_close = _clean_float(float(bars["close"].iloc[-1]), 4)

    for w, mid, lbl in [
        (20, "Q-GEN-VOL20", "20日年化波动率"),
        (60, "Q-GEN-VOL60", "60日年化波动率"),
        (250, "Q-GEN-VOL250", "250日年化波动率"),
    ]:
        v, st = _ann_vol(bars["ret"], w)
        metrics[mid] = QuantMetric(metric_id=mid, label=lbl, value=v, unit="%", status=st)

    mdd, cur_dd, rec_days = _drawdown_stats(bars["adj_close"])
    metrics["Q-GEN-MDD"] = QuantMetric(metric_id="Q-GEN-MDD", label="历史最大回撤", value=mdd, unit="%", status=MetricStatus.OK if mdd is not None else MetricStatus.SHORT_HISTORY)
    metrics["Q-GEN-CURDD"] = QuantMetric(metric_id="Q-GEN-CURDD", label="当前回撤", value=cur_dd, unit="%", status=MetricStatus.OK if cur_dd is not None else MetricStatus.SHORT_HISTORY)
    metrics["Q-GEN-REC-DAYS"] = QuantMetric(metric_id="Q-GEN-REC-DAYS", label="最长回撤修复交易日", value=float(rec_days) if rec_days is not None else None, unit="日", status=MetricStatus.OK if rec_days is not None else MetricStatus.SHORT_HISTORY)

    var95, es95 = _var_es(bars["ret"], 95.0)
    var99, es99 = _var_es(bars["ret"], 99.0)
    metrics["Q-GEN-VAR95"] = QuantMetric(metric_id="Q-GEN-VAR95", label="95% 单日历史 VaR", value=var95, unit="%", status=MetricStatus.OK if var95 is not None else MetricStatus.SHORT_HISTORY)
    metrics["Q-GEN-ES95"] = QuantMetric(metric_id="Q-GEN-ES95", label="95% 尾部预期亏损 ES", value=es95, unit="%", status=MetricStatus.OK if es95 is not None else MetricStatus.SHORT_HISTORY)
    metrics["Q-GEN-VAR99"] = QuantMetric(metric_id="Q-GEN-VAR99", label="99% 单日历史 VaR", value=var99, unit="%", status=MetricStatus.OK if var99 is not None else MetricStatus.SHORT_HISTORY)
    metrics["Q-GEN-ES99"] = QuantMetric(metric_id="Q-GEN-ES99", label="99% 尾部预期亏损 ES", value=es99, unit="%", status=MetricStatus.OK if es99 is not None else MetricStatus.SHORT_HISTORY)

    if sample_days >= 20:
        win = min(60, sample_days)
        tail_px = bars["adj_close"].iloc[-win:].dropna()
        std60 = float(tail_px.std(ddof=1)) if len(tail_px) >= 2 else 0.0
        z60 = _clean_float((float(tail_px.iloc[-1]) - float(tail_px.mean())) / std60 if std60 > 0 else 0.0)
        metrics["Q-GEN-Z60"] = QuantMetric(
            metric_id="Q-GEN-Z60", label="60日均线偏离 Z-Score", value=z60,
            status=MetricStatus.OK if (sample_days >= 60 and z60 is not None) else MetricStatus.SHORT_HISTORY,
        )
    else:
        metrics["Q-GEN-Z60"] = QuantMetric(metric_id="Q-GEN-Z60", label="60日均线偏离 Z-Score", value=None, status=MetricStatus.SHORT_HISTORY)

    for w, mid, lbl in [
        (20, "Q-TECH-MA20-DEV", "20日均线偏离度"),
        (60, "Q-TECH-MA60-DEV", "60日均线偏离度"),
        (200, "Q-TECH-MA200-DEV", "200日均线偏离度"),
    ]:
        if sample_days >= w:
            ma_val = float(bars["adj_close"].iloc[-w:].mean())
            cur_px = float(bars["adj_close"].iloc[-1])
            dev = _clean_float(((cur_px / ma_val) - 1.0) * 100.0, 2) if ma_val > 0 else None
            metrics[mid] = QuantMetric(
                metric_id=mid,
                label=lbl,
                value=dev,
                unit="%",
                status=MetricStatus.OK if dev is not None else MetricStatus.UNAVAILABLE_DEGRADED,
            )
        else:
            metrics[mid] = QuantMetric(
                metric_id=mid,
                label=lbl,
                value=None,
                unit="%",
                status=MetricStatus.SHORT_HISTORY,
            )

    dollar_vol = (bars["close"] * bars["volume"]).replace([np.inf, -np.inf], np.nan).dropna()
    adv20 = _clean_float(float(dollar_vol.iloc[-min(20, len(dollar_vol)):].mean()), 2) if not dollar_vol.empty else None
    adv250 = _clean_float(float(dollar_vol.iloc[-min(250, len(dollar_vol)):].mean()), 2) if not dollar_vol.empty else None
    metrics["Q-GEN-ADV20"] = QuantMetric(metric_id="Q-GEN-ADV20", label="20日日均成交额", value=adv20, unit="USD", status=MetricStatus.OK if adv20 is not None else MetricStatus.UNAVAILABLE_DEGRADED)
    metrics["Q-GEN-ADV250"] = QuantMetric(
        metric_id="Q-GEN-ADV250", label="250日日均成交额", value=adv250, unit="USD",
        status=MetricStatus.OK if (sample_days >= 250 and adv250 is not None) else MetricStatus.SHORT_HISTORY,
    )

    dv_all = bars["close"] * bars["volume"]
    valid_dv = (dv_all > 0) & bars["ret"].notna()
    if valid_dv.sum() >= 5:
        amihud = _clean_float(float((bars.loc[valid_dv, "ret"].abs() / (dv_all[valid_dv] / 1e6)).iloc[-min(20, int(valid_dv.sum())):].mean()), 6)
        metrics["Q-GEN-AMIHUD"] = QuantMetric(metric_id="Q-GEN-AMIHUD", label="Amihud 非流动性冲击 (每百万美元)", value=amihud, status=MetricStatus.OK if amihud is not None else MetricStatus.UNAVAILABLE_DEGRADED)
    else:
        metrics["Q-GEN-AMIHUD"] = QuantMetric(metric_id="Q-GEN-AMIHUD", label="Amihud 非流动性冲击", value=None, status=MetricStatus.UNAVAILABLE_DEGRADED)

    spy_ref = bundle.reference_series.get("SPY")
    spy_corr, spy_beta, _ = _corr_and_beta(bars, spy_ref, window=60, is_diff=False)
    metrics["Q-GEN-SPY-BETA"] = QuantMetric(metric_id="Q-GEN-SPY-BETA", label="对 SPY 60日 β", value=spy_beta, status=MetricStatus.OK if spy_beta is not None else MetricStatus.UNAVAILABLE_DEGRADED)
    metrics["Q-GEN-SPY-CORR60"] = QuantMetric(metric_id="Q-GEN-SPY-CORR60", label="与 SPY 60日相关性", value=spy_corr, status=MetricStatus.OK if spy_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED)

    if {"bid", "ask"}.issubset(bars.columns) and bars["bid"].notna().any() and bars["ask"].notna().any():
        bid = _positive_series(bars["bid"])
        ask = _positive_series(bars["ask"])
        ba = ((ask - bid) / bars["close"] * 100.0).replace([np.inf, -np.inf], np.nan).dropna()
        if not ba.empty:
            sp_val = _clean_float(float(ba.iloc[-1]), 4)
            sp_med = _clean_float(float(ba.iloc[-min(20, len(ba)):].median()), 4)
            metrics["Q-GEN-SPREAD"] = QuantMetric(metric_id="Q-GEN-SPREAD", label="收盘买卖价差率", value=sp_val, unit="%", status=MetricStatus.OK if sp_val is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-GEN-SPREAD-MED20"] = QuantMetric(metric_id="Q-GEN-SPREAD-MED20", label="20日买卖价差中位数", value=sp_med, unit="%", status=MetricStatus.OK if sp_med is not None else MetricStatus.UNAVAILABLE_DEGRADED)
        else:
            cs_s = _corwin_schultz_spread_series(bars)
            cs_val = _clean_float(float(cs_s.iloc[-1]), 4) if not cs_s.empty else None
            cs_med = _clean_float(float(cs_s.iloc[-min(20, len(cs_s)):].median()), 4) if not cs_s.empty else None
            metrics["Q-GEN-SPREAD"] = QuantMetric(metric_id="Q-GEN-SPREAD", label="估计价差率 (Corwin-Schultz 代理)", value=cs_val, unit="%", status=MetricStatus.UNAVAILABLE_DEGRADED, note="缺 bid/ask，使用高低价代理")
            metrics["Q-GEN-SPREAD-MED20"] = QuantMetric(metric_id="Q-GEN-SPREAD-MED20", label="20日估计价差中位数", value=cs_med, unit="%", status=MetricStatus.UNAVAILABLE_DEGRADED)
    else:
        cs_s = _corwin_schultz_spread_series(bars)
        cs_val = _clean_float(float(cs_s.iloc[-1]), 4) if not cs_s.empty else None
        cs_med = _clean_float(float(cs_s.iloc[-min(20, len(cs_s)):].median()), 4) if not cs_s.empty else None
        metrics["Q-GEN-SPREAD"] = QuantMetric(metric_id="Q-GEN-SPREAD", label="估计价差率 (Corwin-Schultz 代理)", value=cs_val, unit="%", status=MetricStatus.UNAVAILABLE_DEGRADED, note="缺 bid/ask，使用高低价代理")
        metrics["Q-GEN-SPREAD-MED20"] = QuantMetric(metric_id="Q-GEN-SPREAD-MED20", label="20日估计价差中位数", value=cs_med, unit="%", status=MetricStatus.UNAVAILABLE_DEGRADED)

    meta = bundle.metadata
    if bundle.asset_class == AssetClass.STOCK:
        metrics.update(_ols_factors(bars, bundle.factors, spy_ref))
        earn_days = None
        if meta.next_earnings_date is not None and meta.next_earnings_date >= eff_date:
            earn_days = count_xnys_sessions_between(eff_date, meta.next_earnings_date)
        metrics["Q-STK-EARN-DAYS"] = QuantMetric(metric_id="Q-STK-EARN-DAYS", label="距下次财报交易日数", value=float(earn_days) if earn_days is not None else None, unit="日", status=MetricStatus.OK if earn_days is not None else MetricStatus.UNAVAILABLE_DEGRADED)
        metrics["Q-STK-DEBT-ASSETS"] = QuantMetric(metric_id="Q-STK-DEBT-ASSETS", label="资产负债率", value=_clean_float(meta.debt_to_assets, 3), status=MetricStatus.OK if meta.debt_to_assets is not None else MetricStatus.UNAVAILABLE_DEGRADED)
        metrics["Q-STK-INSIDER-SELL"] = QuantMetric(metric_id="Q-STK-INSIDER-SELL", label="内部人净卖出金额", value=_clean_float(meta.insider_net_sell_usd, 2), unit="USD", status=MetricStatus.OK if meta.insider_net_sell_usd is not None else MetricStatus.UNAVAILABLE_DEGRADED)

    elif bundle.asset_class in (AssetClass.ETF, AssetClass.PM_ETF):
        prem_id = "Q-ETF-PREM" if bundle.asset_class == AssetClass.ETF else "Q-PM-PREM"
        if "nav" in bars.columns and bars["nav"].notna().any():
            nav = _positive_series(bars["nav"])
            prem_s = ((bars["close"] - nav) / nav * 100.0).replace([np.inf, -np.inf], np.nan).dropna()
            if not prem_s.empty:
                latest_prem = float(prem_s.iloc[-1])
                tail20 = prem_s.iloc[-min(20, len(prem_s)):]
                med20 = float(tail20.median())
                mad20 = float((tail20 - med20).abs().median())
                prem_z = (latest_prem - med20) / max(mad20, 0.05)
                metrics[prem_id] = QuantMetric(metric_id=prem_id, label="收盘折溢价率", value=_clean_float(latest_prem), unit="%")
                metrics["Q-ETF-PREM-MED20"] = QuantMetric(metric_id="Q-ETF-PREM-MED20", label="20日折溢价中位数", value=_clean_float(med20), unit="%")
                metrics["Q-ETF-PREM-MAD20"] = QuantMetric(metric_id="Q-ETF-PREM-MAD20", label="20日折溢价 MAD", value=_clean_float(mad20), unit="%")
                metrics["Q-ETF-PREM-Z"] = QuantMetric(metric_id="Q-ETF-PREM-Z", label="折溢价偏离倍数 (MAD)", value=_clean_float(prem_z))
            else:
                metrics[prem_id] = QuantMetric(metric_id=prem_id, label="收盘折溢价率", value=None, status=MetricStatus.UNAVAILABLE_DEGRADED)
        else:
            metrics[prem_id] = QuantMetric(metric_id=prem_id, label="收盘折溢价率", value=None, status=MetricStatus.UNAVAILABLE_DEGRADED, note="未提供 NAV 序列")

        bmk_sym = (meta.benchmark_symbol or ("XAUUSD" if bundle.asset_class == AssetClass.PM_ETF else "SPY")).upper()
        bmk_df = bundle.reference_series.get(bmk_sym)
        if bmk_df is not None and not bmk_df.empty:
            bmk = bmk_df[["date", "value"]].copy()
            bmk["b_ret"] = _finite_returns(bmk["value"])
            m_bmk = bars[["date", "ret"]].dropna().merge(bmk[["date", "b_ret"]].dropna(), on="date", how="inner")
            if len(m_bmk) >= 20:
                diff = m_bmk["ret"] - m_bmk["b_ret"]
                te = _clean_float(float(diff.std(ddof=1) * np.sqrt(252) * 100.0))
                td = _clean_float(float(diff.mean() * 252 * 100.0))
                metrics["Q-ETF-TE"] = QuantMetric(metric_id="Q-ETF-TE", label=f"相对 {bmk_sym} 年化跟踪误差", value=te, unit="%")
                metrics["Q-ETF-TD"] = QuantMetric(metric_id="Q-ETF-TD", label=f"相对 {bmk_sym} 年化跟踪偏离度", value=td, unit="%")
            else:
                metrics["Q-ETF-TE"] = QuantMetric(metric_id="Q-ETF-TE", label="年化跟踪误差", value=None, status=MetricStatus.SHORT_HISTORY)
        else:
            metrics["Q-ETF-TE"] = QuantMetric(metric_id="Q-ETF-TE", label="年化跟踪误差", value=None, status=MetricStatus.UNAVAILABLE_DEGRADED)

        if bundle.asset_class == AssetClass.ETF:
            f_etf = _ols_factors(bars, bundle.factors, spy_ref)
            metrics["Q-ETF-BETA-M"] = f_etf["Q-STK-BETA-M"].model_copy(update={"metric_id": "Q-ETF-BETA-M"})
            metrics["Q-ETF-BETA-S"] = f_etf["Q-STK-BETA-S"].model_copy(update={"metric_id": "Q-ETF-BETA-S"})
            metrics["Q-ETF-BETA-V"] = f_etf["Q-STK-BETA-V"].model_copy(update={"metric_id": "Q-ETF-BETA-V"})
            metrics["Q-ETF-CR10"] = QuantMetric(metric_id="Q-ETF-CR10", label="前十大持仓集中度 CR10", value=_clean_float(meta.cr10_pct, 2), unit="%", status=MetricStatus.OK if meta.cr10_pct is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            overlap_max = None
            if meta.top_holdings and watchlist_holdings:
                overlaps = []
                for other_sym, other_map in watchlist_holdings.items():
                    if other_sym == bundle.symbol or not other_map:
                        continue
                    common = set(meta.top_holdings.keys()) & set(other_map.keys())
                    ov = sum(min(float(meta.top_holdings[k]), float(other_map[k])) for k in common)
                    overlaps.append(ov)
                if overlaps:
                    overlap_max = round(max(overlaps), 2)
            metrics["Q-ETF-OVERLAP"] = QuantMetric(metric_id="Q-ETF-OVERLAP", label="与观察池 ETF 最大持仓重叠度", value=overlap_max, unit="%", status=MetricStatus.OK if overlap_max is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-ETF-EARN-5D-WEIGHT"] = QuantMetric(metric_id="Q-ETF-EARN-5D-WEIGHT", label="近5日财报成分股权重占比", value=_clean_float(meta.constituents_earnings_within_5d_weight * 100.0, 2) if meta.constituents_earnings_within_5d_weight is not None else None, unit="%", status=MetricStatus.OK if meta.constituents_earnings_within_5d_weight is not None else MetricStatus.UNAVAILABLE_DEGRADED)
        else:
            def _latest_ref_val(df_ref: Optional[pd.DataFrame], digits: int = 3) -> Optional[float]:
                if df_ref is None or df_ref.empty or "value" not in df_ref.columns:
                    return None
                s = pd.to_numeric(df_ref["value"], errors="coerce").dropna()
                return _clean_float(float(s.iloc[-1]), digits) if not s.empty else None

            def _pct_change_window(df_ref: Optional[pd.DataFrame], window: int = 60, digits: int = 2) -> Optional[float]:
                if df_ref is None or df_ref.empty or "value" not in df_ref.columns:
                    return None
                s = pd.to_numeric(df_ref["value"], errors="coerce").dropna()
                if len(s) < 5:
                    return None
                tail = s.iloc[-min(window, len(s)):]
                base = float(tail.iloc[0])
                if base == 0:
                    return None
                return _clean_float((float(tail.iloc[-1]) / base - 1.0) * 100.0, digits)

            tips_df = bundle.reference_series.get("DFII10")
            dxy_df = bundle.reference_series.get("DTWEXBGS")
            if dxy_df is None or dxy_df.empty:
                dxy_df = bundle.reference_series.get("DXY")
            vix_df = bundle.reference_series.get("VIXCLS")
            if vix_df is None or vix_df.empty:
                vix_df = bundle.reference_series.get("VIX")
            brent_df = bundle.reference_series.get("BRENT")
            oil_df = bundle.reference_series.get("DCOILWTICO")
            if oil_df is None or oil_df.empty:
                oil_df = bundle.reference_series.get("WTI")
            if oil_df is None or oil_df.empty:
                oil_df = brent_df
            if oil_df is None or oil_df.empty:
                oil_df = bundle.reference_series.get("USO")
            uup_df = bundle.reference_series.get("UUP")
            gdx_df = bundle.reference_series.get("GDX")
            t10yie_df = bundle.reference_series.get("T10YIE")
            t10y2y_df = bundle.reference_series.get("T10Y2Y")
            hy_oas_df = bundle.reference_series.get("BAMLH0A0HYM2")
            cny_df = bundle.reference_series.get("USDCNY")
            if cny_df is None or cny_df.empty:
                cny_df = bundle.reference_series.get("DEXCHUS")

            # Strict first-difference / return correlation (never raw price levels, per 2021-2026 gold study)
            tips_corr, _, tips_delta = _corr_and_beta(bars, tips_df, window=60, is_diff=True)
            dxy_corr, _, dxy_delta = _corr_and_beta(bars, dxy_df, window=60, is_diff=False)
            vix_corr, _, _ = _corr_and_beta(bars, vix_df, window=60, is_diff=True)
            oil_corr, _, _ = _corr_and_beta(bars, oil_df, window=60, is_diff=False)
            brent_corr, _, _ = _corr_and_beta(bars, brent_df, window=60, is_diff=False)
            uup_corr, _, _ = _corr_and_beta(bars, uup_df, window=60, is_diff=False)

            # High-negative-correlation FX direct pairs & Tier-2 cross-asset benchmarks
            usdzar_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("USDZAR"), window=60, is_diff=False)
            usdchf_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("USDCHF"), window=60, is_diff=False)
            audusd_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("AUDUSD"), window=60, is_diff=False)
            usdjpy_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("USDJPY"), window=60, is_diff=False)
            copper_df = bundle.reference_series.get("COPPER")
            if copper_df is None or copper_df.empty:
                copper_df = bundle.reference_series.get("CPER")
            copper_corr, _, _ = _corr_and_beta(bars, copper_df, window=60, is_diff=False)
            pplt_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("PPLT"), window=60, is_diff=False)
            pall_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("PALL"), window=60, is_diff=False)
            eem_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("EEM"), window=60, is_diff=False)
            efa_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("EFA"), window=60, is_diff=False)
            tlt_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("TLT"), window=60, is_diff=False)
            tip_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("TIP"), window=60, is_diff=False)
            bnd_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("BND"), window=60, is_diff=False)
            btc_corr, _, _ = _corr_and_beta(bars, bundle.reference_series.get("BTCUSD"), window=60, is_diff=False)

            tips_level = _latest_ref_val(tips_df, 3)
            breakeven_10y = _latest_ref_val(t10yie_df, 3)
            yield_spread = _latest_ref_val(t10y2y_df, 3)
            hy_oas_level = _latest_ref_val(hy_oas_df, 2)
            _, _, hy_oas_delta = _corr_and_beta(bars, hy_oas_df, window=60, is_diff=True)
            cny_delta60 = _pct_change_window(cny_df, window=60, digits=2)

            metrics["Q-PM-TIPS-CORR60"] = QuantMetric(metric_id="Q-PM-TIPS-CORR60", label="与 10Y TIPS 实际利率 60日变动相关性", value=tips_corr, status=MetricStatus.OK if tips_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-TIPS-DELTA60"] = QuantMetric(metric_id="Q-PM-TIPS-DELTA60", label="60日实际利率变化", value=tips_delta, unit="%", status=MetricStatus.OK if tips_delta is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-TIPS-LEVEL"] = QuantMetric(metric_id="Q-PM-TIPS-LEVEL", label="10Y TIPS 实际利率绝对水位", value=tips_level, unit="%", status=MetricStatus.OK if tips_level is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-DXY-CORR60"] = QuantMetric(metric_id="Q-PM-DXY-CORR60", label="与美元指数 60日收益相关性", value=dxy_corr, status=MetricStatus.OK if dxy_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-DXY-DELTA60"] = QuantMetric(metric_id="Q-PM-DXY-DELTA60", label="60日美元指数变动", value=dxy_delta, status=MetricStatus.OK if dxy_delta is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-UUP-CORR60"] = QuantMetric(metric_id="Q-PM-UUP-CORR60", label="与美元 ETF (UUP) 60日收益相关性", value=uup_corr, status=MetricStatus.OK if uup_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-VIX-CORR60"] = QuantMetric(metric_id="Q-PM-VIX-CORR60", label="与 VIX 日变动 60日相关性 (负=强平避险失效)", value=vix_corr, status=MetricStatus.OK if vix_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-OIL-CORR60"] = QuantMetric(metric_id="Q-PM-OIL-CORR60", label="与原油 60日收益相关性 (负=油涨金跌悖论)", value=oil_corr, status=MetricStatus.OK if oil_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            if brent_corr is not None:
                metrics["Q-PM-BRENT-CORR60"] = QuantMetric(metric_id="Q-PM-BRENT-CORR60", label="与布伦特原油 (BZ=F) 60日收益相关性", value=brent_corr)
            for mid_fx, lbl_fx, val_fx in (
                ("Q-PM-USDZAR-CORR60", "与美元/南非兰特 (USD/ZAR) 60日相关性", usdzar_corr),
                ("Q-PM-USDCHF-CORR60", "与美元/瑞郎 (USD/CHF) 60日相关性", usdchf_corr),
                ("Q-PM-AUDUSD-CORR60", "与澳元/美元 (AUD/USD) 60日相关性", audusd_corr),
                ("Q-PM-USDJPY-CORR60", "与美元/日元 (USD/JPY) 60日相关性", usdjpy_corr),
                ("Q-PM-COPPER-CORR60", "与国际铜 (HG=F/CPER) 60日相关性", copper_corr),
                ("Q-PM-PPLT-CORR60", "与实物铂金 (PPLT) 60日相关性", pplt_corr),
                ("Q-PM-PALL-CORR60", "与实物钯金 (PALL) 60日相关性", pall_corr),
                ("Q-PM-EEM-CORR60", "与新兴市场股票 (EEM) 60日相关性", eem_corr),
                ("Q-PM-EFA-CORR60", "与发达非美股票 (EFA) 60日相关性", efa_corr),
                ("Q-PM-TLT-CORR60", "与20Y+美债价格 (TLT) 60日相关性", tlt_corr),
                ("Q-PM-TIP-CORR60", "与TIPS通胀债价格 (TIP) 60日相关性", tip_corr),
                ("Q-PM-BND-CORR60", "与美国综合债 (BND) 60日相关性", bnd_corr),
                ("Q-PM-BTC-CORR60", "与比特币 (BTC) 60日相关性", btc_corr),
            ):
                if val_fx is not None:
                    metrics[mid_fx] = QuantMetric(metric_id=mid_fx, label=lbl_fx, value=val_fx)
            metrics["Q-PM-BREAKEVEN-10Y"] = QuantMetric(metric_id="Q-PM-BREAKEVEN-10Y", label="10Y 盈亏平衡通胀预期 (T10YIE)", value=breakeven_10y, unit="%", status=MetricStatus.OK if breakeven_10y is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-YIELD-SPREAD"] = QuantMetric(metric_id="Q-PM-YIELD-SPREAD", label="10Y-2Y 美债期限利差 (T10Y2Y)", value=yield_spread, unit="%", status=MetricStatus.OK if yield_spread is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-HY-OAS"] = QuantMetric(metric_id="Q-PM-HY-OAS", label="美国高收益信用利差 OAS (BIS金融条件)", value=hy_oas_level, unit="%", status=MetricStatus.OK if hy_oas_level is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-HY-OAS-DELTA60"] = QuantMetric(metric_id="Q-PM-HY-OAS-DELTA60", label="高收益信用利差 60日变动", value=hy_oas_delta, unit="%", status=MetricStatus.OK if hy_oas_delta is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-CNY-DELTA60"] = QuantMetric(metric_id="Q-PM-CNY-DELTA60", label="USD/CNY 60日变动 (正=贬值缓冲/负=升值拖累)", value=cny_delta60, unit="%", status=MetricStatus.OK if cny_delta60 is not None else MetricStatus.UNAVAILABLE_DEGRADED)
            metrics["Q-PM-HAVEN-BREAKDOWN"] = QuantMetric(metric_id="Q-PM-HAVEN-BREAKDOWN", label="避险相关性失效标记 (对SPY>0.4)", value=1.0 if (spy_corr is not None and spy_corr > 0.40) else 0.0, status=MetricStatus.OK if spy_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED)

            gld_df = bundle.reference_series.get("GLD")
            slv_df = bundle.reference_series.get("SLV")
            xau_df = bundle.reference_series.get("XAUUSD")
            xag_df = bundle.reference_series.get("XAGUSD")

            if gld_df is not None and not gld_df.empty and bundle.symbol != "GLD":
                gld_rets = _finite_returns(gld_df["value"])
                gld_vol20, _ = _ann_vol(gld_rets, 20)
                my_vol20 = metrics["Q-GEN-VOL20"].value
                if gld_vol20 and gld_vol20 > 0 and my_vol20 is not None:
                    metrics["Q-PM-VOL-RATIO-GLD"] = QuantMetric(metric_id="Q-PM-VOL-RATIO-GLD", label="相对 GLD 20日波动率倍数", value=_clean_float(my_vol20 / gld_vol20, 3), unit="x")

            # True Gold/Silver Ratio (GSR): prioritize spot/futures ounce ratio (XAUUSD/XAGUSD ~80-90),
            # fall back transparently to GLD/SLV ETF proxy only when spot series are unavailable.
            gsr_val = None
            gsr_z60 = None
            gsr_pctile = None
            gsr_label = "真实盎司金银比 (XAU/XAG)"
            gsr_note = ""
            num_df, den_df = None, None
            if xau_df is not None and not xau_df.empty and xag_df is not None and not xag_df.empty:
                num_df, den_df = xau_df, xag_df
                gsr_note = "spot/futures ounce ratio (XAUUSD/XAGUSD)"
            elif gld_df is not None and not gld_df.empty and slv_df is not None and not slv_df.empty:
                num_df, den_df = gld_df, slv_df
                gsr_label = "金银比代理 (GLD/SLV)"
                gsr_note = "proxy: GLD/SLV ETF价格比（非盎司口径，约×10折合现货金银比）"

            if num_df is not None and den_df is not None:
                g_sub = num_df[["date", "value"]].rename(columns={"value": "num"}).copy()
                s_sub = den_df[["date", "value"]].rename(columns={"value": "den"}).copy()
                g_sub["num"] = pd.to_numeric(g_sub["num"], errors="coerce")
                s_sub["den"] = pd.to_numeric(s_sub["den"], errors="coerce")
                m_gs = g_sub.merge(s_sub, on="date", how="inner").dropna()
                m_gs = m_gs[(m_gs["num"] > 0) & (m_gs["den"] > 0)]
                if not m_gs.empty:
                    ratio_s = (m_gs["num"] / m_gs["den"]).astype(float)
                    cur_gsr = float(ratio_s.iloc[-1])
                    gsr_val = _clean_float(cur_gsr, 3)
                    gsr_pctile = _clean_float(float((ratio_s.iloc[-min(250, len(ratio_s)):] <= cur_gsr).mean() * 100.0), 1)
                    if len(ratio_s) >= 20:
                        tail_r = ratio_s.iloc[-min(60, len(ratio_s)):]
                        r_std = float(tail_r.std(ddof=1)) if len(tail_r) >= 2 else 0.0
                        gsr_z60 = _clean_float((cur_gsr - float(tail_r.mean())) / r_std if r_std > 0 else 0.0, 3)

            metrics["Q-PM-GSR"] = QuantMetric(
                metric_id="Q-PM-GSR",
                label=gsr_label,
                value=gsr_val,
                status=MetricStatus.OK if gsr_val is not None else MetricStatus.UNAVAILABLE_DEGRADED,
                note=gsr_note,
            )
            metrics["Q-PM-GSR-Z60"] = QuantMetric(
                metric_id="Q-PM-GSR-Z60",
                label="金银比 60日均值回归 Z-Score",
                value=gsr_z60,
                status=MetricStatus.OK if gsr_z60 is not None else MetricStatus.UNAVAILABLE_DEGRADED,
            )
            metrics["Q-PM-GSR-PCTILE"] = QuantMetric(
                metric_id="Q-PM-GSR-PCTILE",
                label="金银比 250日分位",
                value=gsr_pctile,
                unit="%",
                status=MetricStatus.OK if gsr_pctile is not None else MetricStatus.UNAVAILABLE_DEGRADED,
            )

            # GDX/GLD relative strength (miner operating leverage vs equity Beta / AISC cost drag)
            gdx_gld_ratio = None
            gdx_rel_20d = None
            if gdx_df is not None and not gdx_df.empty and gld_df is not None and not gld_df.empty:
                m_mg = gdx_df[["date", "value"]].rename(columns={"value": "gdx"}).merge(
                    gld_df[["date", "value"]].rename(columns={"value": "gld"}), on="date", how="inner"
                )
                m_mg["gdx"] = pd.to_numeric(m_mg["gdx"], errors="coerce")
                m_mg["gld"] = pd.to_numeric(m_mg["gld"], errors="coerce")
                m_mg = m_mg.dropna()
                m_mg = m_mg[(m_mg["gdx"] > 0) & (m_mg["gld"] > 0)]
                if not m_mg.empty:
                    mg_ratio = (m_mg["gdx"] / m_mg["gld"]).astype(float)
                    gdx_gld_ratio = _clean_float(float(mg_ratio.iloc[-1]), 4)
                    if len(mg_ratio) >= 20:
                        base_r = float(mg_ratio.iloc[-20])
                        if base_r > 0:
                            gdx_rel_20d = _clean_float((float(mg_ratio.iloc[-1]) / base_r - 1.0) * 100.0, 2)
            metrics["Q-PM-GDX-GLD-RATIO"] = QuantMetric(
                metric_id="Q-PM-GDX-GLD-RATIO",
                label="金矿相对实物金强弱比 (GDX/GLD)",
                value=gdx_gld_ratio,
                status=MetricStatus.OK if gdx_gld_ratio is not None else MetricStatus.UNAVAILABLE_DEGRADED,
            )
            metrics["Q-PM-GDX-REL-20D"] = QuantMetric(
                metric_id="Q-PM-GDX-REL-20D",
                label="GDX 相对 GLD 20日超额变动",
                value=gdx_rel_20d,
                unit="%",
                status=MetricStatus.OK if gdx_rel_20d is not None else MetricStatus.UNAVAILABLE_DEGRADED,
            )

            # Short-term 5D vs 60D Volatility Spike Ratio (pulse overheat detector)
            vol5_val, _ = _ann_vol(bars["ret"], 5)
            vol60_val = metrics["Q-GEN-VOL60"].value
            vol_spike = _clean_float(vol5_val / vol60_val, 3) if (vol5_val is not None and vol60_val and vol60_val > 0) else None
            metrics["Q-PM-VOL-SPIKE"] = QuantMetric(
                metric_id="Q-PM-VOL-SPIKE",
                label="5日/60日波动率突增倍数",
                value=vol_spike,
                unit="x",
                status=MetricStatus.OK if vol_spike is not None else MetricStatus.SHORT_HISTORY,
            )

            if (meta.structure_type or "").upper() == "MINING" and gld_df is not None:
                _, gld_beta, _ = _corr_and_beta(bars, gld_df, window=60, is_diff=False)
                metrics["Q-PM-GLD-BETA"] = QuantMetric(metric_id="Q-PM-GLD-BETA", label="矿业 ETF 对 GLD β", value=gld_beta, status=MetricStatus.OK if gld_beta is not None else MetricStatus.UNAVAILABLE_DEGRADED)

            # Official CFTC Disaggregated COT Managed Money Net Long percentile (live CFTC takes priority over stale static metadata)
            cot_pctile = None
            cot_net_long = None
            is_silver_sym = bundle.symbol.upper() in {"SLV", "SIL", "AGQ", "SIVR", "PSLV"}
            cot_df = bundle.reference_series.get("CFTC_COT_SILVER" if is_silver_sym else "CFTC_COT_GOLD")
            if cot_df is not None and not cot_df.empty and "value" in cot_df.columns:
                cot_s = pd.to_numeric(cot_df["value"], errors="coerce").dropna()
                if len(cot_s) >= 12:
                    cot_net_long = _clean_float(float(cot_s.iloc[-1]), 0)
                    cot_pctile = _clean_float(float((cot_s <= float(cot_s.iloc[-1])).mean() * 100.0), 1)
            if cot_pctile is None:
                cot_pctile = meta.cot_net_long_pctile
            if cot_pctile is not None:
                metrics["Q-PM-COT-PCTILE"] = QuantMetric(
                    metric_id="Q-PM-COT-PCTILE",
                    label="CFTC COT 管理基金净多头拥挤度分位 (3Y)",
                    value=_clean_float(cot_pctile, 1),
                    unit="%",
                )
            if cot_net_long is not None:
                metrics["Q-PM-COT-NET-LONG"] = QuantMetric(
                    metric_id="Q-PM-COT-NET-LONG",
                    label="CFTC COT 管理基金最新净多头持仓",
                    value=cot_net_long,
                    unit="手",
                )

            # China domestic SGE Au99.99 real-time onshore-offshore premium & CSI300 linkage
            sge_df = bundle.reference_series.get("SGE_AU9999")
            cn_etf_df = bundle.reference_series.get("CN_518880")
            csi300_df = bundle.reference_series.get("CSI300")
            sge_latest = _latest_ref_val(sge_df, 2)
            xau_latest = _latest_ref_val(xau_df, 2)
            cny_latest = _latest_ref_val(cny_df, 4)
            if sge_latest is not None:
                metrics["Q-PM-SGE-AU9999"] = QuantMetric(
                    metric_id="Q-PM-SGE-AU9999",
                    label="上金所 Au99.99 最新价",
                    value=sge_latest,
                    unit="元/克",
                )
                if xau_latest is not None and cny_latest is not None and xau_latest > 0 and cny_latest > 0:
                    rmb_parity = (xau_latest * cny_latest) / 31.1035
                    sge_prem_pct = _clean_float((sge_latest / rmb_parity - 1.0) * 100.0, 2)
                    metrics["Q-PM-SGE-PREM-PCT"] = QuantMetric(
                        metric_id="Q-PM-SGE-PREM-PCT",
                        label="上金所 Au99.99 境内外实时溢价率",
                        value=sge_prem_pct,
                        unit="%",
                        note=f"理论折算平价={rmb_parity:.2f}元/克 (XAUUSD={xau_latest}, USDCNY={cny_latest})",
                    )
            cn_gold_for_corr = sge_df if (sge_df is not None and len(sge_df) >= 20) else cn_etf_df
            if cn_gold_for_corr is not None and not cn_gold_for_corr.empty and csi300_df is not None and not csi300_df.empty:
                m_cn = cn_gold_for_corr[["date", "value"]].rename(columns={"value": "g"}).merge(
                    csi300_df[["date", "value"]].rename(columns={"value": "idx"}), on="date", how="inner"
                )
                m_cn["g_r"] = pd.to_numeric(m_cn["g"], errors="coerce").pct_change()
                m_cn["i_r"] = pd.to_numeric(m_cn["idx"], errors="coerce").pct_change()
                m_cn = m_cn.dropna(subset=["g_r", "i_r"])
                if len(m_cn) >= 15:
                    tail_cn = m_cn.iloc[-min(60, len(m_cn)):]
                    cn_corr = _clean_float(float(tail_cn["g_r"].corr(tail_cn["i_r"])), 3)
                    if cn_corr is not None:
                        metrics["Q-PM-CN-CSI300-CORR60"] = QuantMetric(
                            metric_id="Q-PM-CN-CSI300-CORR60",
                            label="人民币黄金 (Au99.99/518880) 与沪深300 60日相关性",
                            value=cn_corr,
                        )

            # Quarterly fundamentals: WGC Central Bank buying & Global Miner AISC margin buffer
            pm_fund = provider.load_pm_fundamentals() if hasattr(provider, "load_pm_fundamentals") else {}
            if pm_fund:
                cb_map = pm_fund.get("central_bank_net_purchases_tonnes") or {}
                cb_ytd = cb_map.get("2026_ytd_q1_q3") or cb_map.get("annualized_run_rate_tonnes")
                if cb_ytd is not None:
                    metrics["Q-PM-CB-BUYING-YTD"] = QuantMetric(
                        metric_id="Q-PM-CB-BUYING-YTD",
                        label=f"全球央行净购金 ({pm_fund.get('as_of_quarter', '季报')})",
                        value=_clean_float(float(cb_ytd), 1),
                        unit="吨",
                        note=f"最新单季={cb_map.get('latest_quarter_tonnes', '--')}吨，年化趋势={cb_map.get('annualized_run_rate_tonnes', '--')}吨",
                    )
                aisc_val = pm_fund.get("global_gold_aisc_usd_oz")
                if aisc_val is not None and float(aisc_val) > 0:
                    aisc_f = float(aisc_val)
                    metrics["Q-PM-AISC-BENCHMARK"] = QuantMetric(
                        metric_id="Q-PM-AISC-BENCHMARK",
                        label="全球金矿全维持成本基准 (AISC)",
                        value=_clean_float(aisc_f, 1),
                        unit="$/oz",
                    )
                    if xau_latest is not None and xau_latest > 0:
                        margin_pct = _clean_float((xau_latest - aisc_f) / xau_latest * 100.0, 1)
                        metrics["Q-PM-AISC-MARGIN-PCT"] = QuantMetric(
                            metric_id="Q-PM-AISC-MARGIN-PCT",
                            label="金矿行业实时盈利安全垫 ((XAU-AISC)/XAU)",
                            value=margin_pct,
                            unit="%",
                        )

            if meta.roll_cost_annual_pct is not None:
                metrics["Q-PM-ROLL-COST"] = QuantMetric(metric_id="Q-PM-ROLL-COST", label="期货展期年化成本", value=_clean_float(meta.roll_cost_annual_pct, 2), unit="%")
            if meta.holdings_tonnes_change_20d is not None:
                metrics["Q-PM-TONNES-20D"] = QuantMetric(metric_id="Q-PM-TONNES-20D", label="20日实物持仓变化", value=_clean_float(meta.holdings_tonnes_change_20d, 2), unit="吨")

            upcoming_macro = [
                count_xnys_sessions_between(eff_date, ev.date)
                for ev in bundle.macro_events
                if ev.date >= eff_date and ev.impact_level.upper() == "HIGH"
            ]
            metrics["Q-PM-MACRO-DAYS"] = QuantMetric(metric_id="Q-PM-MACRO-DAYS", label="距下次一级宏观窗口交易日数", value=float(min(upcoming_macro)) if upcoming_macro else None, unit="日", status=MetricStatus.OK if upcoming_macro else MetricStatus.UNAVAILABLE_DEGRADED)

    exposure = compute_portfolio_exposure(bundle, portfolio_holdings, provider, window=60)
    max_h_corr = exposure["max_holding_corr"]
    most_corr_sym = exposure["most_correlated_symbol"]
    same_cls_cnt = exposure["same_asset_class_count"]
    metrics["Q-PORT-MAX-CORR"] = QuantMetric(
        metric_id="Q-PORT-MAX-CORR",
        label=f"与已持仓资产最大60日相关性 ({most_corr_sym or '无'})",
        value=max_h_corr,
        status=MetricStatus.OK if max_h_corr is not None else MetricStatus.UNAVAILABLE_DEGRADED,
        note=f"最高相关持仓: {most_corr_sym}" if most_corr_sym else "暂无已持仓对照标的",
    )
    metrics["Q-PORT-SAME-CLASS-CNT"] = QuantMetric(
        metric_id="Q-PORT-SAME-CLASS-CNT",
        label="同资产类别已持仓数量",
        value=float(same_cls_cnt),
        unit="只",
        status=MetricStatus.OK,
    )

    # Optional v5.0 Multi-Resonance 8524 Microstructure Injection (graceful no-op when disabled or offline)
    try:
        from app.risk_company.data_providers.adapters.multi_resonance import MULTI_RESONANCE_ADAPTER

        if MULTI_RESONANCE_ADAPTER.is_enabled():
            mr = MULTI_RESONANCE_ADAPTER.fetch_scores()
            if mr.get("ok"):
                res_obj = mr.get("resonance") or {}
                dims = mr.get("dimensions") or {}
                gex_d = dims.get("gex") or {}
                vix_d = dims.get("vix") or {}
                dp_d = dims.get("darkpool") or {}

                # Check if 8524 also tracks symbol-specific GEX
                sym_gex = MULTI_RESONANCE_ADAPTER.fetch_symbol_gex(bundle.symbol)
                gex_src = sym_gex.get("data") if sym_gex.get("ok") and isinstance(sym_gex.get("data"), dict) else gex_d
                gex_scope = bundle.symbol if (sym_gex.get("ok") and isinstance(sym_gex.get("data"), dict)) else "SPX大盘"

                if res_obj.get("total_score") is not None:
                    metrics["Q-RES-SCORE"] = QuantMetric(
                        metric_id="Q-RES-SCORE",
                        label="多源共振总分 (8524)",
                        value=_clean_float(float(res_obj["total_score"]), 2),
                        unit="/5",
                        status=MetricStatus.OK,
                        note=str(res_obj.get("alert_level") or ""),
                    )
                if res_obj.get("resonance_pct") is not None:
                    metrics["Q-RES-PCT"] = QuantMetric(
                        metric_id="Q-RES-PCT",
                        label="多源共振强度",
                        value=_clean_float(float(res_obj["resonance_pct"]), 1),
                        unit="%",
                        status=MetricStatus.OK,
                    )
                gex_val = gex_src.get("gex_calibrated") if gex_src.get("gex_calibrated") is not None else gex_src.get("gex_local")
                if gex_val is not None:
                    metrics["Q-GEX-CAL"] = QuantMetric(
                        metric_id="Q-GEX-CAL",
                        label=f"做市商校准 GEX ({gex_scope})",
                        value=_clean_float(float(gex_val), 2),
                        unit="USD",
                        status=MetricStatus.OK,
                        note=str(gex_d.get("details") or gex_src.get("state") or "")[:120],
                    )
                if gex_src.get("put_wall_level") is not None:
                    metrics["Q-GEX-PUT-WALL"] = QuantMetric(
                        metric_id="Q-GEX-PUT-WALL",
                        label=f"期权 Put Wall ({gex_scope})",
                        value=_clean_float(float(gex_src["put_wall_level"]), 2),
                        status=MetricStatus.OK,
                    )
                if gex_src.get("call_wall_level") is not None:
                    metrics["Q-GEX-CALL-WALL"] = QuantMetric(
                        metric_id="Q-GEX-CALL-WALL",
                        label=f"期权 Call Wall ({gex_scope})",
                        value=_clean_float(float(gex_src["call_wall_level"]), 2),
                        status=MetricStatus.OK,
                    )
                if gex_src.get("flip_zone_lower") is not None:
                    metrics["Q-GEX-FLIP-LOW"] = QuantMetric(
                        metric_id="Q-GEX-FLIP-LOW",
                        label=f"Gamma Flip 下沿 ({gex_scope})",
                        value=_clean_float(float(gex_src["flip_zone_lower"]), 2),
                        status=MetricStatus.OK,
                    )
                if vix_d.get("vix_spot") is not None:
                    metrics["Q-VIX-SPOT"] = QuantMetric(
                        metric_id="Q-VIX-SPOT",
                        label="VIX 现货指数 (8524)",
                        value=_clean_float(float(vix_d["vix_spot"]), 2),
                        status=MetricStatus.OK,
                        note=str(vix_d.get("state") or ""),
                    )
                vix_state = str(vix_d.get("state") or "").upper()
                metrics["Q-VIX-BACKWARDATION"] = QuantMetric(
                    metric_id="Q-VIX-BACKWARDATION",
                    label="VIX 期限结构倒挂标记",
                    value=1.0 if "BACKWARD" in vix_state else 0.0,
                    status=MetricStatus.OK,
                    note=vix_state,
                )
                if dp_d.get("dix_value") is not None:
                    metrics["Q-DARKPOOL-DIX"] = QuantMetric(
                        metric_id="Q-DARKPOOL-DIX",
                        label="暗盘买盘指数 DIX (8524)",
                        value=_clean_float(float(dp_d["dix_value"]), 2),
                        unit="%",
                        status=MetricStatus.OK,
                        note=str(dp_d.get("state") or ""),
                    )
    except Exception:
        pass

    return QuantSnapshot(
        symbol=bundle.symbol,
        asset_class=bundle.asset_class,
        horizon=horizon,
        as_of_date=eff_date,
        last_bar_date=bundle.last_bar_date,
        sample_days=sample_days,
        is_data_stale=bundle.is_stale,
        latest_close=latest_close,
        most_correlated_symbol=most_corr_sym,
        metrics=metrics,
    )
