"""Data loader for NAS shared user_feeds folder, SQLite legacy fallback, and XNYS freshness."""
import json
import os
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import exchange_calendars as xcals
import pandas as pd
from sqlalchemy.orm import Session

from app.core.config import settings
from app.risk_company.data_providers.fetcher import (
    fetch_daily_bars_online,
    is_in_cooldown,
    mark_fetched,
)
from app.risk_company.data_providers.schemas import (
    AssetClass,
    AssetMetadata,
    FeedEvent,
    IngestFeedRequest,
    MarketDataBundle,
    validate_safe_symbol,
)

NY_TZ = ZoneInfo("America/New_York")


@lru_cache(maxsize=1)
def get_xnys_calendar():
    """Cached XNYS exchange calendar instance."""
    return xcals.get_calendar("XNYS")


def get_expected_latest_session(as_of_date: Optional[date] = None) -> date:
    """Determine the latest completed XNYS trading session date."""
    cal = get_xnys_calendar()
    if as_of_date is not None:
        end_ts = pd.Timestamp(as_of_date)
        start_ts = end_ts - pd.Timedelta(days=15)
        sessions = cal.sessions_in_range(start_ts, end_ts)
        return sessions[-1].date()

    now_ny = datetime.now(NY_TZ)
    today_ny = now_ny.date()
    end_ts = pd.Timestamp(today_ny)
    start_ts = end_ts - pd.Timedelta(days=15)
    sessions = cal.sessions_in_range(start_ts, end_ts)
    if len(sessions) >= 2 and sessions[-1].date() == today_ny and now_ny.hour < 17:
        return sessions[-2].date()
    return sessions[-1].date()


def count_xnys_sessions_between(start_date: date, end_date: date) -> int:
    """Count completed XNYS trading sessions strictly after start_date up to end_date."""
    if end_date <= start_date:
        return 0
    cal = get_xnys_calendar()
    s_ts = pd.Timestamp(start_date + timedelta(days=1))
    e_ts = pd.Timestamp(end_date)
    if s_ts > e_ts:
        return 0
    return len(cal.sessions_in_range(s_ts, e_ts))


def check_freshness(
    last_bar_date: Optional[date],
    as_of_date: Optional[date] = None,
) -> Tuple[bool, date]:
    """Check whether latest bar date lags behind the expected XNYS session."""
    expected = get_expected_latest_session(as_of_date=as_of_date)
    is_stale = last_bar_date is None or last_bar_date < expected
    return is_stale, expected


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, target)


def _atomic_write_csv(target: Path, df: pd.DataFrame) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_suffix(target.suffix + ".tmp")
    df.to_csv(tmp_path, index=False)
    os.replace(tmp_path, target)


