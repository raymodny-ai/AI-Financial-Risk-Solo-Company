"""ExternalFeedAdapter for Precious Metals Full Intelligence Feeds (zero API key, zero scraping bypass).

Covers 4 verified-live public data streams:
1. Yahoo Finance v8 daily OHLCV (2y):
   - True ounce spot/futures: GC=F -> XAUUSD, SI=F -> XAGUSD, HG=F -> COPPER, BZ=F -> BRENT, CL=F -> WTI
   - High-neg-corr FX pairs: ZAR=X -> USDZAR, CHF=X -> USDCHF, AUDUSD=X -> AUDUSD, JPY=X -> USDJPY, CNY=X -> USDCNY, DX-Y.NYB -> DXY
   - Tier-2 cross-assets: CPER, PPLT, PALL, EEM, EFA, TLT, TIP, BND, UUP, GDX, GDXJ, BTC-USD -> BTCUSD, ^VIX -> VIX, ^TNX -> US10Y
   - China domestic benchmarks: 518880.SS -> CN_518880, 510300.SS -> CSI300
2. CFTC Official Socrata Open Data API (Disaggregated Futures Only, 72hh-3qpy):
   - COMEX Gold (088691) -> CFTC_COT_GOLD.csv + 3Y Managed Money Net Long percentile
   - COMEX Silver (084691) -> CFTC_COT_SILVER.csv + 3Y Managed Money Net Long percentile
3. Shanghai Gold Exchange Au99.99 (EastMoney kline JSON + Sina live fallback):
   - SGE_AU9999.csv (RMB/gram) for real-time onshore-offshore premium & CSI300 correlation
4. Low-frequency quarterly fundamentals store (pm_fundamentals.json):
   - Global Central Bank Net Gold Purchases (WGC/IMF quarterly tonnes) + Global Gold Miner AISC ($/oz)
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import httpx
import pandas as pd

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.provider import _atomic_write_csv, _atomic_write_text

logger = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

# Mapping: upstream Yahoo symbol -> local safe reference filename stem (stored in user_feeds/reference/{LOCAL}.csv)
YAHOO_PM_REFERENCE_MAP: Dict[str, str] = {
    # True spot/futures ounce & energy/industrial benchmarks
    "GC=F": "XAUUSD",
    "SI=F": "XAGUSD",
    "HG=F": "COPPER",
    "BZ=F": "BRENT",
    "CL=F": "WTI",
    # High-negative-correlation FX direct pairs & USD index
    "ZAR=X": "USDZAR",
    "CHF=X": "USDCHF",
    "AUDUSD=X": "AUDUSD",
    "JPY=X": "USDJPY",
    "CNY=X": "USDCNY",
    "DX-Y.NYB": "DXY",
    # Tier-2 cross-asset benchmarks (metals, EM/DM equities, Treasuries, miners, crypto, VIX/10Y backup)
    "CPER": "CPER",
    "PPLT": "PPLT",
    "PALL": "PALL",
    "EEM": "EEM",
    "EFA": "EFA",
    "TLT": "TLT",
    "TIP": "TIP",
    "BND": "BND",
    "UUP": "UUP",
    "GDX": "GDX",
    "GDXJ": "GDXJ",
    "BTC-USD": "BTCUSD",
    "^VIX": "VIX",
    "^TNX": "US10Y",
    # China domestic gold ETF & CSI300 ETF
    "518880.SS": "CN_518880",
    "510300.SS": "CSI300",
}

CFTC_DISAGG_URL = "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
CFTC_CONTRACT_CODES: Dict[str, str] = {
    "CFTC_COT_GOLD": "088691",    # COMEX Gold
    "CFTC_COT_SILVER": "084691",  # COMEX Silver
}

EASTMONEY_AU9999_KLINE_URL = (
    "https://push2his.eastmoney.com/api/qt/stock/kline/get"
    "?secid=118.AU9999&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=0&end=20500101&lmt=600"
)
SINA_AU9999_URL = "https://hq.sinajs.cn/list=gds_AU9999"

# Verified quarterly WGC / IMF / Metals Focus baseline (editable anytime via risk_sync_pm_intel_feeds)
DEFAULT_PM_FUNDAMENTALS: Dict[str, Any] = {
    "source": "WGC / IMF / Metals Focus (2022–2026Q3 verified baseline)",
    "as_of_quarter": "2026Q3",
    "central_bank_net_purchases_tonnes": {
        "2022": 1082.0,
        "2023": 1037.0,
        "2024": 1045.0,
        "2025": 863.0,
        "2026_ytd_q1_q3": 675.0,
        "latest_quarter_tonnes": 288.9,
        "latest_quarter_label": "2026Q2/Q3",
        "annualized_run_rate_tonnes": 900.0,
        "pre_2022_10y_avg_tonnes": 473.0,
        "official_reserves_gold_share_pct": 20.0,
    },
    "global_gold_aisc_usd_oz": 1575.0,
    "global_gold_aisc_range_usd_oz": [1552.0, 1600.0],
    "notes": "全球央行2022–2026连续高强度购金永久抬高金价底部中枢；矿企全维持成本(AISC)位于$1,552–1,600/oz区间。",
}


def _fetch_yahoo_series(client: httpx.Client, yahoo_symbol: str, range_str: str = "2y") -> pd.DataFrame:
    """Fetch daily closing price series from Yahoo Finance v8 chart API."""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo_symbol}"
    resp = client.get(url, params={"range": range_str, "interval": "1d"})
    if resp.status_code != 200:
        raise RuntimeError(f"HTTP {resp.status_code}")
    payload = resp.json()
    results = (payload.get("chart") or {}).get("result") or []
    if not results:
        raise RuntimeError("empty chart result")
    r0 = results[0]
    timestamps = r0.get("timestamp") or []
    quotes = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    closes = quotes.get("close") or []
    rows: List[Dict[str, Any]] = []
    for ts, cl in zip(timestamps, closes):
        if ts is None or cl is None:
            continue
        try:
            d = datetime.fromtimestamp(int(ts), tz=timezone.utc).date()
            val = float(cl)
            if val > 0:
                rows.append({"date": d, "value": round(val, 6)})
        except Exception:
            continue
    if not rows:
        raise RuntimeError("no valid close prices")
    df = pd.DataFrame(rows).sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    return df


class PmIntelFeedsAdapter(ExternalFeedAdapter):
    """Synchronizes all precious-metals cross-asset FX/commodities, true GSR, CFTC COT, SGE Au99.99 & fundamentals."""

    adapter_id = "pm_intel_feeds"
    display_name = "贵金属全栈情报源 (真金银比·外汇·布伦特·CFTC COT·上金所Au99.99)"
    description = (
        "免 Key 自动同步现货金银期货(XAUUSD/XAGUSD)、布伦特/WTI/铜、USDZAR/USDCHF/AUDUSD/USDJPY/USDCNY、"
        "CPER/PPLT/PALL/EEM/EFA/TLT/TIP/BND/UUP/GDX/BTC、CFTC官方黄金白银COT净多头、上金所Au99.99与沪深300及央行/AISC季报基线。"
    )
    category = "precious_metals"

    def __init__(self, feeds_dir: Optional[str | Path] = None, timeout_seconds: float = 12.0) -> None:
        self._override_feeds_dir = Path(feeds_dir) if feeds_dir is not None else None
        self.timeout_seconds = timeout_seconds
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def feeds_dir(self) -> Path:
        return self._override_feeds_dir if self._override_feeds_dir is not None else Path(settings.user_feeds_dir)

    def is_enabled(self) -> bool:
        return True

    def sync_cross_asset_yahoo(
        self,
        symbol_map: Optional[Dict[str, str]] = None,
        range_str: str = "2y",
    ) -> Dict[str, Any]:
        """Download daily close reference series from Yahoo Finance v8 into user_feeds/reference/{LOCAL}.csv."""
        targets = symbol_map or YAHOO_PM_REFERENCE_MAP
        ref_dir = self.feeds_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        synced: Dict[str, Any] = {}
        errors: Dict[str, str] = {}

        with httpx.Client(timeout=self.timeout_seconds, headers=_BROWSER_HEADERS, follow_redirects=True) as client:
            for yahoo_sym, local_name in targets.items():
                try:
                    df = _fetch_yahoo_series(client, yahoo_sym, range_str=range_str)
                    _atomic_write_csv(ref_dir / f"{local_name}.csv", df)
                    synced[local_name] = {
                        "yahoo_symbol": yahoo_sym,
                        "rows": len(df),
                        "last_date": str(df["date"].iloc[-1]),
                        "latest_value": float(df["value"].iloc[-1]),
                    }
                except Exception as exc:
                    logger.warning("PM Yahoo sync failed for %s (%s): %s", yahoo_sym, local_name, exc)
                    errors[local_name] = str(exc)

        return {"ok": len(synced) > 0, "synced": synced, "errors": errors}

    def sync_cftc_cot(self, weeks: int = 156) -> Dict[str, Any]:
        """Fetch official CFTC Disaggregated Managed Money Net Long series for COMEX Gold & Silver."""
        ref_dir = self.feeds_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        synced: Dict[str, Any] = {}
        errors: Dict[str, str] = {}

        with httpx.Client(timeout=self.timeout_seconds, headers=_BROWSER_HEADERS, follow_redirects=True) as client:
            for local_name, code in CFTC_CONTRACT_CODES.items():
                try:
                    params = {
                        "cftc_contract_market_code": code,
                        "$order": "report_date_as_yyyy_mm_dd DESC",
                        "$limit": str(max(26, min(300, int(weeks)))),
                    }
                    resp = client.get(CFTC_DISAGG_URL, params=params)
                    if resp.status_code != 200:
                        errors[local_name] = f"HTTP {resp.status_code}"
                        continue
                    raw_rows = resp.json()
                    parsed: List[Dict[str, Any]] = []
                    for r in raw_rows:
                        d_str = str(r.get("report_date_as_yyyy_mm_dd") or "")[:10]
                        if len(d_str) != 10:
                            continue
                        try:
                            mm_long = float(r.get("m_money_positions_long_all") or 0.0)
                            mm_short = float(r.get("m_money_positions_short_all") or 0.0)
                            net_long = mm_long - mm_short
                            oi = float(r.get("open_interest_all") or 0.0)
                            parsed.append(
                                {
                                    "date": d_str,
                                    "value": round(net_long, 2),
                                    "mm_long": round(mm_long, 2),
                                    "mm_short": round(mm_short, 2),
                                    "open_interest": round(oi, 2),
                                }
                            )
                        except Exception:
                            continue
                    if not parsed:
                        errors[local_name] = "empty_cftc_rows"
                        continue
                    df = pd.DataFrame(parsed)
                    df["date"] = pd.to_datetime(df["date"]).dt.date
                    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
                    _atomic_write_csv(ref_dir / f"{local_name}.csv", df)
                    latest_net = float(df["value"].iloc[-1])
                    pctile = round(float((df["value"] <= latest_net).mean() * 100.0), 1)
                    synced[local_name] = {
                        "contract_code": code,
                        "weeks": len(df),
                        "last_date": str(df["date"].iloc[-1]),
                        "latest_net_long": latest_net,
                        "pctile_3y": pctile,
                    }
                except Exception as exc:
                    logger.warning("CFTC COT sync failed for %s: %s", local_name, exc)
                    errors[local_name] = str(exc)

        return {"ok": len(synced) > 0, "synced": synced, "errors": errors}

    def sync_sge_au9999(self) -> Dict[str, Any]:
        """Fetch Shanghai Gold Exchange Au99.99 daily history (EastMoney) with independent Sina live fallback."""
        ref_dir = self.feeds_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        target = ref_dir / "SGE_AU9999.csv"
        em_err = ""

        # Primary: EastMoney historical kline JSON (use Connection: close to avoid EastMoney keep-alive reset)
        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                headers={**_BROWSER_HEADERS, "Connection": "close", "Referer": "https://quote.eastmoney.com/"},
                follow_redirects=True,
            ) as client:
                resp = client.get(EASTMONEY_AU9999_KLINE_URL)
            if resp.status_code == 200:
                klines = ((resp.json().get("data") or {}).get("klines")) or []
                rows: List[Dict[str, Any]] = []
                for item in klines:
                    parts = str(item).split(",")
                    if len(parts) >= 2:
                        try:
                            d = pd.to_datetime(parts[0]).date()
                            v = float(parts[1])
                            if v > 0:
                                rows.append({"date": d, "value": round(v, 4)})
                        except Exception:
                            continue
                if rows:
                    df = pd.DataFrame(rows).sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
                    _atomic_write_csv(target, df)
                    return {
                        "ok": True,
                        "source": "eastmoney_sge",
                        "rows": len(df),
                        "last_date": str(df["date"].iloc[-1]),
                        "latest_value": float(df["value"].iloc[-1]),
                    }
            em_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            em_err = str(exc)
            logger.warning("EastMoney SGE Au99.99 primary failed, falling back to Sina: %s", exc)

        # Independent Fallback: Sina live SGE Au99.99 quote (never skipped when primary throws)
        try:
            with httpx.Client(
                timeout=self.timeout_seconds,
                headers={**_BROWSER_HEADERS, "Referer": "https://finance.sina.com.cn"},
                follow_redirects=True,
            ) as client:
                s_resp = client.get(SINA_AU9999_URL)
            if s_resp.status_code == 200 and '"' in s_resp.text:
                raw = s_resp.text.split('"')[1]
                parts = raw.split(",")
                if len(parts) >= 13:
                    price = float(parts[0])
                    d = pd.to_datetime(parts[12]).date()
                    existing = pd.read_csv(target) if target.exists() else pd.DataFrame(columns=["date", "value"])
                    if not existing.empty:
                        existing["date"] = pd.to_datetime(existing["date"]).dt.date
                    df = pd.concat([existing, pd.DataFrame([{"date": d, "value": round(price, 4)}])], ignore_index=True)
                    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
                    _atomic_write_csv(target, df)
                    return {
                        "ok": True,
                        "source": "sina_sge_live",
                        "rows": len(df),
                        "last_date": str(df["date"].iloc[-1]),
                        "latest_value": float(df["value"].iloc[-1]),
                        "primary_warning": em_err,
                    }
            return {"ok": False, "error": f"eastmoney={em_err}; sina=HTTP {s_resp.status_code}"}
        except Exception as exc:
            logger.warning("Sina SGE Au99.99 fallback also failed: %s", exc)
            return {"ok": False, "error": f"eastmoney={em_err}; sina={exc}"}

    def ensure_pm_fundamentals(self, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Ensure quarterly Central Bank net gold purchases & Global Miner AISC JSON exists and optionally update it."""
        ref_dir = self.feeds_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)
        target = ref_dir / "pm_fundamentals.json"

        data = dict(DEFAULT_PM_FUNDAMENTALS)
        if target.exists():
            try:
                loaded = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data.update(loaded)
            except Exception:
                pass

        if overrides:
            cb = dict(data.get("central_bank_net_purchases_tonnes") or {})
            if overrides.get("cb_ytd_tonnes") is not None:
                cb["2026_ytd_q1_q3"] = float(overrides["cb_ytd_tonnes"])
            if overrides.get("cb_latest_quarter_tonnes") is not None:
                cb["latest_quarter_tonnes"] = float(overrides["cb_latest_quarter_tonnes"])
            if overrides.get("cb_annualized_tonnes") is not None:
                cb["annualized_run_rate_tonnes"] = float(overrides["cb_annualized_tonnes"])
            data["central_bank_net_purchases_tonnes"] = cb
            if overrides.get("aisc_usd_oz") is not None:
                data["global_gold_aisc_usd_oz"] = float(overrides["aisc_usd_oz"])
            if overrides.get("as_of_quarter"):
                data["as_of_quarter"] = str(overrides["as_of_quarter"]).strip()
            if overrides.get("notes"):
                data["notes"] = str(overrides["notes"]).strip()

        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        _atomic_write_text(target, json.dumps(data, ensure_ascii=False, indent=2))
        return {"ok": True, "path": str(target), "fundamentals": data}

    def sync_now(
        self,
        *,
        include_yahoo: bool = True,
        include_cftc: bool = True,
        include_sge: bool = True,
        fundamentals_overrides: Optional[Dict[str, Any]] = None,
        range_str: str = "2y",
    ) -> Dict[str, Any]:
        """Run full precious-metals intelligence sync across all 4 data streams."""
        out: Dict[str, Any] = {"source": self.adapter_id}
        ok_parts: List[bool] = []
        errs: List[str] = []

        if include_yahoo:
            y_res = self.sync_cross_asset_yahoo(range_str=range_str)
            out["yahoo_cross_asset"] = {
                "ok": y_res["ok"],
                "synced_count": len(y_res["synced"]),
                "synced": y_res["synced"],
                "errors": y_res["errors"],
            }
            ok_parts.append(bool(y_res["ok"]))
            if y_res["errors"]:
                errs.append(f"yahoo:{len(y_res['errors'])}")

        if include_cftc:
            c_res = self.sync_cftc_cot()
            out["cftc_cot"] = c_res
            ok_parts.append(bool(c_res["ok"]))
            if c_res["errors"]:
                errs.append(f"cftc:{len(c_res['errors'])}")

        if include_sge:
            s_res = self.sync_sge_au9999()
            out["sge_au9999"] = s_res
            ok_parts.append(bool(s_res["ok"]))
            if not s_res.get("ok"):
                errs.append(f"sge:{s_res.get('error')}")

        f_res = self.ensure_pm_fundamentals(overrides=fundamentals_overrides)
        out["fundamentals"] = f_res
        ok_parts.append(bool(f_res["ok"]))

        overall = any(ok_parts)
        self._last_sync_ok = overall
        self._last_sync_ts = datetime.now(timezone.utc).isoformat()
        self._last_error = "; ".join(errs)
        out["ok"] = overall
        out["synced_at"] = self._last_sync_ts
        return out

    def status_summary(self) -> Dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "endpoint": "Yahoo v8 + CFTC Socrata + EastMoney/Sina SGE + WGC/AISC",
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


PM_INTEL_FEEDS_ADAPTER = ADAPTER_REGISTRY.register(PmIntelFeedsAdapter())
