"""Founder Secretary (0. 创始人双向大管家): executive briefings, safe command dispatch, and HITL guardrails."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

import pandas as pd
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.config import settings
from app.risk_company.data_providers.adapters.capital_market_news import CapitalMarketNewsAdapter
from app.risk_company.data_providers.adapters.daily_macro_brief import DailyMacroBriefAdapter
from app.risk_company.data_providers.adapters.google_trends import GoogleTrendsFinanceAdapter
from app.risk_company.data_providers.adapters.intraday_sentinel import IntradaySentinelAdapter
from app.risk_company.data_providers.adapters.nq_gamma_brief import NqGammaBriefAdapter
from app.risk_company.data_providers.adapters.pm_intel_feeds import PmIntelFeedsAdapter
from app.risk_company.data_providers.adapters.us_macro_calendar import UsMacroCalendarAdapter
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag, validate_safe_symbol
from app.risk_company.llm.router import LLMRouter, ModelTier
from app.risk_company.models import PostMortemLesson, RiskCard, SecretaryMessage, WatchlistItem, WorkflowRun
from app.risk_company.notifications.dispatcher import dispatch_event_notification
from app.risk_company.orchestrator.repository import DuplicateRunError

logger = logging.getLogger(__name__)

_SYMBOL_REGEX = re.compile(r"\b([A-Z]{1,5}(?:\.[A-Z]{1,2})?)\b")
_STOP_TOKENS = {
    "AI", "ETF", "PM", "USD", "IM", "OK", "HITL", "LLM", "NAS", "API", "CSV", "VAR", "MDD", "CR10", "FCF",
    "STOCK", "SWING", "ALLOCATION", "CARD", "DEEP", "RUN", "RED", "GREEN", "YELLOW", "APPROVE", "REJECT", "WATCH",
}

_PROTECTED_KEYWORDS = (
    "放行", "批准", "签发", "终审", "覆写", "否决", "批复", "approve", "reject",
    "修改阈值", "改阈值", "调高红线", "放宽红线", "硬红线改", "负债率红线", "删除归档", "删归档",
)


class _SecretaryReplySchema(BaseModel):
    reply: str = Field(..., min_length=1, max_length=2000)


def _extract_symbols(text: str) -> List[str]:
    candidates = _SYMBOL_REGEX.findall(text.upper())
    out: List[str] = []
    for c in candidates:
        if c in _STOP_TOKENS:
            continue
        try:
            sym = validate_safe_symbol(c)
            if sym not in out:
                out.append(sym)
        except Exception:
            continue
    return out


def _detect_asset_class(text: str, db: Session, symbol: str) -> AssetClass:
    item = db.query(WatchlistItem).filter_by(symbol=symbol).first()
    if item:
        try:
            return AssetClass(item.asset_class)
        except Exception:
            pass
    low = text.lower()
    if any(k in low for k in ("贵金属", "黄金", "白银", "pm_etf")) or symbol in {"GLD", "SLV", "UGL", "IAU", "GDX"}:
        return AssetClass.PM_ETF
    if "etf" in low or symbol in {"SPY", "QQQ", "IWM", "IWD", "IWF", "VOO", "TLT"}:
        return AssetClass.ETF
    return AssetClass.STOCK


def _detect_horizon(text: str, db: Session, symbol: str) -> HorizonTag:
    if any(k in text for k in ("波段", "短线", "SWING", "swing")):
        return HorizonTag.SWING
    item = db.query(WatchlistItem).filter_by(symbol=symbol).first()
    if item:
        try:
            return HorizonTag(item.horizon_tag)
        except Exception:
            pass
    return HorizonTag.ALLOCATION


def _check_protected_guardrail(message: str) -> Optional[str]:
    """Enforce read/write separation: never let the secretary execute HITL sign-off or hard-threshold overrides."""
    low = message.lower()
    if any(kw in low for kw in _PROTECTED_KEYWORDS):
        return (
            "🛡️ **权限红线拦截**：根据公司《读写分离与终审留给创始人》规则，"
            "我不能代您执行 **体检卡终审签发（放行/观察/否决）、红灯覆写归因、修改风控硬红线阈值或删除已封存审计记录**。\n\n"
            "请您亲自前往「🎯 待审总控台」签发体检卡，或前往「⚙️ 红线与系统配置」手动调整阈值。"
            "如果您需要先看某张体检卡的核心分歧或指标详情，直接把代码或卡号发给我即可！"
        )
    return None


def _build_pm_intel_snapshot(feeds_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """Assemble zero-token precious metals full-stack telemetry and deterministic cross-signal angles for the Secretary."""
    base = Path(feeds_dir) if feeds_dir is not None else Path(settings.user_feeds_dir)
    ref_dir = base / "reference"
    if not ref_dir.exists():
        return {}

    def _read_series(name: str) -> pd.Series:
        p = ref_dir / f"{name}.csv"
        if not p.exists():
            return pd.Series(dtype=float)
        try:
            df = pd.read_csv(p)
            if "value" not in df.columns:
                return pd.Series(dtype=float)
            return pd.to_numeric(df["value"], errors="coerce").dropna()
        except Exception:
            return pd.Series(dtype=float)

    def _last_date(name: str) -> Optional[str]:
        p = ref_dir / f"{name}.csv"
        if not p.exists():
            return None
        try:
            df = pd.read_csv(p)
            if "date" in df.columns and not df.empty:
                return str(df["date"].iloc[-1])[:10]
        except Exception:
            pass
        return None

    snap: Dict[str, Any] = {}
    angles: List[str] = []

    xau = _read_series("XAUUSD")
    xag = _read_series("XAGUSD")
    cny = _read_series("USDCNY")
    sge = _read_series("SGE_AU9999")
    cot_g = _read_series("CFTC_COT_GOLD")
    cot_s = _read_series("CFTC_COT_SILVER")

    xau_v = round(float(xau.iloc[-1]), 2) if not xau.empty else None
    xag_v = round(float(xag.iloc[-1]), 3) if not xag.empty else None
    cny_v = round(float(cny.iloc[-1]), 4) if not cny.empty else None
    if xau_v is not None:
        snap["xau_usd"] = xau_v
    if xag_v is not None:
        snap["xag_usd"] = xag_v
    if xau_v and xag_v and xag_v > 0:
        gsr = round(xau_v / xag_v, 2)
        snap["true_gsr"] = gsr
        try:
            g_df = pd.read_csv(ref_dir / "XAUUSD.csv")[["date", "value"]].rename(columns={"value": "g"})
            s_df = pd.read_csv(ref_dir / "XAGUSD.csv")[["date", "value"]].rename(columns={"value": "s"})
            m = g_df.merge(s_df, on="date", how="inner")
            r = (pd.to_numeric(m["g"], errors="coerce") / pd.to_numeric(m["s"], errors="coerce")).dropna()
            if len(r) >= 20:
                tail = r.iloc[-min(250, len(r)):]
                snap["true_gsr_pctile_250d"] = round(float((tail <= float(tail.iloc[-1])).mean() * 100.0), 1)
        except Exception:
            pass

    if len(cot_g) >= 12:
        snap["cftc_gold_net_long"] = round(float(cot_g.iloc[-1]), 0)
        snap["cftc_gold_pctile_3y"] = round(float((cot_g <= float(cot_g.iloc[-1])).mean() * 100.0), 1)
        snap["cftc_gold_date"] = _last_date("CFTC_COT_GOLD")
    if len(cot_s) >= 12:
        snap["cftc_silver_net_long"] = round(float(cot_s.iloc[-1]), 0)
        snap["cftc_silver_pctile_3y"] = round(float((cot_s <= float(cot_s.iloc[-1])).mean() * 100.0), 1)

    if not sge.empty:
        sge_v = round(float(sge.iloc[-1]), 2)
        snap["sge_au9999_rmb"] = sge_v
        if xau_v and cny_v and xau_v > 0 and cny_v > 0:
            parity = (xau_v * cny_v) / 31.1035
            snap["sge_prem_pct"] = round((sge_v / parity - 1.0) * 100.0, 2)

    fund_path = ref_dir / "pm_fundamentals.json"
    if fund_path.exists():
        try:
            pf = json.loads(fund_path.read_text(encoding="utf-8"))
            cb = pf.get("central_bank_net_purchases_tonnes") or {}
            snap["as_of_quarter"] = pf.get("as_of_quarter", "")
            if cb.get("2026_ytd_q1_q3") is not None:
                snap["cb_buying_ytd_tonnes"] = float(cb["2026_ytd_q1_q3"])
            if pf.get("global_gold_aisc_usd_oz") is not None:
                aisc = float(pf["global_gold_aisc_usd_oz"])
                snap["aisc_usd_oz"] = aisc
                if xau_v and xau_v > 0:
                    snap["aisc_margin_pct"] = round((xau_v - aisc) / xau_v * 100.0, 1)
        except Exception:
            pass

    if not snap:
        return {}

    # Cross-signal deterministic new angles for founder briefing
    gsr_p = snap.get("true_gsr_pctile_250d")
    cot_sp = snap.get("cftc_silver_pctile_3y")
    cot_gp = snap.get("cftc_gold_pctile_3y")
    sge_p = snap.get("sge_prem_pct")
    aisc_m = snap.get("aisc_margin_pct")

    if gsr_p is not None and gsr_p >= 85.0 and cot_sp is not None and cot_sp <= 15.0:
        angles.append(
            f"金银比处于近一年极高位（{snap.get('true_gsr')}，250日分位 {gsr_p}%）且白银 CFTC COT 仅 {cot_sp}% 分位，反映白银投机盘已大幅出清，若后续实际利率见顶回落，白银相对黄金的均值回归弹性值得重点跟踪（但须严守高波仓位预算）。"
        )
    if cot_gp is not None:
        if cot_gp <= 30.0:
            angles.append(
                f"黄金 CFTC 管理基金净多头 3 年分位仅 {cot_gp}%（{int(snap['cftc_gold_net_long'])} 手），筹码结构并不拥挤——说明近期承压更多来自高利率/强平外生冲击，而非多头过度拥挤踩踏。"
            )
        elif cot_gp >= 85.0:
            angles.append(
                f"黄金 CFTC 管理基金净多头 3 年分位高达 {cot_gp}%，期货多头显著拥挤，谨防宏观催化兑现后获利盘集中回吐。"
            )
    if sge_p is not None:
        if sge_p >= 0.35:
            angles.append(
                f"上金所 Au99.99 相对国际平价维持正溢价（{sge_p:+.2f}%），显示国内实物买盘承接偏强，对内盘黄金形成一定托底支撑。"
            )
        elif sge_p <= -0.35:
            angles.append(
                f"上金所 Au99.99 出现境内贴水（{sge_p:+.2f}%），提示国内现货买盘趋于谨慎，内盘弹性弱于外盘美元金价。"
            )
    if aisc_m is not None:
        if aisc_m >= 45.0:
            angles.append(
                f"按最新现货金价与基准 AISC（${snap.get('aisc_usd_oz')}/oz）测算，全球金矿行业盈利安全垫高达 {aisc_m}%，若金矿股（GDX/GDXJ）随大盘 Beta 错杀回调，盈利底座仍具备较强经营杠杆缓冲。"
            )
        elif aisc_m <= 25.0:
            angles.append(
                f"全球金矿行业 AISC 盈利安全垫收窄至 {aisc_m}%，矿业股抗跌缓冲显著减弱，配置应优先向实物黄金（GLD/IAU）收敛。"
            )

    snap["new_angles"] = angles
    return snap


def _build_google_trends_snapshot(feeds_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load compact Google Trends global finance hotspot summary for Secretary briefings."""
    adapter = GoogleTrendsFinanceAdapter(feeds_dir=feeds_dir)
    latest = adapter.load_latest()
    if not latest or not latest.get("ok"):
        return {}
    items = latest.get("items") or []
    return {
        "day": latest.get("day"),
        "fetched_at": latest.get("fetched_at"),
        "finance_count": latest.get("finance_count", 0),
        "watchlist_hit_count": latest.get("watchlist_hit_count", 0),
        "top_items": [
            {
                "keyword": it.get("keyword"),
                "geo": it.get("geo"),
                "traffic_raw": it.get("traffic_raw"),
                "watchlist_hits": it.get("watchlist_hits") or [],
                "evidence": (it.get("evidence") or [])[:2],
                "top_headline": ((it.get("news") or [{}])[0].get("title") if it.get("news") else ""),
            }
            for it in items[:5]
        ],
    }


