"""ExternalFeedAdapter for FRED public macro CSV series (DFII10, DTWEXBGS, VIXCLS — zero API key)."""
from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Sequence

import httpx
import pandas as pd

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.provider import _atomic_write_csv

logger = logging.getLogger(__name__)

_FRED_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,text/plain,*/*",
}

DEFAULT_FRED_SERIES = (
    "DFII10",       # 10Y TIPS Real Yield
    "DTWEXBGS",     # Broad Trade-Weighted USD Index
    "VIXCLS",       # CBOE VIX Close
    "T10YIE",       # 10Y Breakeven Inflation Rate
    "DGS10",        # 10Y Treasury Nominal Yield
    "DGS2",         # 2Y Treasury Nominal Yield
    "T10Y2Y",       # 10Y-2Y Yield Curve Spread
    "DCOILWTICO",   # WTI Crude Oil Spot
    "DEXCHUS",      # USD/CNY Exchange Rate (RMB Gold FX Effect)
    "BAMLH0A0HYM2", # US High Yield Corporate Bond OAS (BIS Financial Conditions)
)
FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv"


def resolve_configured_fred_series() -> tuple[str, ...]:
    """Return built-in FRED series plus any extra comma-separated IDs in settings.fred_extra_series."""
    extra_raw = str(getattr(settings, "fred_extra_series", "") or "")
    extras = [s.strip().upper() for s in extra_raw.split(",") if s.strip()]
    return tuple(dict.fromkeys([*DEFAULT_FRED_SERIES, *extras]))


class FredMacroAdapter(ExternalFeedAdapter):
    """Fetches public macro reference series from FRED without requiring an API key."""

    adapter_id = "fred_macro_public"
    display_name = "FRED 公开宏观数据源 (免 Key · 可扩展)"
    description = (
        "自动拉取并缓存 10Y 实际利率(DFII10)、盈亏平衡通胀(T10YIE)、美债曲线(DGS10/DGS2/T10Y2Y)、"
        "广义美元(DTWEXBGS)、VIX(VIXCLS)、WTI原油(DCOILWTICO)、人民币汇率(DEXCHUS)与高收益信用利差(BAMLH0A0HYM2)"
        "及自定义扩展序列至 user_feeds/reference/，全面赋能贵金属与宏观部门。"
    )
    category = "macro"

    def __init__(
        self,
        feeds_dir: Optional[str | Path] = None,
        timeout_seconds: float = 12.0,
    ):
        self._override_feeds_dir = Path(feeds_dir) if feeds_dir is not None else None
        self.timeout_seconds = timeout_seconds
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def feeds_dir(self) -> Path:
        return self._override_feeds_dir if self._override_feeds_dir is not None else Path(settings.user_feeds_dir)

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_fred_macro_adapter", True))

    def sync_series(self, series_ids: Sequence[str] = DEFAULT_FRED_SERIES, max_rows: int = 600) -> Dict[str, Any]:
        """Download FRED CSV series and atomically persist as user_feeds/reference/{SERIES}.csv."""
        synced: Dict[str, Any] = {}
        errors: Dict[str, str] = {}
        ref_dir = self.feeds_dir / "reference"
        ref_dir.mkdir(parents=True, exist_ok=True)

        with httpx.Client(timeout=self.timeout_seconds, headers=_FRED_HEADERS, follow_redirects=True) as client:
            for idx, sid in enumerate(series_ids):
                clean_sid = str(sid).strip().upper()
                try:
                    if idx > 0 and len(series_ids) > 3:
                        time.sleep(0.35)
                    resp = client.get(FRED_CSV_URL, params={"id": clean_sid})
                    if resp.status_code != 200 or "," not in resp.text:
                        errors[clean_sid] = f"HTTP {resp.status_code}"
                        continue
                    raw = pd.read_csv(io.StringIO(resp.text))
                    if raw.shape[1] < 2:
                        errors[clean_sid] = "invalid_csv_columns"
                        continue
                    df = pd.DataFrame(
                        {
                            "date": pd.to_datetime(raw.iloc[:, 0], errors="coerce").dt.date,
                            "value": pd.to_numeric(raw.iloc[:, 1], errors="coerce"),
                        }
                    ).dropna(subset=["date", "value"])
                    df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
                    if max_rows > 0 and len(df) > max_rows:
                        df = df.iloc[-max_rows:].reset_index(drop=True)
                    if df.empty:
                        errors[clean_sid] = "empty_series"
                        continue
                    target = ref_dir / f"{clean_sid}.csv"
                    _atomic_write_csv(target, df)
                    synced[clean_sid] = {
                        "rows": len(df),
                        "last_date": str(df["date"].iloc[-1]),
                        "latest_value": float(df["value"].iloc[-1]),
                    }
                except Exception as exc:
                    logger.warning("FRED sync failed for %s: %s", clean_sid, exc)
                    errors[clean_sid] = str(exc)

        ok = len(synced) > 0
        self._last_sync_ok = ok
        self._last_sync_ts = datetime.now(timezone.utc).isoformat()
        self._last_error = "; ".join(f"{k}:{v}" for k, v in errors.items())
        return {"ok": ok, "source": self.adapter_id, "synced": synced, "errors": errors}

    def sync_now(self) -> Dict[str, Any]:
        return self.sync_series(resolve_configured_fred_series())

    def status_summary(self) -> Dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "endpoint": FRED_CSV_URL,
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


FRED_MACRO_ADAPTER = ADAPTER_REGISTRY.register(FredMacroAdapter())
