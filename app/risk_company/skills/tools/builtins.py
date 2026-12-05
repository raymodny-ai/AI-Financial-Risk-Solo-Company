"""Built-in read-only analytical tools for macro calendar and portfolio correlation lookup."""
from datetime import date, timedelta
from typing import Any, Dict, List

from pydantic import BaseModel, Field

from app.risk_company.agents.schemas import ToolEvidence
from app.risk_company.data_providers.provider import count_xnys_sessions_between
from app.risk_company.skills.tools.base import ReadOnlyTool
from app.risk_company.skills.tools.registry import TOOL_REGISTRY


class MacroCalendarArgs(BaseModel):
    """Arguments for macro_calendar_lookup tool."""

    days_ahead: int = Field(default=30, ge=1, le=180, description="向后检索的日历天数窗口")


class MacroCalendarLookupTool(ReadOnlyTool):
    """Read-only lookup of upcoming macro risk events from the current market data bundle."""

    name = "macro_calendar_lookup"
    description = "只读检索当前标的未来指定天数内的一级/二级宏观事件日历及最近倒计时交易日数。"
    args_schema = MacroCalendarArgs
    timeout_sec = 5.0
    cache_ttl_sec = 900

    async def run(self, args: MacroCalendarArgs, state: Dict[str, Any]) -> ToolEvidence:
        sym = str(state.get("symbol") or "UNKNOWN").upper()
        as_of_raw = state.get("as_of_date")
        eff_date = date.fromisoformat(as_of_raw) if as_of_raw else date.today()
        cutoff = eff_date + timedelta(days=args.days_ahead)

        events: List[Dict[str, Any]] = []
        bundle = state.get("_bundle")
        if bundle is not None:
            for ev in bundle.macro_events:
                events.append(
                    {
                        "date": ev.date.isoformat(),
                        "title": ev.title,
                        "impact_level": ev.impact_level,
                    }
                )
        else:
            bmeta = state.get("bundle_meta") or {}
            events.extend(bmeta.get("macro_events") or [])

        high_events: List[Dict[str, Any]] = []
        upcoming_all: List[Dict[str, Any]] = []
        nearest_high_days: int | None = None
        for ev in events:
            try:
                ev_date = date.fromisoformat(str(ev.get("date")))
            except Exception:
                continue
            if eff_date <= ev_date <= cutoff:
                upcoming_all.append(ev)
                if str(ev.get("impact_level", "")).upper() == "HIGH":
                    high_events.append(ev)
                    sess_days = count_xnys_sessions_between(eff_date, ev_date)
                    if nearest_high_days is None or sess_days < nearest_high_days:
                        nearest_high_days = sess_days

        titles = "；".join(str(e.get("title", "")) for e in high_events[:3]) or "无一级宏观窗口"
        metrics: Dict[str, float] = {
            "upcoming_total": float(len(upcoming_all)),
            "high_impact_count": float(len(high_events)),
        }
        if nearest_high_days is not None:
            metrics["nearest_high_sessions"] = float(nearest_high_days)
        return ToolEvidence(
            doc_id=f"tool:macro_calendar:{sym}",
            tool_name=self.name,
            summary=f"未来 {args.days_ahead} 天内共 {len(upcoming_all)} 条宏观事件，其中 HIGH 级别 {len(high_events)} 条（{titles}）。",
            metrics=metrics,
        )


class PortfolioCorrArgs(BaseModel):
    """Arguments for portfolio_corr_check tool."""

    window: int = Field(default=60, ge=15, le=250, description="相关性滚动窗口（交易日）")


class PortfolioCorrCheckTool(ReadOnlyTool):
    """Read-only lookup of portfolio correlation & same-asset-class concentration metrics."""

    name = "portfolio_corr_check"
    description = "只读查询当前标的与已有持仓的滚动相关性最大值、最相关持仓标的及同类别持仓数量。"
    args_schema = PortfolioCorrArgs
    timeout_sec = 5.0
    cache_ttl_sec = 900

    async def run(self, args: PortfolioCorrArgs, state: Dict[str, Any]) -> ToolEvidence:
        sym = str(state.get("symbol") or "UNKNOWN").upper()
        snap = state.get("quant_snapshot") or {}
        metrics_dict = snap.get("metrics") or {}

        max_corr = (metrics_dict.get("Q-PORT-MAX-CORR") or {}).get("value")
        same_cnt = (metrics_dict.get("Q-PORT-SAME-CLASS-CNT") or {}).get("value")
        most_sym = snap.get("most_correlated_symbol") or "无"

        out_metrics: Dict[str, float] = {
            "same_asset_class_count": float(same_cnt) if same_cnt is not None else 0.0,
        }
        if max_corr is not None:
            out_metrics["max_holding_corr"] = float(max_corr)

        corr_desc = f"{float(max_corr):.3f}" if max_corr is not None else "暂无"
        return ToolEvidence(
            doc_id=f"tool:portfolio_corr:{sym}",
            tool_name=self.name,
            summary=f"{sym} ({args.window}D参考) 与既有持仓最高相关性为 {corr_desc}（最相关标的：{most_sym}），同类别已持仓 {int(out_metrics['same_asset_class_count'])} 只。",
            metrics=out_metrics,
        )


TOOL_REGISTRY.register(MacroCalendarLookupTool())
TOOL_REGISTRY.register(PortfolioCorrCheckTool())