class UserFeedDataProvider:
    """Loads daily market data from user_feeds/ (with path-traversal guards, optional online auto-fetch, and SQLite fallback)."""

    def __init__(
        self,
        feeds_dir: str | Path,
        db_session: Optional[Session] = None,
        auto_fetch: Optional[bool] = None,
    ):
        self.feeds_dir = Path(feeds_dir)
        self.db_session = db_session
        self.auto_fetch = settings.enable_auto_market_fetch if auto_fetch is None else bool(auto_fetch)

    def ensure_market_data(
        self,
        symbol: str,
        asset_class: AssetClass = AssetClass.STOCK,
        as_of_date: Optional[date] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Ensure fresh daily bars exist locally in user_feeds/bars/{SYMBOL}.csv via online fetch if needed."""
        sym = validate_safe_symbol(symbol)
        existing = self._read_bars_file(sym)
        check_df = existing
        if as_of_date is not None and not check_df.empty:
            check_df = check_df[check_df["date"] <= as_of_date].reset_index(drop=True)
        last_bar_date = check_df["date"].iloc[-1] if not check_df.empty else None
        is_stale, expected_session = check_freshness(last_bar_date, as_of_date=as_of_date)

        if not force:
            if not self.auto_fetch:
                return {
                    "symbol": sym,
                    "fetched": False,
                    "source": "cache",
                    "rows": len(existing),
                    "last_bar_date": str(last_bar_date) if last_bar_date else None,
                    "reason": "auto_fetch_disabled",
                }
            if not existing.empty and not is_stale:
                return {
                    "symbol": sym,
                    "fetched": False,
                    "source": "cache",
                    "rows": len(existing),
                    "last_bar_date": str(last_bar_date) if last_bar_date else None,
                    "reason": "already_fresh",
                }
            if is_in_cooldown(sym, settings.market_fetch_cooldown_seconds):
                return {
                    "symbol": sym,
                    "fetched": False,
                    "source": "cache",
                    "rows": len(existing),
                    "last_bar_date": str(last_bar_date) if last_bar_date else None,
                    "reason": "cooldown_active",
                }

        mark_fetched(sym)
        fetched_df, meta, source = fetch_daily_bars_online(
            sym,
            range_str=settings.market_fetch_range,
            timeout=settings.market_fetch_timeout_seconds,
        )
        if fetched_df.empty:
            return {
                "symbol": sym,
                "fetched": False,
                "source": "none",
                "rows": len(existing),
                "last_bar_date": str(last_bar_date) if last_bar_date else None,
                "reason": "upstream_unavailable_or_unknown_symbol",
            }

        if not existing.empty:
            combined = pd.concat([existing, fetched_df], ignore_index=True)
            combined = combined.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
        else:
            combined = fetched_df

        bars_path = self._safe_feed_path("bars", f"{sym}.csv")
        _atomic_write_csv(bars_path, combined)

        # Write lightweight metadata if missing and upstream returned a company/fund name
        meta_path = self._safe_feed_path("metadata", f"{sym}.json")
        if not meta_path.exists() and meta.get("name"):
            meta_obj = {
                "symbol": sym,
                "asset_class": asset_class.value,
                "name": meta["name"],
            }
            if meta.get("currency"):
                meta_obj["currency"] = meta["currency"]
            if meta.get("exchange"):
                meta_obj["exchange"] = meta["exchange"]
            _atomic_write_text(meta_path, json.dumps(meta_obj, ensure_ascii=False, indent=2))

        new_last = combined["date"].iloc[-1] if not combined.empty else None
        return {
            "symbol": sym,
            "fetched": True,
            "source": source,
            "rows": len(combined),
            "last_bar_date": str(new_last) if new_last else None,
            "expected_latest_session": str(expected_session),
            "reason": "ok",
        }

    def _safe_feed_path(self, subdir: str, filename: str) -> Path:
        base = self.feeds_dir.resolve()
        target = (base / subdir / filename).resolve()
        if not target.is_relative_to(base):
            raise ValueError(f"非法文件路径越界: {filename}")
        return target

    def _read_bars_file(self, symbol: str) -> pd.DataFrame:
        sym = validate_safe_symbol(symbol)
        csv_path = self._safe_feed_path("bars", f"{sym}.csv")
        json_path = self._safe_feed_path("bars", f"{sym}.json")
        if csv_path.exists():
            df = pd.read_csv(csv_path)
        elif json_path.exists():
            df = pd.read_json(json_path)
        else:
            return pd.DataFrame()

        if df.empty or "date" not in df.columns:
            return pd.DataFrame()
        df["date"] = pd.to_datetime(df["date"]).dt.date
        df = df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)
        if "adj_close" not in df.columns and "close" in df.columns:
            df["adj_close"] = df["close"]
        return df

    def load_reference_series(self, name: str) -> pd.DataFrame:
        """Load 1D reference series (XAUUSD, DFII10, DTWEXBGS, VIX, or bar symbols)."""
        key = validate_safe_symbol(name)
        ref_csv = self._safe_feed_path("reference", f"{key}.csv")
        if ref_csv.exists():
            df = pd.read_csv(ref_csv)
            if not df.empty and "date" in df.columns:
                df["date"] = pd.to_datetime(df["date"]).dt.date
                return df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

        bar_df = self._read_bars_file(key)
        if not bar_df.empty and "close" in bar_df.columns:
            return bar_df[["date", "close"]].rename(columns={"close": "value"})

        if self.db_session is not None:
            from app.models.models import GoldPrice, MacroIndicators

            if key == "XAUUSD":
                rows = self.db_session.query(GoldPrice).order_by(GoldPrice.date.asc()).all()
                if rows:
                    return pd.DataFrame([{"date": r.date, "value": float(r.close_price)} for r in rows if r.close_price is not None])
            if key in {"DFII10", "DTWEXBGS", "VIX"}:
                col_map = {"DFII10": "tips_yield", "DTWEXBGS": "dxy", "VIX": "vix"}
                rows = self.db_session.query(MacroIndicators).order_by(MacroIndicators.date.asc()).all()
                attr = col_map[key]
                vals = [{"date": r.date, "value": float(getattr(r, attr))} for r in rows if getattr(r, attr) is not None]
                if vals:
                    return pd.DataFrame(vals)
        return pd.DataFrame()

    def load_factors(self) -> Optional[pd.DataFrame]:
        """Load optional Fama-French US daily 3-factor file or synthesize via date-aligned proxy ETFs."""
        ff_path = self._safe_feed_path("factors", "us_ff3.csv")
        if ff_path.exists():
            df = pd.read_csv(ff_path)
            if not df.empty and "date" in df.columns:
                df["date"] = pd.to_datetime(df["date"]).dt.date
                return df.sort_values("date").drop_duplicates(subset=["date"], keep="last").reset_index(drop=True)

        spy = self._read_bars_file("SPY")
        iwm = self._read_bars_file("IWM")
        iwd = self._read_bars_file("IWD")
        iwf = self._read_bars_file("IWF")
        if spy.empty:
            return None

        # Align proxy prices on exact shared dates BEFORE computing pct_change()
        merged = spy[["date", "adj_close"]].rename(columns={"adj_close": "spy"})
        if not iwm.empty:
            merged = merged.merge(iwm[["date", "adj_close"]].rename(columns={"adj_close": "iwm"}), on="date", how="inner")
        if not iwd.empty and not iwf.empty:
            merged = merged.merge(iwd[["date", "adj_close"]].rename(columns={"adj_close": "iwd"}), on="date", how="inner")
            merged = merged.merge(iwf[["date", "adj_close"]].rename(columns={"adj_close": "iwf"}), on="date", how="inner")

        merged = merged.sort_values("date").reset_index(drop=True)
        out = pd.DataFrame({"date": merged["date"]})
        out["mkt_rf"] = pd.to_numeric(merged["spy"], errors="coerce").pct_change()
        if "iwm" in merged.columns:
            out["smb"] = pd.to_numeric(merged["iwm"], errors="coerce").pct_change() - out["mkt_rf"]
        if "iwd" in merged.columns and "iwf" in merged.columns:
            out["hml"] = pd.to_numeric(merged["iwd"], errors="coerce").pct_change() - pd.to_numeric(merged["iwf"], errors="coerce").pct_change()

        out = out.dropna().reset_index(drop=True)
        out["rf"] = 0.0
        return out if not out.empty else None

    def load_pm_fundamentals(self) -> Dict[str, Any]:
        """Load low-frequency quarterly PM fundamentals (WGC/IMF central bank buying & global miner AISC)."""
        path = self._safe_feed_path("reference", "pm_fundamentals.json")
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _load_metadata(self, symbol: str, asset_class: AssetClass) -> AssetMetadata:
        sym = validate_safe_symbol(symbol)
        meta_path = self._safe_feed_path("metadata", f"{sym}.json")
        if meta_path.exists():
            raw = json.loads(meta_path.read_text(encoding="utf-8"))
            raw.setdefault("symbol", sym)
            raw.setdefault("asset_class", asset_class.value)
            return AssetMetadata(**raw)
        return AssetMetadata(symbol=sym, asset_class=asset_class, name=sym)

    def _load_events_file(self, path: Path) -> List[FeedEvent]:
        if not path.exists():
            return []
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            raw = raw.get("events", [])
        return [FeedEvent(**item) for item in raw]

    def load_watchlist_holdings_map(self, symbols: List[str]) -> Dict[str, Dict[str, float]]:
        """Load top_holdings maps for cross-ETF overlap computation."""
        result: Dict[str, Dict[str, float]] = {}
        for sym in symbols:
            safe_sym = validate_safe_symbol(sym)
            meta_path = self._safe_feed_path("metadata", f"{safe_sym}.json")
            if meta_path.exists():
                raw = json.loads(meta_path.read_text(encoding="utf-8"))
                holdings = raw.get("top_holdings") or {}
                if holdings:
                    result[safe_sym] = holdings
        return result

    def load_bundle(
        self,
        symbol: str,
        asset_class: AssetClass,
        as_of_date: Optional[date] = None,
    ) -> MarketDataBundle:
        """Assemble MarketDataBundle for a target US stock, ETF, or precious metals ETF."""
        sym = validate_safe_symbol(symbol)
        bars = self._read_bars_file(sym)
        if as_of_date is not None and not bars.empty:
            bars = bars[bars["date"] <= as_of_date].reset_index(drop=True)

        last_bar_date = bars["date"].iloc[-1] if not bars.empty else None
        is_stale, expected_session = check_freshness(last_bar_date, as_of_date=as_of_date)

        if self.auto_fetch and (bars.empty or is_stale):
            fetch_res = self.ensure_market_data(sym, asset_class, as_of_date=as_of_date, force=False)
            if fetch_res.get("fetched"):
                bars = self._read_bars_file(sym)
                if as_of_date is not None and not bars.empty:
                    bars = bars[bars["date"] <= as_of_date].reset_index(drop=True)
                last_bar_date = bars["date"].iloc[-1] if not bars.empty else None
                is_stale, expected_session = check_freshness(last_bar_date, as_of_date=as_of_date)

        metadata = self._load_metadata(sym, asset_class)
        events = self._load_events_file(self._safe_feed_path("events", f"{sym}.json"))
        if as_of_date is not None:
            events = [e for e in events if e.date <= as_of_date]
        macro_events = self._load_events_file(self._safe_feed_path("events", "macro.json"))

        ref_names = [
            "SPY",
            "GLD",
            "SLV",
            "GDX",
            "GDXJ",
            "UUP",
            "USO",
            "XAUUSD",
            "XAGUSD",
            "COPPER",
            "BRENT",
            "WTI",
            "USDZAR",
            "USDCHF",
            "AUDUSD",
            "USDJPY",
            "USDCNY",
            "DXY",
            "CPER",
            "PPLT",
            "PALL",
            "EEM",
            "EFA",
            "TLT",
            "TIP",
            "BND",
            "BTCUSD",
            "US10Y",
            "SGE_AU9999",
            "CN_518880",
            "CSI300",
            "CFTC_COT_GOLD",
            "CFTC_COT_SILVER",
            "DFII10",
            "DTWEXBGS",
            "VIX",
            "VIXCLS",
            "T10YIE",
            "DGS10",
            "DGS2",
            "T10Y2Y",
            "DCOILWTICO",
            "DEXCHUS",
            "BAMLH0A0HYM2",
        ]
        extra_fred = str(getattr(settings, "fred_extra_series", "") or "")
        for sid in extra_fred.split(","):
            s_clean = sid.strip().upper()
            if s_clean:
                try:
                    ref_names.append(validate_safe_symbol(s_clean))
                except ValueError:
                    pass
        if metadata.benchmark_symbol:
            ref_names.append(validate_safe_symbol(metadata.benchmark_symbol))
        if metadata.spot_reference_symbol:
            ref_names.append(validate_safe_symbol(metadata.spot_reference_symbol))

        ref_series: Dict[str, pd.DataFrame] = {}
        for rname in dict.fromkeys(ref_names):
            rdf = self.load_reference_series(rname)
            if not rdf.empty:
                if as_of_date is not None:
                    rdf = rdf[rdf["date"] <= as_of_date].reset_index(drop=True)
                ref_series[rname] = rdf

        factors = self.load_factors()
        if factors is not None and as_of_date is not None:
            factors = factors[factors["date"] <= as_of_date].reset_index(drop=True)

        return MarketDataBundle(
            symbol=sym,
            asset_class=asset_class,
            bars=bars,
            metadata=metadata,
            events=events,
            macro_events=macro_events,
            reference_series=ref_series,
            factors=factors,
            last_bar_date=last_bar_date,
            expected_latest_session=expected_session,
            is_stale=is_stale,
        )

    def save_ingested_feed(self, payload: IngestFeedRequest) -> Dict[str, Any]:
        """Persist HTTP-ingested feed data atomically into user_feeds/."""
        sym = validate_safe_symbol(payload.symbol)
        written: List[str] = []

        if payload.bars:
            df_new = pd.DataFrame([b.model_dump() for b in payload.bars])
            df_new["date"] = pd.to_datetime(df_new["date"]).dt.date
            existing = self._read_bars_file(sym)
            if not existing.empty:
                combined = pd.concat([existing, df_new], ignore_index=True)
                combined = combined.sort_values("date").drop_duplicates(subset=["date"], keep="last")
            else:
                combined = df_new.sort_values("date")
            bars_path = self._safe_feed_path("bars", f"{sym}.csv")
            _atomic_write_csv(bars_path, combined)
            written.append(str(bars_path))

        if payload.metadata is not None:
            meta_obj = dict(payload.metadata)
            meta_obj.setdefault("symbol", sym)
            meta_obj.setdefault("asset_class", payload.asset_class.value)
            meta_path = self._safe_feed_path("metadata", f"{sym}.json")
            _atomic_write_text(meta_path, json.dumps(meta_obj, ensure_ascii=False, indent=2, default=str))
            written.append(str(meta_path))

        if payload.events:
            events_path = self._safe_feed_path("events", f"{sym}.json")
            _atomic_write_text(events_path, json.dumps(payload.events, ensure_ascii=False, indent=2, default=str))
            written.append(str(events_path))

        for series_name, rows in payload.reference_series.items():
            if rows:
                safe_series = validate_safe_symbol(series_name)
                rdf = pd.DataFrame(rows)
                ref_path = self._safe_feed_path("reference", f"{safe_series}.csv")
                _atomic_write_csv(ref_path, rdf)
                written.append(str(ref_path))

        if payload.macro_events:
            macro_path = self._safe_feed_path("events", "macro.json")
            _atomic_write_text(macro_path, json.dumps(payload.macro_events, ensure_ascii=False, indent=2, default=str))
            written.append(str(macro_path))

        return {"symbol": sym, "files_written": written}

    def list_available_symbols(self) -> List[str]:
        bars_dir = self.feeds_dir / "bars"
        if not bars_dir.exists():
            return []
        return sorted({p.stem.upper() for p in bars_dir.glob("*.csv")})
