"""ExternalFeedAdapter for FRED public macro CSV series (DFII10, DTWEXBGS, VIXCLS — zero API key)."""
from __future__ import annotations

import io
import logging
from datetime import datetime, timezone
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Sequence

import httpx
import pandas as pd

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.provider import _atomic_write_csv

logger = logging.getLogger(__name__)

# Note: FRED fredgraph.csv blocks/hangs when a Chrome/browser User-Agent is sent.
# Keeping headers minimal (no browser User-Agent) matches curl/urllib behavior and avoids HTTP 403.
_FRED_HEADERS = {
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

    def _download_csv_text(self, client: httpx.Client, clean_sid: str, cosd: str = "2023-01-01") -> tuple[Optional[str], Optional[str]]:
        """Download FRED CSV without a browser UA, falling back to curl if available."""
        params = {"id": clean_sid, "cosd": cosd}
        last_err: Optional[str] = None
        try:
            resp = client.get(FRED_CSV_URL, params=params)
            if resp.status_code == 200 and "," in resp.text and not resp.text.lstrip().startswith("<"):
                return resp.text, None
            last_err = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_err = str(exc)

        curl_bin = shutil.which("curl")
        if curl_bin:
            try:
                url = f"{FRED_CSV_URL}?id={clean_sid}&cosd={cosd}"
                proc = subprocess.run(
                    [curl_bin, "-fsSL", "--max-time", str(int(max(10, self.timeout_seconds))), url],
                    capture_output=True,
                    text=True,
                    timeout=max(12.0, self.timeout_seconds + 3.0),
                )
                if proc.returncode == 0 and "," in proc.stdout and not proc.stdout.lstrip().startswith("<"):
                    return proc.stdout, None
                last_err = f"curl rc={proc.returncode}"
            except Exception as exc:
                last_err = f"curl:{exc}"
        return None, last_err or "unknown_error"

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
                        time.sleep(0.25)
                    csv_text, dl_err = self._download_csv_text(client, clean_sid)
                    if csv_text is None:
                        errors[clean_sid] = dl_err or "download_failed"
                        continue
                    raw = pd.read_csv(io.StringIO(csv_text))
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
