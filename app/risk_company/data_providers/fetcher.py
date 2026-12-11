"""Online daily OHLCV market data fetcher (Yahoo Finance v8 primary + Stooq CSV fallback)."""
from __future__ import annotations

import io
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple
from zoneinfo import ZoneInfo

import httpx
import pandas as pd

from app.risk_company.data_providers.schemas import validate_safe_symbol

logger = logging.getLogger(__name__)

NY_TZ = ZoneInfo("America/New_York")
STANDARD_BAR_COLUMNS = ["date", "open", "high", "low", "close", "adj_close", "volume"]
DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/csv,*/*;q=0.8",
}

_FETCH_LOCK = threading.Lock()
_FETCH_COOLDOWN_TS: Dict[str, float] = {}


def clear_fetch_cooldowns() -> None:
    """Clear all in-memory fetch cooldowns (mainly for tests and manual reset)."""
    with _FETCH_LOCK:
        _FETCH_COOLDOWN_TS.clear()


def is_in_cooldown(symbol: str, cooldown_sec: int) -> bool:
    """Return True if symbol was fetched recently within cooldown_sec."""
    if cooldown_sec <= 0:
        return False
    sym = symbol.strip().upper()
    now = time.monotonic()
    with _FETCH_LOCK:
        last_ts = _FETCH_COOLDOWN_TS.get(sym)
        if last_ts is None:
            return False
        return (now - last_ts) < cooldown_sec


def mark_fetched(symbol: str) -> None:
    """Record a fetch attempt timestamp for cooldown throttling."""
    sym = symbol.strip().upper()
    with _FETCH_LOCK:
        _FETCH_COOLDOWN_TS[sym] = time.monotonic()


def _normalize_bars_df(df: pd.DataFrame) -> pd.DataFrame:
    """Clean, normalize column order, filter invalid closes, dedupe and sort ascending by date."""
    if df is None or df.empty:
        return pd.DataFrame(columns=STANDARD_BAR_COLUMNS)

    out = df.copy()
    out["date"] = pd.to_datetime(out["date"], errors="coerce").dt.date
    for col in ("open", "high", "low", "close", "adj_close", "volume"):
        if col not in out.columns:
            out[col] = None
        out[col] = pd.to_numeric(out[col], errors="coerce")

    out = out.dropna(subset=["date", "close"])
    out = out[out["close"] > 0]
    if out.empty:
        return pd.DataFrame(columns=STANDARD_BAR_COLUMNS)

    # Fill missing OHLC with close, volume with 0.0
    out["open"] = out["open"].fillna(out["close"])
    out["high"] = out["high"].fillna(out["close"])
    out["low"] = out["low"].fillna(out["close"])
    out["adj_close"] = out["adj_close"].fillna(out["close"])
    out["volume"] = out["volume"].fillna(0.0)

    out = out[STANDARD_BAR_COLUMNS]
    out = out.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
    return out


def fetch_daily_bars_yahoo(
    symbol: str,
    range_str: str = "2y",
    timeout: float = 12.0,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Fetch daily OHLCV bars and lightweight metadata from Yahoo Finance v8 Chart API."""
    sym = validate_safe_symbol(symbol)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
    params = {
        "range": range_str,
        "interval": "1d",
        "includeAdjustedClose": "true",
    }
    try:
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS, follow_redirects=True) as client:
            resp = client.get(url, params=params)
        if resp.status_code != 200:
            logger.warning("Yahoo chart fetch failed for %s: HTTP %s", sym, resp.status_code)
            return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}

        payload = resp.json()
        chart = payload.get("chart") or {}
        results = chart.get("result") or []
        if not results:
            logger.warning("Yahoo chart returned empty result for %s: %s", sym, chart.get("error"))
            return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}

        entry = results[0] or {}
        raw_meta = entry.get("meta") or {}
        timestamps = entry.get("timestamp") or []
        indicators = entry.get("indicators") or {}
        quotes = (indicators.get("quote") or [{}])[0] or {}
        adj_list = ((indicators.get("adjclose") or [{}])[0] or {}).get("adjclose") or []

        if not timestamps:
            return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}

        opens = quotes.get("open") or []
        highs = quotes.get("high") or []
        lows = quotes.get("low") or []
        closes = quotes.get("close") or []
        volumes = quotes.get("volume") or []

        rows = []
        for idx, ts in enumerate(timestamps):
            if ts is None:
                continue
            dt_ny = datetime.fromtimestamp(int(ts), tz=timezone.utc).astimezone(NY_TZ).date()
            c_val = closes[idx] if idx < len(closes) else None
            rows.append(
                {
                    "date": dt_ny,
                    "open": opens[idx] if idx < len(opens) else c_val,
                    "high": highs[idx] if idx < len(highs) else c_val,
                    "low": lows[idx] if idx < len(lows) else c_val,
                    "close": c_val,
                    "adj_close": adj_list[idx] if idx < len(adj_list) else c_val,
                    "volume": volumes[idx] if idx < len(volumes) else 0.0,
                }
            )

        df = _normalize_bars_df(pd.DataFrame(rows))
        meta: Dict[str, Any] = {}
        name = raw_meta.get("longName") or raw_meta.get("shortName")
        if name:
            meta["name"] = str(name)
        if raw_meta.get("currency"):
            meta["currency"] = str(raw_meta["currency"])
        if raw_meta.get("exchangeName"):
            meta["exchange"] = str(raw_meta["exchangeName"])
        return df, meta
    except Exception as exc:
        logger.warning("Yahoo chart fetch exception for %s: %s", sym, exc)
        return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}


def fetch_daily_bars_stooq(
    symbol: str,
    timeout: float = 12.0,
    max_rows: int = 520,
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Fetch daily OHLCV bars from Stooq CSV endpoint (fallback for US equities/ETFs)."""
    sym = validate_safe_symbol(symbol)
    stooq_sym = f"{sym.lower()}.us"
    url = "https://stooq.com/q/d/l/"
    params = {"s": stooq_sym, "i": "d"}
    try:
        with httpx.Client(timeout=timeout, headers=DEFAULT_HEADERS, follow_redirects=True) as client:
            resp = client.get(url, params=params)
        if resp.status_code != 200:
            logger.warning("Stooq fetch failed for %s: HTTP %s", sym, resp.status_code)
            return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}

        text = (resp.text or "").strip()
        if not text or "No data" in text or "," not in text:
            logger.warning("Stooq returned no data for %s", sym)
            return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}

        raw_df = pd.read_csv(io.StringIO(text))
        raw_df.columns = [str(c).strip().lower() for c in raw_df.columns]
        if "date" not in raw_df.columns or "close" not in raw_df.columns:
            return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}

        raw_df["adj_close"] = raw_df["close"]
        if "volume" not in raw_df.columns:
            raw_df["volume"] = 0.0

        df = _normalize_bars_df(raw_df)
        if max_rows > 0 and len(df) > max_rows:
            df = df.iloc[-max_rows:].reset_index(drop=True)
        return df, {}
    except Exception as exc:
        logger.warning("Stooq fetch exception for %s: %s", sym, exc)
        return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}


def fetch_daily_bars_online(
    symbol: str,
    range_str: str = "2y",
    timeout: float = 12.0,
) -> Tuple[pd.DataFrame, Dict[str, Any], str]:
    """Try Yahoo Finance v8 first, falling back to Stooq CSV. Never raises on network error."""
    df, meta = fetch_daily_bars_yahoo(symbol, range_str=range_str, timeout=timeout)
    if not df.empty:
        return df, meta, "yahoo"

    df, meta = fetch_daily_bars_stooq(symbol, timeout=timeout)
    if not df.empty:
        return df, meta, "stooq"

    return pd.DataFrame(columns=STANDARD_BAR_COLUMNS), {}, "none"
