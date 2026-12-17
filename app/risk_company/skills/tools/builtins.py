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


class PmRegimeArgs(BaseModel):
    """Arguments for pm_regime_diagnostics tool."""

    include_structure_check: bool = Field(default=True, description="是否包含底层实物/期货/杠杆结构风险诊断")


class PmRegimeDiagnosticsTool(ReadOnlyTool):
    """Deterministic regime classifier for Precious Metals ETFs (real rates vs de-dollarization vs pulse overheat)."""

    name = "pm_regime_diagnostics"
    description = "只读诊断贵金属 ETF 当前宏观驱动 Regime（实际利率主导/去美元化避险/白银工业高波/脉冲过热）及金银比均值回归状态。"
    args_schema = PmRegimeArgs
    timeout_sec = 5.0
    cache_ttl_sec = 900

    async def run(self, args: PmRegimeArgs, state: Dict[str, Any]) -> ToolEvidence:
        sym = str(state.get("symbol") or "UNKNOWN").upper()
        snap = state.get("quant_snapshot") or {}
        md = snap.get("metrics") or {}
        bmeta = state.get("bundle_meta") or {}
        bundle = state.get("_bundle")
        struct = (
            (bundle.metadata.structure_type or "PHYSICAL")
            if bundle is not None
            else str(bmeta.get("structure_type") or "PHYSICAL")
        ).upper()

        def _val(mid: str):
            v = (md.get(mid) or {}).get("value")
            return float(v) if v is not None else None

        tips_corr = _val("Q-PM-TIPS-CORR60")
        dxy_corr = _val("Q-PM-DXY-CORR60")
        gsr = _val("Q-PM-GSR")
        gsr_z60 = _val("Q-PM-GSR-Z60")
        vol_spike = _val("Q-PM-VOL-SPIKE")
        vol_ratio = _val("Q-PM-VOL-RATIO-GLD")
        ma20_dev = _val("Q-TECH-MA20-DEV")
        haven_brk = _val("Q-PM-HAVEN-BREAKDOWN")

        if (ma20_dev is not None and ma20_dev >= 8.0) or (vol_spike is not None and vol_spike >= 1.8):
            regime = "PULSE_OVERHEAT_REVERSION"
            regime_cn = "脉冲过热/警惕均值回归"
        elif vol_ratio is not None and vol_ratio >= 1.4:
            regime = "SILVER_INDUSTRIAL_HIGH_VOL"
            regime_cn = "白银工业属性高波放大"
        elif tips_corr is not None and tips_corr <= -0.45:
            regime = "REAL_RATE_DRIVEN"
            regime_cn = "实际利率主导"
        elif (tips_corr is not None and tips_corr > -0.2) and (dxy_corr is None or dxy_corr > -0.2):
            regime = "SAFE_HAVEN_DE_DOLLAR"
            regime_cn = "央行购金/去美元化避险脱钩驱动"
        else:
            regime = "BALANCED_PM"
            regime_cn = "多因子均衡态"

        out_metrics: Dict[str, float] = {}
        for k, v in (
            ("gsr", gsr),
            ("gsr_z60", gsr_z60),
            ("vol_spike", vol_spike),
            ("ma20_dev", ma20_dev),
            ("tips_corr", tips_corr),
            ("dxy_corr", dxy_corr),
        ):
            if v is not None:
                out_metrics[k] = round(v, 4)

        struct_note = f"底层结构={struct}" if args.include_structure_check else ""
        haven_note = "；⚠️对SPY相关性>0.4存在避险失效迹象" if haven_brk == 1.0 else ""
        return ToolEvidence(
            doc_id=f"tool:pm_regime_diagnostics:{sym}",
            tool_name=self.name,
            summary=(
                f"{sym} 贵金属驱动诊断：{regime_cn} ({regime})；"
                f"金银比={gsr if gsr is not None else '--'} (Z60={gsr_z60 if gsr_z60 is not None else '--'})，"
                f"5D/60D波动突增={vol_spike if vol_spike is not None else '--'}x，{struct_note}{haven_note}。"
            ),
            metrics=out_metrics,
        )