def _build_daily_macro_brief_snapshot(feeds_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load compact US post-session liquidity + CBOE NDX/QQQ/GLD gamma snapshot for Secretary briefings."""
    adapter = DailyMacroBriefAdapter(feeds_dir=feeds_dir)
    summary = adapter.get_compact_summary(scope="all", max_calendar_chars=1200)
    if not summary or not summary.get("ok"):
        return {}
    rates = summary.get("rates") or {}
    gamma = summary.get("gamma") or {}
    return {
        "as_of_session": summary.get("as_of_session"),
        "session_status": summary.get("session_status"),
        "sofr": rates.get("SOFR"),
        "iorb": rates.get("IORB"),
        "sofr_iorb_spread_bp": rates.get("spread_bp"),
        "sofr_iorb_run_days": rates.get("run_days"),
        "wresbal_T": rates.get("WRESBAL_T"),
        "wresbal_chg_4w_B": rates.get("WRESBAL_chg_4w_B"),
        "tga_T": rates.get("TGA_T"),
        "tga_chg_4w_B": rates.get("TGA_chg_4w_B"),
        "dfii10": rates.get("DFII10"),
        "hy_oas": rates.get("HY_OAS"),
        "hy_pct_rank_52w": rates.get("HY_pct_rank_52w"),
        "gld_net_gamma_B": (gamma.get("GLD") or {}).get("net_bs_B"),
        "gld_flips": [f.get("level") for f in ((gamma.get("GLD") or {}).get("flips") or []) if f.get("level") is not None],
        "ndx_qqq_combined_gamma_B": (summary.get("combined_ndx_qqq") or {}).get("net_B"),
        "qqq_gld_corr_20d": (summary.get("cross_correlations") or {}).get("QQQ_GLD_20d"),
        "risk_signals": summary.get("risk_signals") or [],
    }


def _build_capital_news_snapshot(feeds_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load compact 5-source 24h capital market news summary (JSON/MD/PDF paths + top headlines)."""
    adapter = CapitalMarketNewsAdapter(feeds_dir=feeds_dir)
    latest = adapter.load_latest()
    if not latest or not latest.get("ok"):
        return {}
    items = latest.get("items") or []
    return {
        "date": latest.get("date"),
        "generated_at": latest.get("generated_at"),
        "is_fresh": latest.get("is_fresh", True),
        "item_count": latest.get("item_count", 0),
        "en_count": latest.get("en_count", 0),
        "cn_count": latest.get("cn_count", 0),
        "watchlist_hit_count": latest.get("watchlist_hit_count", 0),
        "sources_succeeded": latest.get("sources_succeeded") or [],
        "asset_counts": latest.get("asset_counts") or {},
        "markdown_path": latest.get("markdown_path"),
        "pdf_path": latest.get("pdf_path"),
        "top_items": [
            {
                "source": it.get("source"),
                "published_at": it.get("published_at"),
                "headline": it.get("headline"),
                "affected_assets": it.get("affected_assets") or [],
                "watchlist_hits": it.get("watchlist_hits") or [],
            }
            for it in items[:6]
        ],
    }


def _build_nq_gamma_snapshot(feeds_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load compact NQ 0DTE intraday gamma/ZGL summary (niubitrader methodology, isolated from CBOE)."""
    adapter = NqGammaBriefAdapter(feeds_dir=feeds_dir)
    latest = adapter.load_latest()
    if not latest or not latest.get("ok"):
        return {}
    sg = (latest.get("stats") or {}).get("gamma") or {}
    lf = latest.get("last_frame") or {}
    return {
        "session": latest.get("session"),
        "day_et": latest.get("day_et"),
        "gamma_frames": latest.get("gamma_frames", 0),
        "invariant_ok": bool(latest.get("invariant_ok", False)),
        "iv_divergent": bool(latest.get("iv_divergent", False)),
        "last_forward": lf.get("current_forward"),
        "contracts_equivalent": lf.get("contracts_equivalent"),
        "gamma_median_usd": sg.get("median"),
        "gamma_last_usd": sg.get("last"),
        "gamma_share_pos": sg.get("share_pos"),
        "flips": latest.get("flips", 0),
        "zgl_reliable_frames": latest.get("zgl_reliable_frames", 0),
        "last_reliable_zgl": latest.get("last_reliable_zgl"),
        "structure_levels": latest.get("structure_levels") or {},
        "markdown_path": latest.get("markdown_path"),
    }


def _build_intraday_sentinel_snapshot(feeds_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load compact Intraday Market Sentinel summary (latest 20-min RTH patrol)."""
    adapter = IntradaySentinelAdapter(feeds_dir=feeds_dir)
    latest = adapter.load_latest()
    if not latest or not latest.get("ok"):
        return {}
    return {
        "day_et": latest.get("day_et"),
        "patrol_time_et": latest.get("patrol_time_et"),
        "today_alerts_count": latest.get("today_alerts_count", 0),
        "today_p1_count": latest.get("today_p1_count", 0),
        "nq_0dte_live": latest.get("nq_0dte_live") or {},
        "recent_alerts": (latest.get("today_alerts") or [])[-5:],
    }


def notify_intraday_p1_alerts(db: Session, snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Persist P1 intraday alerts to SecretaryMessage and push via configured IM channels."""
    p1_list = [a for a in (snapshot.get("new_alerts") or []) if a.get("severity") == "P1"]
    if not p1_list:
        return {"notified": False, "count": 0}
    lines = [
        f"🚨 **0.5 号位盘中异动哨兵 · P1 紧急警报（{snapshot.get('patrol_time_et', '')}）**",
    ]
    for al in p1_list[:6]:
        lines.append(f"- 🔴 **[{al.get('symbol')}] {al.get('title')}** — {al.get('detail')}")
    md = "\n".join(lines)
    push_res = dispatch_event_notification(
        db,
        "intraday_alert",
        f"🚨 盘中哨兵 P1 紧急警报 ({len(p1_list)} 项)",
        md,
    )
    db.add(
        SecretaryMessage(
            role="assistant",
            content=md,
            actions_taken=[
                {
                    "tool": "intraday_sentinel_p1",
                    "status": "ok",
                    "detail": f"p1_count={len(p1_list)}, im_pushed={bool(push_res)}",
                }
            ],
            guardrail_triggered=False,
        )
    )
    db.commit()
    return {"notified": True, "count": len(p1_list), "im_dispatched": bool(push_res)}


DELIVERY_SCHEDULE: List[Dict[str, str]] = [
    {
        "phase": "亚盘早间预热",
        "time_et": "前一日 19:00 ET (冬) / 20:00 ET (夏)",
        "time_bj": "每日 08:00 北京时间",
        "job_id": "daily_asia_morning_sync",
        "data_scope": "Google Trends 全球财经热搜 + 5 源资本市场新闻(含亚洲时段) + 上金所 Au99.99 / 亚盘贵金属底数",
        "delivery": "静默刷新缓存，供亚洲时段查阅",
    },
    {
        "phase": "美股开盘前 · 美国主要经济数据排期采集 (TE)",
        "time_et": "周一至周五 08:00 ET",
        "time_bj": "21:00 (冬) / 20:00 (夏)",
        "job_id": "nas_systemd:te-calendar-sync (pre_market)",
        "data_scope": "NAS qoder-desktop 匿名 Chromium (TZ=UTC) 抓取 zh.tradingeconomics.com/calendar 当日及未来 10 日美国 2–3 星数据排期与一致预期（静默入库）",
        "delivery": "落盘增量 TSV + calendar_tool.py 归并，供 08:45 ET 秘书盘前晨报展示",
    },
    {
        "phase": "美股开盘前 · 数据准备",
        "time_et": "周一至周五 08:15 ET",
        "time_bj": "21:15 (冬) / 20:15 (夏)",
        "job_id": "premarket_data_sync",
        "data_scope": "5 源 24h 资本新闻 + 动态 A4 PDF + Google Trends + 亚欧盘贵金属/SGE + 08:00 ET 最新 SOFR/EFFR",
        "delivery": "确定性入库，零 LLM",
    },
    {
        "phase": "美股开盘前 · 秘书投送《盘前简报》",
        "time_et": "周一至周五 08:45 ET (开盘前 45m)",
        "time_bj": "21:45 (冬) / 20:45 (夏)",
        "job_id": "secretary_premarket_delivery",
        "data_scope": "补刷 08:30 ET 当日美国宏观发布(CPI/PCE/非农/初请) + 今日国债拍卖/缴款窗口 + 隔夜 5 源新闻 + 热搜 + 亚盘 SGE 溢价 + 待审批门禁",
        "delivery": "自动归档 pre_market_YYYY-MM-DD.md + 写入秘书台记录 + 若配 IM 通道则自动推送",
    },
    {
        "phase": "美股盘中 · 0.5 号位异动与突发新闻哨兵",
        "time_et": "周一至周五 09:30–16:00 ET 每 20 分钟",
        "time_bj": "22:30–次日 05:00 (冬) / 21:30–04:00 (夏)",
        "job_id": "intraday_market_sentinel",
        "data_scope": "Yahoo 5m 盘中实时脉冲 + niubitrader NQ 0DTE 盘中 Gamma 翻转 + 新浪7×24/fx678/InvestingLive/Kitco/WorldMonitor 去重突发快讯（30 分钟防刷屏冷却）",
        "delivery": "零 LLM 静默巡逻；P2 记档备查，P1 紧急警报立即写入秘书台并推送 IM",
    },
    {
        "phase": "美股收盘后 · NQ 0DTE 盘中结构",
        "time_et": "周一至周五 17:00 ET (收盘后 1h)",
        "time_bj": "次日 06:00 (冬) / 05:00 (夏)",
        "job_id": "daily_nq_gamma_brief_sync",
        "data_scope": "niubitrader NQ 0DTE 全节 780 帧净 Gamma / Vanna / Charm / 可靠 ZGL(≤300点) 与不变式自检",
        "delivery": "确定性落盘 nq-gamma-YYYY-MM-DD.md/.json",
    },
    {
        "phase": "美股收盘后 · 美国经济数据实值与偏差采集 (TE)",
        "time_et": "周一至周五 17:05 ET (收盘后 1h05m)",
        "time_bj": "次日 06:05 (冬) / 05:05 (夏)",
        "job_id": "nas_systemd:te-calendar-sync (post_close)",
        "data_scope": "收齐当日美国 2–3 星数据实值 Actual、超预期偏差 Surprise、前值修正 prevRev，自动与 FRED 官方值交叉核验（静默入库）",
        "delivery": "归并主表与 calendar_digest.md，供 18:15 ET 秘书盘后复盘简报展示",
    },
    {
        "phase": "美股收盘后 · CBOE Gamma + 跨资产 + 贵金属全栈",
        "time_et": "周一至周五 17:15 ET (收盘后 1h15m)",
        "time_bj": "次日 06:15 (冬) / 05:15 (夏)",
        "job_id": "postclose_market_and_pm_sync",
        "data_scope": "CBOE 3 链(_NDX/QQQ/GLD) 盘后定版 Gamma + 17 Yahoo 收盘 + 39 FRED(含周四 16:30 ET 美联储 H.4.1) + 27 项贵金属跨资产/真金银比(含周五 15:30 ET CFTC COT)",
        "delivery": "确定性入库并镜像刷新 14 条 FRED 基准",
    },
    {
        "phase": "美股收盘后 · MiroFish 舆情沙盘推演",
        "time_et": "周一至周五 17:30 ET",
        "time_bj": "次日 06:30 (冬) / 05:30 (夏)",
        "job_id": "nas_qoder:mirofish-us-metals-sim",
        "data_scope": "NAS Qoder 独立定时任务：基于盘后实情跑美股与贵金属多智能体舆情推演",
        "delivery": "归档至 NAS Qoder workspace",
    },
    {
        "phase": "美股收盘后 · 全观察池轻量雷达",
        "time_et": "周一至周五 18:00 ET (收盘后 2h)",
        "time_bj": "次日 07:00 (冬) / 06:00 (夏)",
        "job_id": "daily_radar",
        "data_scope": "在全部收盘日线与 FRED/PM 底数齐备后，执行第 1 部门全池红黄灯规则扫描",
        "delivery": "刷新观察池状态并触发红黄灯预警",
    },
    {
        "phase": "美股收盘后 · 秘书投送《盘后全量复盘简报》",
        "time_et": "周一至周五 18:15 ET (收盘后 2h15m)",
        "time_bj": "次日 07:15 (冬) / 06:15 (夏)",
        "job_id": "secretary_postclose_delivery",
        "data_scope": "当日收盘雷达红黄灯 + CBOE NDX/QQQ/GLD Gamma + NQ 0DTE 独立复盘 + 贵金属全栈底数与新视角 + 待终审体检卡与历史教训",
        "delivery": "自动归档 post_close_YYYY-MM-DD.md + 写入秘书台记录 + 若配 IM 通道则自动推送",
    },
    {
        "phase": "周度体检与校准闭环",
        "time_et": "周六 09:00 ET & 周日 18:00 ET",
        "time_bj": "周六 22:00 & 周一 07:00",
        "job_id": "weekly_deep_dive / weekly_backtest",
        "data_scope": "周六全池深度体检；周日历史体检卡回测校准与 Post-Mortem 教训入库（周一盘前由秘书呈报）",
        "delivery": "归档至待审体检卡与经验记忆库",
    },
]


def _build_us_macro_calendar_snapshot(feeds_dir: Optional[str | Path] = None) -> Dict[str, Any]:
    """Load compact US major economic calendar snapshot (today + upcoming high-impact + surprises)."""
    adapter = UsMacroCalendarAdapter(feeds_dir=feeds_dir)
    raw = adapter.load_latest()
    if not raw.get("ok") and not raw.get("events"):
        return {}
    today_view = adapter.get_scoped_view(scope="today", importance="medium")
    upcoming_view = adapter.get_scoped_view(scope="upcoming_10d", importance="high")
    surprises_view = adapter.get_scoped_view(scope="surprises", importance="medium")
    return {
        "ok": bool(raw.get("ok")),
        "status": raw.get("status"),
        "day_et": raw.get("day_et"),
        "slot": raw.get("slot"),
        "fetched_at_utc": raw.get("fetched_at_utc"),
        "today_events": (today_view.get("events") or [])[:8],
        "upcoming_high_events": (upcoming_view.get("events") or [])[:8],
        "recent_surprises": (surprises_view.get("events") or [])[:8],
        "fred_conflicts": [c for c in (raw.get("fred_crosscheck") or []) if c.get("conflict")],
        "fallback_used": bool(raw.get("fallback_used")),
    }


def build_executive_briefing(
    db: Session,
    edition: str = "all",
    feeds_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Assemble zero-token structured executive briefing (`pre_market` | `post_close` | `all`)."""
    clean_edition = str(edition or "all").strip().lower()
    if clean_edition not in ("all", "pre_market", "post_close"):
        clean_edition = "all"

    pending_cards = (
        db.query(RiskCard)
        .filter_by(status="PENDING_REVIEW")
        .order_by(RiskCard.created_at.desc())
        .limit(10)
        .all()
    )
    awaiting_runs = (
        db.query(WorkflowRun)
        .filter_by(status="AWAITING_DISPATCH")
        .order_by(WorkflowRun.started_at.desc())
        .limit(10)
        .all()
    )
    running_cnt = db.query(WorkflowRun).filter_by(status="RUNNING", mode="DEEP_DIVE").count()
    queued_cnt = db.query(WorkflowRun).filter_by(status="QUEUED", mode="DEEP_DIVE").count()
    watchlist_items = db.query(WatchlistItem).filter_by(enabled=True).order_by(WatchlistItem.symbol.asc()).all()

    red_items = [i for i in watchlist_items if i.last_radar_status == "HIGH_RED"]
    yellow_items = [i for i in watchlist_items if i.last_radar_status == "MEDIUM_YELLOW"]
    recent_lessons = (
        db.query(PostMortemLesson)
        .order_by(PostMortemLesson.created_at.desc())
        .limit(3)
        .all()
    )

    awaiting_list = [
        {
            "run_id": r.run_id,
            "symbol": r.symbol,
            "asset_class": r.asset_class,
            "horizon_tag": r.horizon_tag,
            "dispatch_plan": (r.state_json or {}).get("dispatch_plan") or {},
            "started_at": r.started_at.isoformat() if r.started_at else None,
        }
        for r in awaiting_runs
    ]
    pending_list = [
        {
            "card_id": c.card_id,
            "symbol": c.symbol,
            "asset_class": c.asset_class,
            "horizon_tag": c.horizon_tag,
            "ai_rating": c.ai_rating,
            "provenance_passed": bool(c.provenance_passed),
            "executive_summary": str((c.card_payload or {}).get("executive_summary") or "")[:200],
            "created_at": c.created_at.isoformat() if c.created_at else None,
        }
        for c in pending_cards
    ]
    radar_alerts = [
        {
            "symbol": i.symbol,
            "display_name": i.display_name,
            "asset_class": i.asset_class,
            "status": i.last_radar_status,
            "is_holding": bool(i.is_holding),
            "last_data_date": i.last_data_date.isoformat() if i.last_data_date else None,
            "summary": i.last_radar_summary or {},
        }
        for i in (red_items + yellow_items)[:10]
    ]

    edition_titles = {
        "pre_market": "🌅 **首席执行秘书 · 美股开盘前晨报（Pre-Market）**",
        "post_close": "🌆 **首席执行秘书 · 美股收盘后全量复盘简报（Post-Close）**",
        "all": "💼 **首席执行秘书 · 全局综合态势简报**",
    }
    lines = [
        edition_titles[clean_edition],
        f"- **待确认编组门禁**：{len(awaiting_list)} 项 | **待创始人终审体检卡**：{len(pending_list)} 份",
        f"- **深检队列**：执行中 {running_cnt} · 排队中 {queued_cnt} | **观察池**：{len(watchlist_items)} 只（🔴红灯 {len(red_items)} · 🟡黄灯 {len(yellow_items)}）",
    ]
    if awaiting_list:
        lines.append("\n**⏸️ 等待您确认放行的编组草案：**")
        for a in awaiting_list[:5]:
            dp = a["dispatch_plan"]
            seats = ", ".join(dp.get("selected_seats") or []) or "--"
            custom = ", ".join(c.get("role_name", "") for c in (dp.get("custom_specialists") or []))
            extra = f" + 临时[{custom}]" if custom else ""
            lines.append(f"- `{a['symbol']}` ({a['run_id']})：拟派 `{seats}`{extra}")
    if pending_list:
        lines.append("\n**📋 待您终审签发的体检卡：**")
        for c in pending_list[:5]:
            icon = "🔴" if c["ai_rating"] == "HIGH_RED" else ("🟡" if c["ai_rating"] == "MEDIUM_YELLOW" else "🟢")
            lines.append(f"- {icon} `{c['symbol']}` ({c['card_id']})：{c['executive_summary'][:90]}")

    pm_intel = _build_pm_intel_snapshot(feeds_dir)
    gt_snap = _build_google_trends_snapshot(feeds_dir)
    macro_brief = _build_daily_macro_brief_snapshot(feeds_dir)
    cap_news = _build_capital_news_snapshot(feeds_dir)
    nq_gamma = _build_nq_gamma_snapshot(feeds_dir)
    sentinel_snap = _build_intraday_sentinel_snapshot(feeds_dir)
    us_cal = _build_us_macro_calendar_snapshot(feeds_dir)

    # Pre-Market Focus: Overnight 5-source News + Google Trends + US Macro Calendar + 08:00/08:30 ET Liquidity + Asia SGE Premium
    if clean_edition in ("all", "pre_market"):
        if us_cal:
            today_evs = us_cal.get("today_events") or []
            up_high = us_cal.get("upcoming_high_events") or []
            if today_evs or up_high:
                lines.append(
                    f"\n**📅 今日美国核心经济数据雷区与预期（TE 日历 · {us_cal.get('day_et')}）：**"
                )
                for ev in today_evs[:5]:
                    star = "🔴3星" if ev.get("imp") == "high" else "🟡2星"
                    exp_s = ev.get("consensus") or ev.get("forecast") or "--"
                    prev_s = f"{ev.get('prev') or '--'}" + (f" (原:{ev['prevRev']})" if ev.get("prevRev") else "")
                    act_s = f" · 实值 `{ev['actual']}`" if ev.get("actual") else ""
                    lines.append(
                        f"- {star} `{ev.get('time_et') or ev.get('date')}` **{ev.get('title_en')}**（{ev.get('title_zh') or '-'}）：预期 `{exp_s}` · 前值 `{prev_s}`{act_s}"
                    )
                future_only = [e for e in up_high if e.get("date") != us_cal.get("day_et")]
                if future_only:
                    lines.append(
                        "- **未来 10 日重磅预警**："
                        + "；".join(f"`{e.get('date')}` {e.get('title_en')} (预期 {e.get('consensus') or '--'})" for e in future_only[:4])
                    )

        if cap_news and cap_news.get("top_items"):
            pdf_tag = " · PDF已归档" if cap_news.get("pdf_path") else ""
            lines.append(
                f"\n**🗞️ 隔夜 24h 资本市场 5 源新闻简报（{cap_news.get('date')} · 共 {cap_news.get('item_count', 0)} 条：英文 {cap_news.get('en_count', 0)} / 中文 {cap_news.get('cn_count', 0)}{pdf_tag}）：**"
            )
            for it in cap_news["top_items"][:5]:
                assets_s = ",".join((it.get("affected_assets") or ["MACRO"])[:3])
                lines.append(f"- `{it.get('source')}` [{assets_s}] {str(it.get('headline') or '')[:95]}")

        if gt_snap and gt_snap.get("top_items"):
            lines.append(
                f"\n**🔥 全球 Google Trends 财经热搜（{gt_snap.get('day')} · 命中 {gt_snap.get('finance_count', 0)} 条，观察池命中 {gt_snap.get('watchlist_hit_count', 0)} 条）：**"
            )
            for it in gt_snap["top_items"][:5]:
                wl = f" 🎯[{','.join(it['watchlist_hits'])}]" if it.get("watchlist_hits") else ""
                hl = f" — {it['top_headline'][:70]}" if it.get("top_headline") else ""
                lines.append(f"- `{it['keyword']}` ({it['geo']} · {it['traffic_raw']}){wl}{hl}")

        if clean_edition == "pre_market":
            # In pre-market, surface SOFR-IORB + Treasury/Macro calendar + Asia SGE premium cleanly
            if macro_brief:
                pbits = []
                if macro_brief.get("sofr_iorb_spread_bp") is not None:
                    pbits.append(f"SOFR-IORB `{int(macro_brief['sofr_iorb_spread_bp']):+d}bp` (连{macro_brief.get('sofr_iorb_run_days', 0)}日)")
                if macro_brief.get("dfii10") is not None:
                    pbits.append(f"10Y TIPS `{macro_brief['dfii10']:.2f}%`")
                if macro_brief.get("hy_oas") is not None:
                    pbits.append(f"HY OAS `{macro_brief['hy_oas']:.2f}%` (52w `{macro_brief.get('hy_pct_rank_52w', '--')}%`)")
                if pbits:
                    lines.append("\n**🏦 盘前美元流动性与利率锚（最新 FRED 观测）：**\n- " + " · ".join(pbits))
            if pm_intel and pm_intel.get("sge_prem_pct") is not None:
                lines.append(
                    f"\n**🌏 亚盘贵金属实物信号**：上金所 Au99.99 实时境内外溢价 `{pm_intel['sge_prem_pct']:+.2f}%` · 真金银比 `{pm_intel.get('true_gsr', '--')}`"
                )

    # Post-Close Focus: Radar Alerts + CBOE Gamma & Liquidity + NQ 0DTE Intraday + Full PM Intel & Angles
    if clean_edition in ("all", "post_close"):
        if radar_alerts:
            lines.append("\n**📡 收盘观察池雷达异动提醒：**")
            for ra in radar_alerts[:5]:
                icon = "🔴" if ra["status"] == "HIGH_RED" else "🟡"
                hold = " [已持仓]" if ra["is_holding"] else ""
                lines.append(f"- {icon} `{ra['symbol']}`{hold} ({ra['last_data_date'] or '无日期'})")

        if macro_brief:
            mbits = []
            if macro_brief.get("sofr_iorb_spread_bp") is not None:
                mbits.append(f"SOFR-IORB `{int(macro_brief['sofr_iorb_spread_bp']):+d}bp` (连{macro_brief.get('sofr_iorb_run_days', 0)}日)")
            if macro_brief.get("wresbal_T") is not None:
                mbits.append(f"准备金 `{macro_brief['wresbal_T']:.2f}T`")
            if macro_brief.get("hy_oas") is not None:
                mbits.append(f"HY OAS `{macro_brief['hy_oas']:.2f}%` (52w `{macro_brief.get('hy_pct_rank_52w', '--')}%`)")
            if macro_brief.get("gld_net_gamma_B") is not None:
                mbits.append(f"GLD Gamma `{macro_brief['gld_net_gamma_B']:+.2f}B`")
            if macro_brief.get("ndx_qqq_combined_gamma_B") is not None:
                mbits.append(f"NDX+QQQ Gamma `{macro_brief['ndx_qqq_combined_gamma_B']:+.2f}B`")
            if mbits:
                lines.append(
                    f"\n**🏦 美股盘后美元流动性与 CBOE 期权 Gamma（as-of {macro_brief.get('as_of_session')}）：**\n- " + " · ".join(mbits)
                )
            for sig in (macro_brief.get("risk_signals") or [])[:3]:
                lines.append(f"- 🧭 {sig}")

        if nq_gamma:
            zgl = nq_gamma.get("last_reliable_zgl") or {}
            zgl_s = f"末可靠ZGL `{zgl.get('level')}`" if zgl.get("level") is not None else "ZGL全节不可靠"
            pos_pct = round(float(nq_gamma["gamma_share_pos"]) * 100) if nq_gamma.get("gamma_share_pos") is not None else "--"
            iv_warn = " ⚠️临到期IV发散" if nq_gamma.get("iv_divergent") else ""
            lines.append(
                f"\n**⚡ NQ 0DTE 盘中净 Gamma（niubitrader 独立口径 · `{nq_gamma.get('session')}` · {nq_gamma.get('gamma_frames')} 帧 · 不变式{'通过' if nq_gamma.get('invariant_ok') else '异常'}{iv_warn}）：**\n"
                f"- 末帧 NQ `{nq_gamma.get('last_forward')}` · 正帧占比 `{pos_pct}%` · 日内翻转 `{nq_gamma.get('flips')}` 次 · 折 `{nq_gamma.get('contracts_equivalent')}` 张 NQ 等价 · {zgl_s}"
            )

        if pm_intel:
            bits = []
            if pm_intel.get("true_gsr") is not None:
                p_str = f" (250日分位 {pm_intel['true_gsr_pctile_250d']}%)" if pm_intel.get("true_gsr_pctile_250d") is not None else ""
                bits.append(f"真金银比 `{pm_intel['true_gsr']}`{p_str}")
            if pm_intel.get("cftc_gold_pctile_3y") is not None:
                bits.append(f"CFTC黄金COT `{pm_intel['cftc_gold_pctile_3y']}%`")
            if pm_intel.get("cftc_silver_pctile_3y") is not None:
                bits.append(f"白银COT `{pm_intel['cftc_silver_pctile_3y']}%`")
            if pm_intel.get("sge_prem_pct") is not None:
                bits.append(f"上金所溢价 `{pm_intel['sge_prem_pct']:+.2f}%`")
            if pm_intel.get("aisc_margin_pct") is not None:
                bits.append(f"金矿AISC安全垫 `{pm_intel['aisc_margin_pct']}%`")
            if bits:
                lines.append("\n**🪙 贵金属全栈底数速览：**\n- " + " · ".join(bits))
            for ang in (pm_intel.get("new_angles") or [])[:3]:
                lines.append(f"- 💡 {ang}")

        if us_cal:
            surprises = us_cal.get("recent_surprises") or []
            conflicts = us_cal.get("fred_conflicts") or []
            if surprises or conflicts:
                lines.append(
                    f"\n**📊 今日美国经济数据落地与超预期偏差回放（TE 日历 · {us_cal.get('day_et')}）：**"
                )
                for ev in surprises[:5]:
                    rev_s = f" · {ev['prev_revision_note']}" if ev.get("prev_revision_note") else ""
                    lines.append(
                        f"- **{ev.get('title_en')}**（{ev.get('title_zh') or '-'}）：实值 `{ev.get('actual')}` vs 预期 `{ev.get('consensus') or '--'}` · {ev.get('surprise_label')}{rev_s}"
                    )
                for cf in conflicts[:3]:
                    lines.append(f"- ⚠️ {cf.get('note')}")

        if sentinel_snap and sentinel_snap.get("today_alerts_count", 0) > 0:
            lines.append(
                f"\n**🚨 盘中哨兵当日异动回放（{sentinel_snap.get('day_et')} · 共 {sentinel_snap.get('today_alerts_count')} 条，P1 紧急 {sentinel_snap.get('today_p1_count')} 条）：**"
            )
            for al in (sentinel_snap.get("recent_alerts") or [])[-4:]:
                ic = "🔴" if al.get("severity") == "P1" else "🟡"
                lines.append(f"- {ic} `[{al.get('symbol')}]` {al.get('title')}")

    return {
        "edition": clean_edition,
        "counts": {
            "awaiting_dispatch": len(awaiting_list),
            "pending_cards": len(pending_list),
            "running_runs": running_cnt,
            "queued_runs": queued_cnt,
            "watchlist_total": len(watchlist_items),
            "red_alerts": len(red_items),
            "yellow_alerts": len(yellow_items),
        },
        "awaiting_dispatch": awaiting_list,
        "pending_cards": pending_list,
        "radar_alerts": radar_alerts,
        "pm_intel_snapshot": pm_intel,
        "google_trends_snapshot": gt_snap,
        "daily_macro_brief_snapshot": macro_brief,
        "capital_news_snapshot": cap_news,
        "nq_gamma_snapshot": nq_gamma,
        "intraday_sentinel_snapshot": sentinel_snap,
        "us_macro_calendar_snapshot": us_cal,
        "recent_lessons": [
            {"symbol": ls.symbol, "lesson_type": ls.lesson_type, "lesson_text": ls.lesson_text}
            for ls in recent_lessons
        ],
        "delivery_schedule": DELIVERY_SCHEDULE,
        "summary_markdown": "\n".join(lines),
    }


def deliver_scheduled_briefing(
    db: Session,
    edition: str,
    feeds_dir: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """Archive a scheduled Pre-Market or Post-Close briefing to disk, log to SecretaryMessage, and push IM if enabled."""
    clean_edition = "pre_market" if str(edition).lower() == "pre_market" else "post_close"
    briefing = build_executive_briefing(db, edition=clean_edition, feeds_dir=feeds_dir)
    md = briefing["summary_markdown"]

    now_et = datetime.now(ZoneInfo("America/New_York"))
    day_et = now_et.strftime("%Y-%m-%d")
    base_feeds = Path(feeds_dir) if feeds_dir is not None else Path(settings.user_feeds_dir)
    out_dir = base_feeds / "reports" / "secretary_briefings"
    out_dir.mkdir(parents=True, exist_ok=True)

    dated_path = out_dir / f"{clean_edition}_{day_et}.md"
    latest_path = out_dir / f"latest_{clean_edition}.md"
    header = f"<!-- delivered_at_et: {now_et.isoformat()} | edition: {clean_edition} -->\n\n"
    for target in (dated_path, latest_path):
        tmp = target.with_suffix(".md.tmp")
        tmp.write_text(header + md + "\n", encoding="utf-8")
        os.replace(tmp, target)

    title = (
        f"🌅 Solo AI Risk Desk · 美股开盘前晨报 ({day_et})"
        if clean_edition == "pre_market"
        else f"🌆 Solo AI Risk Desk · 美股收盘后复盘简报 ({day_et})"
    )
    push_res = dispatch_event_notification(db, "scheduled_briefing", title, md)
    db.add(
        SecretaryMessage(
            role="assistant",
            content=md,
            actions_taken=[
                {
                    "tool": "scheduled_briefing_delivery",
                    "status": "ok",
                    "detail": f"edition={clean_edition}, file={dated_path.name}, im_pushed={bool(push_res)}",
                }
            ],
            guardrail_triggered=False,
        )
    )
    db.commit()
    return {
        "ok": True,
        "edition": clean_edition,
        "day_et": day_et,
        "archive_path": str(dated_path),
        "latest_path": str(latest_path),
        "im_dispatched": bool(push_res),
    }


def _persist_exchange(
    db: Session,
    user_message: str,
    assistant_reply: str,
    actions_taken: List[Dict[str, Any]],
    guardrail_triggered: bool = False,
) -> None:
    db.add(SecretaryMessage(role="user", content=user_message, actions_taken=[], guardrail_triggered=False))
    db.add(
        SecretaryMessage(
            role="assistant",
            content=assistant_reply,
            actions_taken=actions_taken,
            guardrail_triggered=guardrail_triggered,
        )
    )
    db.commit()


async def handle_secretary_chat(
    message: str,
    db: Session,
    runner: Any,
    background_tasks: Any = None,
) -> Dict[str, Any]:
    """Process a natural-language Founder instruction with safe tool execution and HITL guardrails."""
    clean_msg = (message or "").strip()
    if not clean_msg:
        raise ValueError("指令内容不能为空")

    # 1. Strict guardrail check for protected actions
    guard_reply = _check_protected_guardrail(clean_msg)
    if guard_reply is not None:
        _persist_exchange(db, clean_msg, guard_reply, [], guardrail_triggered=True)
        return {
            "reply": guard_reply,
            "actions_taken": [],
            "guardrail_triggered": True,
        }

    actions: List[Dict[str, Any]] = []
    symbols = _extract_symbols(clean_msg)
    low = clean_msg.lower()
    reply_parts: List[str] = []

    # 2. Safe tool routing (works both offline and with Live LLM)
    # 2a. Manage watchlist (add / remove / toggle holding)
    if any(k in clean_msg for k in ("加入观察池", "添加观察池", "加到观察池", "新增观察", "关注")):
        if symbols:
            sym = symbols[0]
            ac = _detect_asset_class(clean_msg, db, sym)
            hz = _detect_horizon(clean_msg, db, sym)
            is_holding = "持仓" in clean_msg
            existing = db.query(WatchlistItem).filter_by(symbol=sym).first()
            if existing is None:
                db.add(
                    WatchlistItem(
                        symbol=sym,
                        asset_class=ac.value,
                        horizon_tag=hz.value,
                        display_name=sym,
                        is_holding=is_holding,
                    )
                )
                db.commit()
                actions.append({"tool": "manage_watchlist", "status": "ok", "detail": f"已添加 {sym} ({ac.value})"})
                reply_parts.append(f"✅ 已将 **{sym}**（{ac.value} / {hz.value}）加入观察池。")
            else:
                actions.append({"tool": "manage_watchlist", "status": "exists", "detail": f"{sym} 已在观察池中"})
                reply_parts.append(f"ℹ️ **{sym}** 已在观察池中（类别：{existing.asset_class}，周期：{existing.horizon_tag}）。")
        else:
            reply_parts.append("请告诉我具体的美股/ETF 代码（例如：`帮我把 NVDA 加入观察池`）。")

    elif any(k in clean_msg for k in ("移出观察池", "移除观察池", "删除观察池")):
        if symbols:
            sym = symbols[0]
            existing = db.query(WatchlistItem).filter_by(symbol=sym).first()
            if existing is not None:
                db.delete(existing)
                db.commit()
                actions.append({"tool": "manage_watchlist", "status": "ok", "detail": f"已移出 {sym}"})
                reply_parts.append(f"✅ 已将 **{sym}** 从观察池移除。")
            else:
                reply_parts.append(f"观察池中未找到 **{sym}**。")

    # 2a-pm. Secretary default ownership: PM full-stack intel sync, quarterly CB/AISC updates & fresh-angle synthesis
    is_pm_sync_req = any(
        k in clean_msg
        for k in ("同步贵金属", "刷新贵金属", "更新贵金属", "贵金属情报", "贵金属底数", "同步金银", "刷新金银")
    )
    cb_match = re.search(r"央行(?:净)?购金[^\d]{0,12}(\d+(?:\.\d+)?)\s*吨?", clean_msg)
    aisc_match = re.search(r"aisc[^\d]{0,12}(\d+(?:\.\d+)?)", clean_msg, flags=re.IGNORECASE)
    qtr_match = re.search(r"(20\d{2}Q[1-4])", clean_msg.upper())
    if is_pm_sync_req or cb_match or aisc_match:
        feeds_dir = getattr(runner, "feeds_dir", None) or settings.user_feeds_dir
        pm_adapter = PmIntelFeedsAdapter(feeds_dir=feeds_dir)
        overrides: Dict[str, Any] = {}
        if cb_match:
            overrides["cb_ytd_tonnes"] = float(cb_match.group(1))
        if aisc_match:
            overrides["aisc_usd_oz"] = float(aisc_match.group(1))
        if qtr_match:
            overrides["as_of_quarter"] = qtr_match.group(1)

        sync_res = await asyncio.to_thread(
            pm_adapter.sync_now,
            include_yahoo=is_pm_sync_req,
            include_cftc=is_pm_sync_req,
            include_sge=is_pm_sync_req,
            fundamentals_overrides=overrides or None,
        )
        pm_snap = _build_pm_intel_snapshot(feeds_dir)
        actions.append(
            {
                "tool": "sync_pm_intel_feeds",
                "status": "ok" if sync_res.get("ok") else "partial",
                "detail": f"full_sync={is_pm_sync_req}, overrides={list(overrides.keys())}",
            }
        )
        sec_lines = ["🪙 **首席执行秘书 · 贵金属数据更新与增量新视角简报**"]
        if is_pm_sync_req:
            y_cnt = (sync_res.get("yahoo_cross_asset") or {}).get("synced_count", 0)
            c_ok = (sync_res.get("cftc_cot") or {}).get("ok", False)
            s_ok = (sync_res.get("sge_au9999") or {}).get("ok", False)
            sec_lines.append(
                f"- **数据刷新结果**：跨资产/外汇/真金银比已同步 `{y_cnt}` 项 · CFTC COT `{'成功' if c_ok else '异常'}` · 上金所 Au99.99 `{'成功' if s_ok else '异常'}`"
            )
        if overrides:
            upd_desc = "、".join(f"{k}={v}" for k, v in overrides.items())
            sec_lines.append(f"- **季度基本面已落盘更新**：`{upd_desc}`（已自动重算金矿 AISC 实时盈利安全垫）")
        if pm_snap:
            kpi = []
            if pm_snap.get("true_gsr") is not None:
                kpi.append(f"真金银比 `{pm_snap['true_gsr']}`（250日分位 `{pm_snap.get('true_gsr_pctile_250d', '--')}%`）")
            if pm_snap.get("cftc_gold_pctile_3y") is not None:
                kpi.append(f"CFTC黄金COT `{pm_snap['cftc_gold_pctile_3y']}%` / 白银 `{pm_snap.get('cftc_silver_pctile_3y', '--')}%`")
            if pm_snap.get("sge_prem_pct") is not None:
                kpi.append(f"上金所溢价 `{pm_snap['sge_prem_pct']:+.2f}%`")
            if pm_snap.get("aisc_margin_pct") is not None:
                kpi.append(f"金矿AISC安全垫 `{pm_snap['aisc_margin_pct']}%`（基准 `${pm_snap.get('aisc_usd_oz')}/oz`）")
            if kpi:
                sec_lines.append("- **最新核心底数**：" + " · ".join(kpi))
            if pm_snap.get("new_angles"):
                sec_lines.append("\n**💡 新数据带来的新角度与观点：**")
                for idx_a, ang in enumerate(pm_snap["new_angles"], 1):
                    sec_lines.append(f"{idx_a}. {ang}")
        sec_lines.append("\n**🎯 秘书建议下一步**：如需据此深度验证，可直接回复「深度体检 GLD / SLV / GDX」，我按四道验收门禁为您推进。")
        reply_parts.append("\n".join(sec_lines))

    # 2a-gt. Secretary default ownership: Google Trends global finance hotspot refresh
    if any(k in low for k in ("google trends", "谷歌热搜", "全球财经热搜", "财经热点日报", "trends")):
        feeds_dir = getattr(runner, "feeds_dir", None) or settings.user_feeds_dir
        wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
        wl_terms = {w.symbol: (w.display_name or w.symbol) for w in wl_rows}
        gt_adapter = GoogleTrendsFinanceAdapter(feeds_dir=feeds_dir)
        gt_res = await asyncio.to_thread(gt_adapter.sync_now, None, wl_terms)
        actions.append(
            {
                "tool": "google_trends_finance",
                "status": "ok" if gt_res.get("ok") else "error",
                "detail": f"finance={gt_res.get('finance_count', 0)}, watchlist_hits={gt_res.get('watchlist_hit_count', 0)}",
            }
        )
        if gt_res.get("ok"):
            gt_lines = [
                f"🔥 **首席执行秘书 · 全球 Google Trends 财经热点简报（{gt_res.get('day')}）**",
                f"- 已扫描 {len(gt_res.get('geos_succeeded') or [])} 个核心金融市场，命中 **{gt_res.get('finance_count', 0)}** 条财经热词（观察池命中 **{gt_res.get('watchlist_hit_count', 0)}** 条）。",
            ]
            for idx_g, it in enumerate((gt_res.get("items") or [])[:6], 1):
                wl = f" 🎯[{','.join(it.get('watchlist_hits') or [])}]" if it.get("watchlist_hits") else ""
                gt_lines.append(f"{idx_g}. **{it['keyword']}** ({it['geo']} · {it['traffic_raw']}){wl} — {'；'.join((it.get('evidence') or [])[:2])}")
            reply_parts.append("\n".join(gt_lines))
        else:
            reply_parts.append(f"⚠️ 全球 Google Trends 抓取暂时失败（{gt_res.get('error')}），已安全保留上次缓存。")

    # 2a-macro. Secretary default ownership: US Daily Market & Macro Liquidity Brief refresh
    if any(k in low for k in ("每日简报", "流动性简报", "市场复盘", "cboe gamma", "sofr", "财政日历", "宏观日历")):
        feeds_dir = getattr(runner, "feeds_dir", None) or settings.user_feeds_dir
        mb_adapter = DailyMacroBriefAdapter(feeds_dir=feeds_dir)
        force_mb = any(k in clean_msg for k in ("刷新", "更新", "同步", "重跑")) or not (mb_adapter.raw_dir / "brief_data.json").exists()
        if force_mb:
            mb_sync = await asyncio.to_thread(mb_adapter.sync_now)
            actions.append(
                {
                    "tool": "daily_macro_brief",
                    "status": "ok" if mb_sync.get("ok") else "partial",
                    "detail": f"as_of={mb_sync.get('as_of_session')}, fred_mirrored={mb_sync.get('fred_mirrored_count', 0)}",
                }
            )
        mb_snap = _build_daily_macro_brief_snapshot(feeds_dir)
        if mb_snap:
            mb_lines = [
                f"🏦 **首席执行秘书 · 美股盘后美元流动性与 CBOE Gamma 简报（as-of {mb_snap.get('as_of_session')}）**",
                f"- **货币市场与信用**：SOFR `{mb_snap.get('sofr')}` / IORB `{mb_snap.get('iorb')}`（利差 `{mb_snap.get('sofr_iorb_spread_bp')}bp`）· 准备金 `{mb_snap.get('wresbal_T'):.2f}T` · TGA `{mb_snap.get('tga_T'):.2f}T` · HY OAS `{mb_snap.get('hy_oas')}%`（52w `{mb_snap.get('hy_pct_rank_52w')}%`）"
                if mb_snap.get("wresbal_T") is not None and mb_snap.get("tga_T") is not None
                else f"- **货币市场与信用**：SOFR-IORB `{mb_snap.get('sofr_iorb_spread_bp')}bp` · HY OAS `{mb_snap.get('hy_oas')}%`",
                f"- **做市商 Gamma**：GLD `{mb_snap.get('gld_net_gamma_B')}B`（翻转位 `{mb_snap.get('gld_flips')}`）· NDX+QQQ 合并 `{mb_snap.get('ndx_qqq_combined_gamma_B')}B` · 20日 QQQ-GLD 相关性 `{mb_snap.get('qqq_gld_corr_20d')}`",
            ]
            for sig in (mb_snap.get("risk_signals") or [])[:4]:
                mb_lines.append(f"- 🧭 {sig}")
            reply_parts.append("\n".join(mb_lines))
        else:
            reply_parts.append("⚠️ 美股流动性与 CBOE Gamma 简报暂未生成缓存，请稍后重试刷新。")

    # 2a-capnews. Secretary default ownership: 5-source 24h capital market news + dynamic PDF
    if any(k in low for k in ("24小时新闻", "资本市场新闻", "kitco", "finpanel", "财经新闻简报", "英文财经新闻")):
        feeds_dir = getattr(runner, "feeds_dir", None) or settings.user_feeds_dir
        wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
        wl_terms = {w.symbol: (w.display_name or w.symbol) for w in wl_rows}
        cn_adapter = CapitalMarketNewsAdapter(feeds_dir=feeds_dir)
        cn_res = await asyncio.to_thread(cn_adapter.sync_now, wl_terms)
        actions.append(
            {
                "tool": "capital_market_news",
                "status": "ok" if cn_res.get("ok") else "error",
                "detail": f"items={cn_res.get('item_count', 0)}, pdf={bool(cn_res.get('pdf_path'))}",
            }
        )
        if cn_res.get("ok"):
            cn_lines = [
                f"🗞️ **首席执行秘书 · 过去 24 小时资本市场新闻汇总（{cn_res.get('date')} · 零方向判断）**",
                f"- 已聚合 `{', '.join(cn_res.get('sources_succeeded') or [])}` 共 **{cn_res.get('item_count', 0)}** 条（英文 `{cn_res.get('en_count', 0)}` / 中文 `{cn_res.get('cn_count', 0)}`）。",
            ]
            if cn_res.get("pdf_path"):
                cn_lines.append(f"- 📄 动态日期 A4 PDF 已归档：`{cn_res['pdf_path']}`")
            for idx_c, it in enumerate((cn_res.get("items") or [])[:8], 1):
                a_s = ",".join((it.get("affected_assets") or ["MACRO"])[:3])
                cn_lines.append(f"{idx_c}. `{it['source']}` [{a_s}] **{it['headline']}**")
            reply_parts.append("\n".join(cn_lines))
        else:
            reply_parts.append(f"⚠️ 5 源资本市场新闻抓取失败（{cn_res.get('error')}），已保留上次缓存。")

    # 2a-nqg. Secretary default ownership: NQ 0DTE intraday gamma/vanna/charm/ZGL (niubitrader)
    if any(k in low for k in ("nq gamma", "niubitrader", "0dte", "zgl", "净gamma", "净 gamma", "净暴露")):
        feeds_dir = getattr(runner, "feeds_dir", None) or settings.user_feeds_dir
        nq_adapter = NqGammaBriefAdapter(feeds_dir=feeds_dir)
        force_nq = any(k in clean_msg for k in ("刷新", "更新", "同步", "重跑")) or not (nq_adapter.reports_dir / "latest.json").exists()
        nq_data = await asyncio.to_thread(nq_adapter.sync_now) if force_nq else nq_adapter.load_latest()
        actions.append(
            {
                "tool": "nq_gamma_brief",
                "status": "ok" if nq_data.get("ok") else "error",
                "detail": f"session={nq_data.get('session')}, frames={nq_data.get('gamma_frames')}",
            }
        )
        if nq_data.get("ok"):
            nq_lines = [
                f"⚡ **首席执行秘书 · NQ 0DTE 盘中净暴露摘要（`{nq_data.get('session')}` · niubitrader 独立口径）**"
            ]
            for dln in (nq_data.get("digest_lines") or [])[:10]:
                nq_lines.append(f"- {dln}")
            nq_lines.append(f"- ⚠️ {nq_data.get('methodology_guard', '')}")
            reply_parts.append("\n".join(nq_lines))
        else:
            reply_parts.append(f"⚠️ NQ Gamma 简报获取异常（{nq_data.get('fatal') or nq_data.get('error')}）。")

    # 2a-sentinel. Secretary default ownership: 0.5 Intraday Market Sentinel (20-min RTH patrol)
    if any(k in clean_msg for k in ("盘中异动", "盘中哨兵", "盘中巡逻", "盯盘", "突发异动")):
        feeds_dir = getattr(runner, "feeds_dir", None) or settings.user_feeds_dir
        wl_rows = db.query(WatchlistItem).filter_by(enabled=True).all()
        wl_payload = [
            {"symbol": w.symbol, "display_name": w.display_name, "asset_class": w.asset_class, "is_holding": bool(w.is_holding)}
            for w in wl_rows
        ]
        s_adapter = IntradaySentinelAdapter(feeds_dir=feeds_dir)
        force_s = any(k in clean_msg for k in ("巡逻", "刷新", "立即", "查一下", "盯盘")) or not (s_adapter.reports_dir / "latest.json").exists()
        s_res = await asyncio.to_thread(s_adapter.patrol_now, wl_payload) if force_s else s_adapter.load_latest()
        actions.append(
            {
                "tool": "intraday_sentinel",
                "status": "ok" if s_res.get("ok") else "error",
                "detail": f"quotes={s_res.get('quotes_count', 0)}, new_alerts={s_res.get('new_alerts_count', 0)}",
            }
        )
        if s_res.get("ok"):
            s_lines = [
                f"🚨 **0.5 号位盘中异动哨兵（{s_res.get('patrol_time_et')} · 20 分钟巡逻周期）**",
                f"- 实时行情覆盖 `{s_res.get('quotes_count', 0)}` 标的 · 突发快讯源 `{', '.join(s_res.get('news_sources_ok') or [])}` · 当日累计告警 `{s_res.get('today_alerts_count', 0)}` 条（P1 紧急 `{s_res.get('today_p1_count', 0)}` 条）。",
            ]
            nq_l = s_res.get("nq_0dte_live") or {}
            if nq_l.get("available"):
                s_lines.append(
                    f"- ⚡ **NQ 0DTE 盘中实时帧**（独立口径）：fwd `{nq_l.get('current_forward')}` · 净 Gamma `{float(nq_l.get('net_gamma_usd') or 0)/1e6:+.2f}M` · 状态 `{nq_l.get('regime')}`"
                )
            alerts_show = (s_res.get("today_alerts") or [])[-6:]
            if alerts_show:
                for al in alerts_show:
                    ic = "🔴" if al.get("severity") == "P1" else "🟡"
                    s_lines.append(f"- {ic} `[{al.get('symbol')}]` **{al.get('title')}** — {al.get('detail')}")
            else:
                s_lines.append("- ✅ 盘中平稳，当前无触发硬阈值的异常波动或黑天鹅突发新闻。")
            reply_parts.append("\n".join(s_lines))
        else:
            reply_parts.append(f"⚠️ 盘中哨兵暂未获取到有效数据（{s_res.get('error')}）。")

    # 2b. Fetch online market data
    if any(k in clean_msg for k in ("拉取行情", "拉行情", "更新行情", "更新数据", "拉取")) and symbols:
        sym = symbols[0]
        ac = _detect_asset_class(clean_msg, db, sym)
        provider = UserFeedDataProvider(settings.user_feeds_dir, db_session=db, auto_fetch=True)
        res = await asyncio.to_thread(provider.ensure_market_data, sym, ac, None, True)
        actions.append({"tool": "fetch_market_data", "status": "ok" if res.get("fetched") else "skipped", "detail": f"{sym}: {res.get('source')} ({res.get('rows')}行)"})
        if res.get("fetched"):
            reply_parts.append(f"🌐 已为您拉取 **{sym}** 最新日线行情（来源：`{res['source']}`，共 {res['rows']} 条，最新 `{res.get('last_bar_date')}`）。")
        else:
            reply_parts.append(f"⚠️ 未能拉取 **{sym}** 新行情（原因：`{res.get('reason')}`）。")

    # 2c. Run lightweight radar
    if any(k in clean_msg for k in ("跑雷达", "运行雷达", "轻量雷达", "全池扫描", "扫描观察池")):
        target_syms = symbols or None
        radar_res = await runner.run_radar(symbols=target_syms)
        actions.append({"tool": "run_light_radar", "status": "ok", "detail": f"已扫描 {len(radar_res)} 只标的"})
        red_n = sum(1 for x in radar_res if x.get("radar_status") == "HIGH_RED")
        yel_n = sum(1 for x in radar_res if x.get("radar_status") == "MEDIUM_YELLOW")
        reply_parts.append(f"📡 轻量雷达已完成扫描（共 {len(radar_res)} 只：🔴红灯 {red_n} · 🟡黄灯 {yel_n}）。")

    # 2d. Trigger deep dive (ALWAYS defaults to require_dispatch_confirm=True for founder gate!)
    if any(k in clean_msg for k in ("深度体检", "深检", "深度分析", "体检")) and symbols:
        sym = symbols[0]
        ac = _detect_asset_class(clean_msg, db, sym)
        hz = _detect_horizon(clean_msg, db, sym)
        try:
            run_id = await asyncio.to_thread(
                runner.create_deep_dive_run,
                symbol=sym,
                asset_class=ac,
                horizon=hz,
                focus_note=f"创始人秘书代发起：{clean_msg[:120]}",
                require_dispatch_confirm=True,
            )
            if background_tasks is not None:
                background_tasks.add_task(runner.execute_deep_dive_run, run_id)
            else:
                await runner.execute_deep_dive_run(run_id)
            actions.append({"tool": "trigger_deep_dive", "status": "ok", "detail": f"{sym} -> {run_id} (含编组确认门禁)"})
            reply_parts.append(
                f"🚀 已为 **{sym}**（{ac.value} / {hz.value}）发起深度体检（任务号 `{run_id}`）。\n"
                f"任务已默认开启 **⏸️ 第 1→2 部门编组确认门禁**：跑完量化与调度官后将暂停并呈报编组草案，等您确认微调后再放行第 2~5 部门。"
            )
        except DuplicateRunError as exc:
            actions.append({"tool": "trigger_deep_dive", "status": "duplicate", "detail": str(exc)})
            reply_parts.append(f"⏳ {exc}")

    # 2e. Push current executive briefing to IM webhooks
    if any(k in clean_msg for k in ("推送简报", "发到钉钉", "发到企微", "推送到群", "发送汇报")):
        briefing = build_executive_briefing(db)
        push_res = await asyncio.to_thread(
            dispatch_event_notification,
            db,
            "manual",
            "💼 创始人秘书 · 实时公司态势汇报",
            briefing["summary_markdown"],
        )
        actions.append({"tool": "push_briefing", "status": "ok" if push_res else "no_channel", "detail": str(push_res)})
        if push_res:
            reply_parts.append("📨 已将最新公司态势简报推送至已配置的 IM 通道。")
        else:
            reply_parts.append("ℹ️ 尚未配置企业微信或钉钉 Webhook，请前往「⚙️ 红线与系统配置」填写后即可一键推送。")

    # 2e-sched. Pre-market / Post-close edition briefing & delivery schedule
    if any(k in clean_msg for k in ("开盘前简报", "盘前晨报", "盘前简报")):
        briefing = build_executive_briefing(db, edition="pre_market", feeds_dir=getattr(runner, "feeds_dir", None))
        actions.append({"tool": "get_briefing", "status": "ok", "detail": "edition=pre_market"})
        reply_parts.append(briefing["summary_markdown"])
    elif any(k in clean_msg for k in ("收盘简报", "盘后简报", "盘后复盘", "晚报")):
        briefing = build_executive_briefing(db, edition="post_close", feeds_dir=getattr(runner, "feeds_dir", None))
        actions.append({"tool": "get_briefing", "status": "ok", "detail": "edition=post_close"})
        reply_parts.append(briefing["summary_markdown"])
    elif any(k in clean_msg for k in ("投送时刻表", "数据时间表", "推送计划", "简报时间")):
        sched_lines = ["🗓️ **Solo AI Risk Desk · 首席执行秘书分时段数据与投送时刻表**"]
        for row in DELIVERY_SCHEDULE:
            sched_lines.append(f"- **{row['phase']}**（{row['time_et']} / {row['time_bj']}）：{row['data_scope']} → *{row['delivery']}*")
        actions.append({"tool": "get_delivery_schedule", "status": "ok", "detail": f"{len(DELIVERY_SCHEDULE)} slots"})
        reply_parts.append("\n".join(sched_lines))

    # 2f. Query specific card / symbol details or executive briefing
    if not reply_parts:
        briefing = build_executive_briefing(db)
        if symbols:
            sym = symbols[0]
            card = (
                db.query(RiskCard)
                .filter_by(symbol=sym)
                .order_by(RiskCard.created_at.desc())
                .first()
            )
            wl_item = db.query(WatchlistItem).filter_by(symbol=sym).first()
            actions.append({"tool": "get_symbol_detail", "status": "ok", "detail": f"查询 {sym}"})
            if card:
                cp = card.card_payload or {}
                reply_parts.append(
                    f"📄 **{sym} 最新体检卡（`{card.card_id}` · {card.ai_rating} · {card.status}）**\n"
                    f"- **综合结论**：{cp.get('executive_summary', '暂无')}\n"
                    f"- **硬红线**：{len(cp.get('red_vetoes') or [])} 条 | **黄灯警戒**：{len(cp.get('yellow_alerts') or [])} 条\n"
                    f"- **数据日期**：{cp.get('last_bar_date') or '--'}"
                )
            elif wl_item:
                s = wl_item.last_radar_summary or {}
                reply_parts.append(
                    f"📡 **{sym} 观察池雷达状态**：{wl_item.last_radar_status or '待巡检'}（数据日期：{wl_item.last_data_date or '无'}）\n"
                    f"- 20D波动率：`{s.get('vol20', '--')}%` | MDD：`{s.get('mdd', '--')}%` | 95%VaR：`{s.get('var95', '--')}%`"
                )
            else:
                reply_parts.append(f"目前库中暂无 **{sym}** 的观察池或体检卡记录。您可以直接对我说：`把 {sym} 加入观察池` 或 `对 {sym} 发起深度体检`。")
        elif any(k in low for k in ("简报", "汇报", "近况", "待审", "总结", "早报", "晚报", "状态", "汇总")):
            actions.append({"tool": "get_company_briefing", "status": "ok", "detail": "汇总实时态势"})
            reply_parts.append("💼 **创始人实时简报**\n\n" + briefing["summary_markdown"])
        else:
            # Free-form Q&A: use live LLM if configured, else deterministic briefing + guidance
            router = getattr(runner, "router", None) or LLMRouter()
            if router.is_live_configured():
                sys_prompt = (
                    "你是 1 人 AI 风控公司的【创始人专属秘书（双向大管家）】。"
                    "请基于下方真实公司态势数据，用简明、专业的高管汇报口吻回答创始人问题。"
                    "严禁编造不存在的标的代码、卡号或数字；涉及终审签发与修改风控红线必须提醒由创始人本人确认。"
                )
                user_payload = {
                    "founder_message": clean_msg,
                    "company_briefing": briefing,
                }
                res_obj, _ = await router.generate_structured(
                    tier=ModelTier.FAST,
                    system_prompt=sys_prompt,
                    user_prompt=json.dumps(user_payload, ensure_ascii=False),
                    schema_cls=_SecretaryReplySchema,
                    fallback_fn=lambda: _SecretaryReplySchema(
                        reply="💼 收到！这是当前公司最新态势：\n\n" + briefing["summary_markdown"]
                    ),
                )
                actions.append({"tool": "get_company_briefing", "status": "ok", "detail": "AI 综合答复"})
                reply_parts.append(res_obj.reply)
            else:
                actions.append({"tool": "get_company_briefing", "status": "ok", "detail": "离线态势汇总"})
                reply_parts.append(
                    "💼 **当前公司态势汇报**\n\n"
                    + briefing["summary_markdown"]
                    + "\n\n---\n您可以直接对我下达指令，例如：`把 NVDA 加入观察池`、`拉取 INTC 行情`、`跑一遍轻量雷达`、`对 AAPL 发起深度体检`、`推送简报到群`。"
                )

    final_reply = "\n\n".join(reply_parts)
    _persist_exchange(db, clean_msg, final_reply, actions, guardrail_triggered=False)
    return {
        "reply": final_reply,
        "actions_taken": actions,
        "guardrail_triggered": False,
    }
