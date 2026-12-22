"""Intraday Market Sentinel (0.5 号位 · 首席执行秘书直属盘中哨兵).

Zero-LLM deterministic patrol running every 20 minutes during US RTH (Mon-Fri 09:30–16:00 ET).
Monitors 3 live intraday data pillars:
  1. Yahoo 5m live intraday bars (Watchlist + SPY/QQQ/GLD/SLV/^VIX/DX-Y.NYB/CL=F/GC=F/SI=F)
     - Intraday % move, 20-minute rapid impulse (last 4x5m bars), VIX spike, and CBOE Put Wall / Flip breaches
  2. niubitrader NQ 0DTE live 30s snapshot (`api.niubitrader.com/api/gamma/v2/snapshot`)
     - Intraday positive_gamma <-> negative_gamma flips, 20m net gamma surge >= $20M, reliable ZGL proximity
     - Strictly isolated from CBOE methodology; respects ATM IV > 50% divergence & undeclared attribution
  3. Breaking news wires (`新浪 7×24`, `fx678`, `InvestingLive RSS`, `Kitco News`, `WorldMonitor`)
     - Persistent 48h deduplication (`seen_news_keys`) + watchlist hit / black-swan keyword filtering

Built-in 30-minute per-event cooldown prevents alert fatigue while allowing P2 -> P1 escalation.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

import httpx

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.adapters.capital_market_news import (
    FX678_KX_URL,
    INVESTINGLIVE_RSS_URL,
    KITCO_NEWS_URL,
    SINA_7X24_URL,
    parse_fx678_html,
    parse_kitco_html,
    parse_rss_feed,
    parse_sina_7x24_json,
)
from app.risk_company.data_providers.adapters.daily_macro_brief import DailyMacroBriefAdapter
from app.risk_company.data_providers.adapters.nq_gamma_brief import (
    METHODOLOGY_GUARD as NQ_METHODOLOGY_GUARD,
    NIUBI_SNAPSHOT_URL,
    NIUBI_UA,
    ZGL_RELIABLE_MAX_DIST,
)
from app.risk_company.data_providers.adapters.us_macro_calendar import UsMacroCalendarAdapter
from app.risk_company.data_providers.adapters.worldmonitor import WORLDMONITOR_ADAPTER

logger = logging.getLogger(__name__)

ET_TZ = ZoneInfo("America/New_York")

CORE_INTRADAY_BENCHMARKS: Tuple[Tuple[str, str, str], ...] = (
    ("SPY", "标普500 ETF", "ETF"),
    ("QQQ", "纳指100 ETF", "ETF"),
    ("GLD", "黄金 ETF", "PM_ETF"),
    ("SLV", "白银 ETF", "PM_ETF"),
    ("^VIX", "恐慌指数 VIX", "INDEX"),
    ("DX-Y.NYB", "美元指数 DXY", "FX"),
    ("CL=F", "WTI 原油", "COMMODITY"),
    ("GC=F", "COMEX 黄金", "COMMODITY"),
    ("SI=F", "COMEX 白银", "COMMODITY"),
)

_YAHOO_HDR = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json,text/plain,*/*",
}

_BREAKING_P1_RE = re.compile(
    r"\b(emergency|flash crash|circuit breaker|trading halt|bank failure|rate hike|emergency cut|"
    r"hormuz|missile strike|nuclear|war breaks out|sanction|tariff shock|default|downgrade|bailout)\b|"
    r"紧急|熔断|暂停交易|闪崩|突发.*(开火|战争|袭击|加息|降息|关税|崩盘)|霍尔木兹|黑天鹅|银行倒闭|违约",
    re.I,
)
_BREAKING_P2_RE = re.compile(
    r"\b(breaking|fed\b|fomc|powell|cpi\b|pce\b|nonfarm|payroll|treasury yield|auction tail|"
    r"gold plunges|gold surges|silver plunges|oil surges|tariff|ceasefire|opec|sec\b)\b|"
    r"突发|重磅|美联储|鲍威尔|非农|通胀|PCE|CPI|美债收益率|拍卖|关税|停火|暴跌|暴涨|跳水|飙升",
    re.I,
)


def is_us_rth_window(now_utc: Optional[datetime] = None) -> bool:
    """Return True when current US Eastern time is Mon-Fri 09:30–16:05 ET."""
    now_et = (now_utc or datetime.now(timezone.utc)).astimezone(ET_TZ)
    if now_et.weekday() >= 5:
        return False
    mins = now_et.hour * 60 + now_et.minute
    return (9 * 60 + 30) <= mins <= (16 * 60 + 5)


def _atomic_write_json(target: Path, payload: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)


def _fingerprint(text: str) -> str:
    norm = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", str(text or "").lower())[:80]
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


def _parse_yahoo_5m_chart(symbol: str, label: str, asset_type: str, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract live price, intraday % change vs prev close, and 20-min impulse from Yahoo v8 5m JSON."""
    res_list = (payload.get("chart") or {}).get("result") or []
    if not res_list or not isinstance(res_list[0], dict):
        return None
    res = res_list[0]
    meta = res.get("meta") or {}
    price = meta.get("regularMarketPrice")
    prev_close = meta.get("chartPreviousClose") or meta.get("previousClose")

    quotes = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    closes = [float(x) for x in (quotes.get("close") or []) if isinstance(x, (int, float))]
    if price is None and closes:
        price = closes[-1]
    if price is None:
        return None
    price_f = float(price)

    day_chg_pct: Optional[float] = None
    if isinstance(prev_close, (int, float)) and float(prev_close) > 0:
        day_chg_pct = round((price_f / float(prev_close) - 1.0) * 100.0, 2)

    # 20-minute rapid impulse = compare latest bar vs 4 bars (~20m) ago
    impulse_20m_pct: Optional[float] = None
    if len(closes) >= 5 and closes[-5] > 0:
        impulse_20m_pct = round((closes[-1] / closes[-5] - 1.0) * 100.0, 2)
    elif len(closes) >= 2 and closes[0] > 0:
        impulse_20m_pct = round((closes[-1] / closes[0] - 1.0) * 100.0, 2)

    mkt_ts = meta.get("regularMarketTime")
    mkt_iso = (
        datetime.fromtimestamp(int(mkt_ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if isinstance(mkt_ts, (int, float))
        else None
    )
    return {
        "symbol": symbol,
        "label": label,
        "asset_type": asset_type,
        "price": round(price_f, 3),
        "prev_close": round(float(prev_close), 3) if isinstance(prev_close, (int, float)) else None,
        "day_chg_pct": day_chg_pct,
        "impulse_20m_pct": impulse_20m_pct,
        "market_time_utc": mkt_iso,
    }


class IntradaySentinelAdapter(ExternalFeedAdapter):
    """Zero-LLM 20-min US RTH market volatility, NQ 0DTE regime & breaking-news sentinel."""

    adapter_id = "intraday_market_sentinel"
    display_name = "美股盘中异动与突发新闻哨兵（20 分钟巡逻）"
    description = (
        "工作日美股盘中（09:30–16:00 ET）每 20 分钟零 LLM 静默巡逻：Yahoo 5m 实时行情脉冲 + "
        "niubitrader NQ 0DTE 盘中 Gamma 翻转 + 新浪7×24/fx678/InvestingLive/Kitco/WorldMonitor 突发快讯，"
        "内置 30 分钟同事件冷却防刷屏与 P1/P2 分级告警。"
    )
    category = "microstructure"

    def __init__(
        self,
        feeds_dir: Optional[str | Path] = None,
        timeout_seconds: float = 10.0,
        cooldown_minutes: int = 30,
    ):
        self._override_feeds_dir = Path(feeds_dir) if feeds_dir is not None else None
        self.timeout_seconds = timeout_seconds
        self.cooldown_minutes = cooldown_minutes
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def feeds_dir(self) -> Path:
        return self._override_feeds_dir if self._override_feeds_dir is not None else Path(settings.user_feeds_dir)

    @property
    def reports_dir(self) -> Path:
        return self.feeds_dir / "reports" / "intraday_sentinel"

    @property
    def state_path(self) -> Path:
        return self.reports_dir / "sentinel_state.json"

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_intraday_sentinel", True))

    def _load_state(self) -> Dict[str, Any]:
        if not self.state_path.exists():
            return {"last_nq_regime": None, "last_nq_gamma_usd": None, "cooldowns": {}, "seen_news": {}}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("cooldowns", {})
                data.setdefault("seen_news", {})
                return data
        except Exception:
            pass
        return {"last_nq_regime": None, "last_nq_gamma_usd": None, "cooldowns": {}, "seen_news": {}}

    def _apply_cooldown(
        self,
        alerts: List[Dict[str, Any]],
        state: Dict[str, Any],
        now_utc: datetime,
    ) -> Tuple[List[Dict[str, Any]], int]:
        """Suppress repeated alerts within cooldown_minutes unless severity escalates P2 -> P1."""
        cooldowns: Dict[str, Dict[str, Any]] = dict(state.get("cooldowns") or {})
        cutoff = now_utc - timedelta(minutes=self.cooldown_minutes)
        # Prune expired entries
        fresh_cd: Dict[str, Dict[str, Any]] = {}
        for k, v in cooldowns.items():
            try:
                ts = datetime.fromisoformat(str(v.get("ts", "")).replace("Z", "+00:00"))
                if ts >= cutoff:
                    fresh_cd[k] = v
            except Exception:
                continue

        emitted: List[Dict[str, Any]] = []
        suppressed = 0
        for al in alerts:
            key = str(al.get("alert_key") or "")
            sev = str(al.get("severity") or "P2")
            prev = fresh_cd.get(key)
            if prev is not None:
                prev_sev = str(prev.get("severity") or "P2")
                # Allow escalation P2 -> P1; suppress same or lower severity during cooldown
                if not (prev_sev == "P2" and sev == "P1"):
                    suppressed += 1
                    continue
            emitted.append(al)
            fresh_cd[key] = {"ts": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), "severity": sev}

        state["cooldowns"] = fresh_cd
        return emitted, suppressed

    def _load_cboe_reference_walls(self) -> Dict[str, Dict[str, Any]]:
        """Read latest CBOE GLD/QQQ Put Wall & Flip from DailyMacroBriefAdapter cache (zero network)."""
        try:
            summary = DailyMacroBriefAdapter(feeds_dir=self.feeds_dir).get_compact_summary(scope="gamma")
            if not summary.get("ok"):
                return {}
            out: Dict[str, Dict[str, Any]] = {}
            for sym in ("GLD", "QQQ"):
                g = (summary.get("gamma") or {}).get(sym) or {}
                if not isinstance(g, dict) or "error" in g:
                    continue
                pw = (g.get("put_walls") or [{}])[0].get("strike") if g.get("put_walls") else None
                fl = (g.get("flips") or [{}])[0].get("level") if g.get("flips") else None
                out[sym] = {"put_wall": pw, "flip": fl, "net_bs_B": g.get("net_bs_B")}
            return out
        except Exception:
            return {}

    def patrol_now(
        self,
        watchlist_items: Optional[Sequence[Dict[str, Any]]] = None,
        now_utc: Optional[datetime] = None,
        include_worldmonitor: bool = True,
    ) -> Dict[str, Any]:
        """Run one full zero-LLM intraday patrol across Yahoo 5m, NQ 0DTE snapshot, and 5 breaking-news sources."""
        now_u = now_utc or datetime.now(timezone.utc)
        now_et = now_u.astimezone(ET_TZ)
        day_et = now_et.strftime("%Y-%m-%d")
        ts_iso = now_u.strftime("%Y-%m-%dT%H:%M:%SZ")

        state = self._load_state()
        raw_alerts: List[Dict[str, Any]] = []
        source_errors: Dict[str, str] = {}

        # Build deduplicated symbol watch set (Core Benchmarks + User Watchlist)
        sym_targets: List[Tuple[str, str, str, bool]] = [
            (s, lbl, at, False) for s, lbl, at in CORE_INTRADAY_BENCHMARKS
        ]
        seen_syms = {s.upper() for s, _, _, _ in sym_targets}
        wl_terms: Dict[str, str] = {}
        holding_syms: set[str] = set()
        for item in watchlist_items or []:
            sym = str(item.get("symbol") or "").strip().upper()
            if not sym:
                continue
            disp = str(item.get("display_name") or sym)
            ac = str(item.get("asset_class") or "STOCK").upper()
            is_hold = bool(item.get("is_holding", False))
            wl_terms[sym] = disp
            if is_hold:
                holding_syms.add(sym)
            if sym not in seen_syms:
                sym_targets.append((sym, disp, ac, is_hold))
                seen_syms.add(sym)

        cboe_walls = self._load_cboe_reference_walls()

        # === PILLAR 1: Yahoo 5m Live Intraday Quotes ===
        quotes: Dict[str, Dict[str, Any]] = {}
        with httpx.Client(timeout=self.timeout_seconds, follow_redirects=True, headers=_YAHOO_HDR) as client:
            for sym, label, atype, is_hold in sym_targets:
                try:
                    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
                    resp = client.get(url, params={"range": "1d", "interval": "5m"})
                    if resp.status_code != 200:
                        source_errors[f"yahoo:{sym}"] = f"HTTP {resp.status_code}"
                        continue
                    q = _parse_yahoo_5m_chart(sym, label, atype, resp.json())
                    if not q:
                        continue
                    q["is_holding"] = is_hold or (sym in holding_syms)
                    quotes[sym] = q

                    # Threshold evaluation
                    chg = q.get("day_chg_pct")
                    imp = q.get("impulse_20m_pct")
                    price = q["price"]
                    hold_tag = "[已持仓]" if q["is_holding"] else ""

                    if sym == "^VIX":
                        if (chg is not None and chg >= 12.0) or price >= 28.0:
                            raw_alerts.append(
                                {
                                    "alert_key": "price:VIX:surge",
                                    "severity": "P1",
                                    "category": "volatility",
                                    "symbol": "^VIX",
                                    "title": f"VIX 盘中急升至 {price:.2f}（{chg:+.2f}%）",
                                    "detail": f"恐慌指数 VIX 触发高危波动警报（20分钟变动 {imp:+.2f}%），注意衍生品与杠杆资产流动性踩踏。" if imp is not None else f"恐慌指数 VIX 升至 {price:.2f}。",
                                    "timestamp_utc": ts_iso,
                                }
                            )
                        elif (chg is not None and chg >= 8.0) or price >= 22.0:
                            raw_alerts.append(
                                {
                                    "alert_key": "price:VIX:surge",
                                    "severity": "P2",
                                    "category": "volatility",
                                    "symbol": "^VIX",
                                    "title": f"VIX 盘中走高至 {price:.2f}（{chg:+.2f}%）",
                                    "detail": f"恐慌指数进入警戒区（现价 {price:.2f}，日内 {chg:+.2f}%）。" if chg is not None else f"VIX 报 {price:.2f}。",
                                    "timestamp_utc": ts_iso,
                                }
                            )
                        continue

                    is_stock = atype == "STOCK"
                    p1_day = 5.0 if is_stock else 3.0
                    p2_day = 3.5 if is_stock else 2.0
                    p2_imp = 2.0 if is_stock else 1.2

                    if chg is not None and abs(chg) >= p1_day:
                        raw_alerts.append(
                            {
                                "alert_key": f"price:{sym}:day_move",
                                "severity": "P1",
                                "category": "price_shock",
                                "symbol": sym,
                                "title": f"{sym}{hold_tag} 盘中大幅异动 {chg:+.2f}%（现价 {price}）",
                                "detail": f"{label} 日内涨跌幅突破 ±{p1_day:.1f}% 紧急阈值（20分钟脉冲 {imp:+.2f}%）。" if imp is not None else f"{label} 现价 {price}。",
                                "timestamp_utc": ts_iso,
                            }
                        )
                    elif chg is not None and abs(chg) >= p2_day:
                        raw_alerts.append(
                            {
                                "alert_key": f"price:{sym}:day_move",
                                "severity": "P2",
                                "category": "price_shock",
                                "symbol": sym,
                                "title": f"{sym}{hold_tag} 盘中显著波动 {chg:+.2f}%（现价 {price}）",
                                "detail": f"{label} 日内变动超过 ±{p2_day:.1f}%（20分钟变动 {imp:+.2f}%）。" if imp is not None else f"{label} 现价 {price}。",
                                "timestamp_utc": ts_iso,
                            }
                        )

                    if imp is not None and abs(imp) >= p2_imp:
                        raw_alerts.append(
                            {
                                "alert_key": f"price:{sym}:impulse20m",
                                "severity": "P1" if abs(imp) >= p2_imp * 1.6 else "P2",
                                "category": "intraday_impulse",
                                "symbol": sym,
                                "title": f"{sym}{hold_tag} 20 分钟急剧脉冲 {imp:+.2f}%（现价 {price}）",
                                "detail": f"最近 20 分钟内出现短时急拉/急杀（日内累计 {chg:+.2f}%），请核查是否伴随突发消息或流动性抽离。" if chg is not None else f"现价 {price}。",
                                "timestamp_utc": ts_iso,
                            }
                        )

                    # CBOE Put Wall breach check for GLD / QQQ (zero extra network!)
                    wall_info = cboe_walls.get(sym)
                    if wall_info and wall_info.get("put_wall") is not None and price <= float(wall_info["put_wall"]):
                        raw_alerts.append(
                            {
                                "alert_key": f"cboe_wall:{sym}:put_breach",
                                "severity": "P1",
                                "category": "gamma_wall",
                                "symbol": sym,
                                "title": f"{sym} 盘中击穿 CBOE 主 Put 墙 {wall_info['put_wall']}（现价 {price}）",
                                "detail": f"当前价 {price} 已下穿最新 CBOE 期权链主看跌墙 {wall_info['put_wall']}（净 Gamma {wall_info.get('net_bs_B')}B），谨防做市商对冲盘放大波动。",
                                "timestamp_utc": ts_iso,
                            }
                        )
                except Exception as exc:
                    source_errors[f"yahoo:{sym}"] = str(exc)

            # === PILLAR 2: niubitrader Live NQ 0DTE Intraday Snapshot ===
            nq_live: Dict[str, Any] = {}
            try:
                r_nq = client.get(
                    NIUBI_SNAPSHOT_URL,
                    headers={"User-Agent": NIUBI_UA, "Accept": "application/json"},
                )
                if r_nq.status_code == 200:
                    sn = r_nq.json()
                    g_blk = sn.get("gamma")
                    if isinstance(g_blk, dict):
                        fwd = sn.get("current_forward")
                        net_g = g_blk.get("net_usd_per_1pct")
                        atm_iv = sn.get("atm_iv")
                        reg_lbl = str((sn.get("regime") or {}).get("label") or "unknown")
                        zgl_root = (sn.get("zgl") or {}).get("baseline_selected_root")
                        zgl_reliable = (
                            isinstance(zgl_root, (int, float))
                            and isinstance(fwd, (int, float))
                            and abs(float(zgl_root) - float(fwd)) <= ZGL_RELIABLE_MAX_DIST
                        )
                        iv_div = bool(isinstance(atm_iv, (int, float)) and float(atm_iv) > 0.5)
                        nq_live = {
                            "available": True,
                            "input_as_of": sn.get("input_as_of"),
                            "current_forward": round(float(fwd), 2) if isinstance(fwd, (int, float)) else None,
                            "net_gamma_usd": round(float(net_g), 2) if isinstance(net_g, (int, float)) else None,
                            "atm_iv": round(float(atm_iv), 4) if isinstance(atm_iv, (int, float)) else None,
                            "iv_divergent": iv_div,
                            "regime": reg_lbl,
                            "reliable_zgl": round(float(zgl_root), 1) if zgl_reliable else None,
                            "methodology_guard": NQ_METHODOLOGY_GUARD,
                        }
                        prev_reg = state.get("last_nq_regime")
                        prev_g = state.get("last_nq_gamma_usd")
                        if (
                            prev_reg in ("positive_gamma", "negative_gamma")
                            and reg_lbl in ("positive_gamma", "negative_gamma")
                            and prev_reg != reg_lbl
                        ):
                            raw_alerts.append(
                                {
                                    "alert_key": f"nq0dte:flip:{reg_lbl}",
                                    "severity": "P1",
                                    "category": "nq_0dte_gamma",
                                    "symbol": "NQ",
                                    "title": f"NQ 0DTE 盘中状态翻转：{prev_reg} → {reg_lbl}（fwd {nq_live['current_forward']}）",
                                    "detail": (
                                        f"niubitrader 独立口径显示 NQ 0DTE 净 Gamma 现报 {float(net_g)/1e6:+.2f}M/1%"
                                        + ("（⚠️ 临到期 ATM IV > 50% 发散，需降调）" if iv_div else "")
                                        + "；符号仅表示该侧净多/净空 gamma，与 CBOE 独立。"
                                    ),
                                    "timestamp_utc": ts_iso,
                                }
                            )
                        if isinstance(prev_g, (int, float)) and isinstance(net_g, (int, float)):
                            delta_m = (float(net_g) - float(prev_g)) / 1e6
                            if abs(delta_m) >= 20.0:
                                raw_alerts.append(
                                    {
                                        "alert_key": "nq0dte:gamma_swing",
                                        "severity": "P2",
                                        "category": "nq_0dte_gamma",
                                        "symbol": "NQ",
                                        "title": f"NQ 0DTE 20 分钟净 Gamma 剧变 {delta_m:+.1f}M（现报 {float(net_g)/1e6:+.2f}M）",
                                        "detail": f"当前状态 {reg_lbl}，fwd {nq_live['current_forward']}；独立口径仅供盘中微结构参考。",
                                        "timestamp_utc": ts_iso,
                                    }
                                )
                        if zgl_reliable and isinstance(fwd, (int, float)) and abs(float(fwd) - float(zgl_root)) <= 40.0:
                            raw_alerts.append(
                                {
                                    "alert_key": "nq0dte:zgl_touch",
                                    "severity": "P2",
                                    "category": "nq_0dte_gamma",
                                    "symbol": "NQ",
                                    "title": f"NQ 盘中逼近可靠 ZGL {zgl_root:.1f}（现价 {fwd:.1f}，距 {fwd - zgl_root:+.1f} 点）",
                                    "detail": "价格进入离价≤300点可靠 ZGL 40 点贴身带，密切观察正/负 Gamma 区域切换。",
                                    "timestamp_utc": ts_iso,
                                }
                            )
                        if reg_lbl in ("positive_gamma", "negative_gamma"):
                            state["last_nq_regime"] = reg_lbl
                        if isinstance(net_g, (int, float)):
                            state["last_nq_gamma_usd"] = float(net_g)
                    else:
                        nq_live = {"available": False, "reason": "snapshot_gamma_null_or_closed"}
                else:
                    source_errors["niubitrader"] = f"HTTP {r_nq.status_code}"
            except Exception as exc:
                source_errors["niubitrader"] = str(exc)

            # === PILLAR 3: Breaking News Wires (Sina 7x24 + fx678 + InvestingLive + Kitco + WorldMonitor) ===
            news_candidates: List[Dict[str, Any]] = []
            news_sources_ok: List[str] = []

            for src_key, url, parser_fn in (
                ("Sina 7x24", SINA_7X24_URL, lambda r: parse_sina_7x24_json(r.json(), now_utc=now_u)),
                ("fx678", FX678_KX_URL, lambda r: parse_fx678_html(r.text, now_utc=now_u)[:25]),
                ("InvestingLive", INVESTINGLIVE_RSS_URL, lambda r: parse_rss_feed(r.content, "InvestingLive", "EN_TIER1", now_utc=now_u)[:20]),
                ("Kitco News", KITCO_NEWS_URL, lambda r: parse_kitco_html(r.text, now_utc=now_u)[:15]),
            ):
                try:
                    rn = client.get(url)
                    if rn.status_code == 200:
                        items = parser_fn(rn)
                        if items:
                            news_candidates.extend(items)
                            news_sources_ok.append(src_key)
                    else:
                        source_errors[src_key] = f"HTTP {rn.status_code}"
                except Exception as exc:
                    source_errors[src_key] = str(exc)

        # WorldMonitor geopolitical alert digest (lightweight 5-min cached adapter)
        wm_status = "skipped"
        if include_worldmonitor and WORLDMONITOR_ADAPTER.is_enabled():
            try:
                wm_brief = WORLDMONITOR_ADAPTER.fetch_brief(focus="geopolitics", force=False)
                if wm_brief.get("ok"):
                    wm_status = "ok"
                    news_sources_ok.append("WorldMonitor")
                    alert_dig = (wm_brief.get("sections") or {}).get("get_alert_digest")
                    if isinstance(alert_dig, dict):
                        for a_item in (alert_dig.get("alerts") or alert_dig.get("items") or [])[:5]:
                            if isinstance(a_item, dict):
                                title_w = str(a_item.get("title") or a_item.get("summary") or "").strip()
                                if title_w:
                                    news_candidates.append(
                                        {
                                            "headline": title_w,
                                            "source": "WorldMonitor",
                                            "published_at": ts_iso,
                                            "summary": str(a_item.get("description") or title_w)[:200],
                                            "url": "",
                                        }
                                    )
                else:
                    wm_status = wm_brief.get("status") or "unavailable"
            except Exception as exc:
                wm_status = f"error:{exc}"

        # Deduplicate news via rolling 48h seen_news fingerprints and filter to high-signal breaking items only
        seen_news: Dict[str, str] = {}
        cutoff_48h = now_u - timedelta(hours=48)
        for fp, seen_ts in (state.get("seen_news") or {}).items():
            try:
                if datetime.fromisoformat(str(seen_ts).replace("Z", "+00:00")) >= cutoff_48h:
                    seen_news[fp] = str(seen_ts)
            except Exception:
                continue

        # Only consider news published within last 3 hours for intraday breaking alerts
        cutoff_3h = now_u - timedelta(hours=3)
        breaking_news_matched = 0
        for item in news_candidates:
            hl = str(item.get("headline") or "").strip()
            sm = str(item.get("summary") or "").strip()
            if not hl:
                continue
            try:
                pub_dt = datetime.fromisoformat(str(item.get("published_at") or ts_iso).replace("Z", "+00:00"))
                if pub_dt < cutoff_3h:
                    continue
            except Exception:
                pass

            fp = _fingerprint(hl)
            if fp in seen_news:
                continue

            blob = f"{hl} {sm}"
            low_blob = blob.lower()
            wl_hits = [
                sym
                for sym, disp in wl_terms.items()
                if (len(sym) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(sym.lower())}(?![a-z0-9])", low_blob))
                or (len(disp) >= 3 and disp.lower() != sym.lower() and disp.lower() in low_blob)
            ]
            hit_p1 = bool(_BREAKING_P1_RE.search(blob))
            hit_p2 = bool(_BREAKING_P2_RE.search(blob))
            if not (wl_hits or hit_p1 or hit_p2):
                continue

            seen_news[fp] = ts_iso
            breaking_news_matched += 1
            sev = "P1" if (hit_p1 or (wl_hits and hit_p2)) else "P2"
            wl_prefix = f"[{','.join(wl_hits)}] " if wl_hits else ""
            raw_alerts.append(
                {
                    "alert_key": f"news:{fp}",
                    "severity": sev,
                    "category": "breaking_news",
                    "symbol": wl_hits[0] if wl_hits else "MACRO",
                    "source": item.get("source"),
                    "title": f"{wl_prefix}{hl[:110]}",
                    "detail": sm[:180] if sm and sm != hl else f"来源 {item.get('source')} ({item.get('published_at')})",
                    "url": item.get("url") or "",
                    "timestamp_utc": item.get("published_at") or ts_iso,
                }
            )
            if breaking_news_matched >= 8:
                break

        state["seen_news"] = seen_news

        # Apply 30-min cooldown deduplication
        emitted_alerts, suppressed_count = self._apply_cooldown(raw_alerts, state, now_u)
        emitted_alerts.sort(key=lambda x: (0 if x.get("severity") == "P1" else 1, x.get("timestamp_utc") or ""), reverse=False)

        # Attach nearby US macro calendar window context (±30 min) for clean causal attribution
        nearby_macro = UsMacroCalendarAdapter(feeds_dir=self.feeds_dir).find_nearby_macro_events(
            now_utc=now_u,
            window_minutes=30,
            min_importance="medium",
        )
        if nearby_macro and emitted_alerts:
            for al in emitted_alerts:
                al["macro_window_context"] = nearby_macro[:3]

        p1_alerts = [a for a in emitted_alerts if a.get("severity") == "P1"]
        p2_alerts = [a for a in emitted_alerts if a.get("severity") == "P2"]

        # Persist rolling state + daily alert log + latest snapshot
        self.reports_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(self.state_path, state)

        daily_path = self.reports_dir / f"intraday_alerts_{day_et}.json"
        day_history: List[Dict[str, Any]] = []
        if daily_path.exists():
            try:
                prev_day = json.loads(daily_path.read_text(encoding="utf-8"))
                day_history = list(prev_day.get("alerts") or [])
            except Exception:
                day_history = []
        day_history.extend(emitted_alerts)
        day_history = day_history[-120:]

        snapshot: Dict[str, Any] = {
            "ok": True,
            "day_et": day_et,
            "patrol_time_et": now_et.strftime("%Y-%m-%d %H:%M:%S %Z"),
            "patrol_time_utc": ts_iso,
            "in_rth_window": is_us_rth_window(now_u),
            "interval_minutes": 20,
            "cooldown_minutes": self.cooldown_minutes,
            "quotes_count": len(quotes),
            "quotes": quotes,
            "nq_0dte_live": nq_live,
            "news_sources_ok": news_sources_ok,
            "worldmonitor_status": wm_status,
            "new_alerts_count": len(emitted_alerts),
            "new_p1_count": len(p1_alerts),
            "new_p2_count": len(p2_alerts),
            "suppressed_by_cooldown": suppressed_count,
            "new_alerts": emitted_alerts,
            "nearby_macro_events": nearby_macro[:5],
            "today_alerts_count": len(day_history),
            "today_p1_count": sum(1 for a in day_history if a.get("severity") == "P1"),
            "today_alerts": day_history[-25:],
            "source_errors": source_errors,
        }

        _atomic_write_json(daily_path, {"day_et": day_et, "updated_at": ts_iso, "alerts": day_history})
        _atomic_write_json(self.reports_dir / "latest.json", snapshot)

        self._last_sync_ok = True
        self._last_sync_ts = ts_iso
        self._last_error = "; ".join(f"{k}:{v}" for k, v in list(source_errors.items())[:5])
        return snapshot

    def sync_now(self) -> Dict[str, Any]:
        return self.patrol_now()

    def load_latest(self) -> Dict[str, Any]:
        p = self.reports_dir / "latest.json"
        if not p.exists():
            return {"ok": False, "error": "no_intraday_sentinel_cache"}
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            return {"ok": False, "error": f"invalid_cache:{exc}"}

    def status_summary(self) -> Dict[str, Any]:
        latest = self.load_latest()
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "patrol_time_et": latest.get("patrol_time_et") if latest.get("ok") else None,
            "today_alerts_count": latest.get("today_alerts_count", 0) if latest.get("ok") else 0,
            "today_p1_count": latest.get("today_p1_count", 0) if latest.get("ok") else 0,
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


INTRADAY_SENTINEL_ADAPTER = ADAPTER_REGISTRY.register(IntradaySentinelAdapter())