TOOL_REGISTRY.register(MacroCalendarLookupTool())
TOOL_REGISTRY.register(PortfolioCorrCheckTool())
TOOL_REGISTRY.register(PmRegimeDiagnosticsTool())


class MultiResonanceArgs(BaseModel):
    """Arguments for multi_resonance_lookup tool."""

    include_symbol_gex: bool = Field(default=True, description="是否同时查询单标的专属 GEX 期权墙")


class MultiResonanceLookupTool(ReadOnlyTool):
    """Read-only lookup of live Multi-Resonance 8524 scores, GEX Put/Call walls, VIX term structure & DIX darkpool."""

    name = "multi_resonance_lookup"
    description = "只读查询局域网 8524 多源共振监控系统的总共振分、做市商 GEX 期权墙/Flip Zone、VIX 期限结构与暗盘 DIX。"
    args_schema = MultiResonanceArgs
    timeout_sec = 5.0
    cache_ttl_sec = 60

    async def run(self, args: MultiResonanceArgs, state: Dict[str, Any]) -> ToolEvidence:
        from app.risk_company.data_providers.adapters.multi_resonance import MULTI_RESONANCE_ADAPTER

        sym = str(state.get("symbol") or "SPX").upper()
        mr = MULTI_RESONANCE_ADAPTER.fetch_scores()
        if not mr.get("ok"):
            return ToolEvidence(
                doc_id=f"tool:multi_resonance:{sym}",
                tool_name=self.name,
                summary=f"8524 多源共振系统当前不可达或未启用（{mr.get('error', 'disabled')}），已降级为常规量化评估。",
                metrics={},
            )

        res_obj = mr.get("resonance") or {}
        dims = mr.get("dimensions") or {}
        gex_d = dims.get("gex") or {}
        vix_d = dims.get("vix") or {}
        dp_d = dims.get("darkpool") or {}

        out_metrics: Dict[str, float] = {}
        if res_obj.get("total_score") is not None:
            out_metrics["resonance_score"] = float(res_obj["total_score"])
        if gex_d.get("gex_calibrated") is not None:
            out_metrics["gex_calibrated"] = float(gex_d["gex_calibrated"])
        if gex_d.get("put_wall_level") is not None:
            out_metrics["put_wall_level"] = float(gex_d["put_wall_level"])
        if gex_d.get("call_wall_level") is not None:
            out_metrics["call_wall_level"] = float(gex_d["call_wall_level"])
        if vix_d.get("vix_spot") is not None:
            out_metrics["vix_spot"] = float(vix_d["vix_spot"])
        if dp_d.get("dix_value") is not None:
            out_metrics["dix_value"] = float(dp_d["dix_value"])

        sym_note = ""
        if args.include_symbol_gex and sym not in ("SPX", "UNKNOWN"):
            sg = MULTI_RESONANCE_ADAPTER.fetch_symbol_gex(sym)
            if sg.get("ok") and isinstance(sg.get("data"), dict):
                sd = sg["data"]
                if sd.get("put_wall_level") is not None:
                    out_metrics["symbol_put_wall"] = float(sd["put_wall_level"])
                if sd.get("call_wall_level") is not None:
                    out_metrics["symbol_call_wall"] = float(sd["call_wall_level"])
                sym_note = f"；{sym} 专属 Put/Call 墙={sd.get('put_wall_level')}/{sd.get('call_wall_level')}"

        summary = (
            f"8524 多源共振总分={res_obj.get('total_score')}/{res_obj.get('max_score', 5.0)} ({res_obj.get('alert_level')})，"
            f"GEX={gex_d.get('state')} (Put墙={gex_d.get('put_wall_level')}, Call墙={gex_d.get('call_wall_level')})，"
            f"VIX={vix_d.get('vix_spot')} ({vix_d.get('state')})，暗盘 DIX={dp_d.get('dix_value')}%{sym_note}。"
        )
        return ToolEvidence(
            doc_id=f"tool:multi_resonance:{sym}",
            tool_name=self.name,
            summary=summary,
            metrics=out_metrics,
        )


TOOL_REGISTRY.register(MultiResonanceLookupTool())
