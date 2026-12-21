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
        tips_delta = _val("Q-PM-TIPS-DELTA60")
        tips_level = _val("Q-PM-TIPS-LEVEL")
        dxy_corr = _val("Q-PM-DXY-CORR60")
        uup_corr = _val("Q-PM-UUP-CORR60")
        vix_corr = _val("Q-PM-VIX-CORR60")
        oil_corr = _val("Q-PM-OIL-CORR60")
        hy_oas = _val("Q-PM-HY-OAS")
        cny_delta = _val("Q-PM-CNY-DELTA60")
        spy_corr = _val("Q-GEN-SPY-CORR60")
        gsr = _val("Q-PM-GSR")
        gsr_z60 = _val("Q-PM-GSR-Z60")
        vol_spike = _val("Q-PM-VOL-SPIKE")
        vol_ratio = _val("Q-PM-VOL-RATIO-GLD")
        ma20_dev = _val("Q-TECH-MA20-DEV")
        haven_brk = _val("Q-PM-HAVEN-BREAKDOWN")

        # Dimension A: Primary Macro Regime (never masked by silver/miner high volatility!)
        if (vix_corr is not None and vix_corr <= -0.15) and (
            haven_brk == 1.0 or (spy_corr is not None and spy_corr >= 0.30)
        ):
            macro_regime = "MARGIN_CALL_LIQUIDITY_SQUEEZE"
            macro_regime_cn = "紧缩强平/避险失效态（VIX负相关+股金同跌）"
        elif (tips_level is not None and tips_level >= 2.0) and (
            (tips_corr is not None and tips_corr <= -0.25) or (tips_delta is not None and tips_delta > 0.15)
        ):
            macro_regime = "REAL_RATE_REANCHOR_HEADWIND"
            macro_regime_cn = "高实际利率重锚压制（TIPS≥2.0%机会成本主导）"
        elif tips_corr is not None and tips_corr <= -0.35:
            macro_regime = "REAL_RATE_DRIVEN"
            macro_regime_cn = "传统实际利率主导"
        elif (tips_corr is not None and tips_corr > -0.20) and (dxy_corr is None or dxy_corr > -0.20):
            macro_regime = "SAFE_HAVEN_DE_DOLLAR"
            macro_regime_cn = "央行购金/去美元化避险脱钩驱动"
        else:
            macro_regime = "BALANCED_PM"
            macro_regime_cn = "多因子均衡态"

        # Dimension B: Parallel Tactical & Structural Overlay Tags (multi-label, no short-circuiting)
        overlay_tags: List[str] = []
        if (ma20_dev is not None and ma20_dev >= 8.0) or (vol_spike is not None and vol_spike >= 1.8):
            overlay_tags.append("PULSE_OVERHEAT_REVERSION")
        if vol_ratio is not None and vol_ratio >= 1.4:
            overlay_tags.append("SILVER_INDUSTRIAL_HIGH_VOL")
        if (vix_corr is not None and vix_corr <= -0.15) or haven_brk == 1.0:
            overlay_tags.append("HAVEN_BREAKDOWN_VIX_INV")
        if oil_corr is not None and oil_corr <= -0.12:
            overlay_tags.append("OIL_INFLATION_PARADOX")
        if cny_delta is not None:
            if cny_delta <= -1.5:
                overlay_tags.append("CNY_FX_HEADWIND")
            elif cny_delta >= 1.5:
                overlay_tags.append("CNY_FX_CUSHION")

        # Dimension C: Two Inflection-Point Signals (from 2021-2026 Gold Study)
        tips_inflection = (
            f"TIPS={tips_level:.2f}%({'高压重锚≥2.5%' if tips_level >= 2.5 else ('警戒2.0~2.5%' if tips_level >= 2.0 else '温和<2.0%')})"
            if tips_level is not None
            else "TIPS水位=待同步"
        )
        vix_inflection = (
            f"VIX相关={vix_corr:+.2f}({'避险回归(正)' if vix_corr > 0 else '尚未转正(强平警惕)'})"
            if vix_corr is not None
            else "VIX相关=待同步"
        )

        out_metrics: Dict[str, float] = {}
        for k, v in (
            ("gsr", gsr),
            ("gsr_z60", gsr_z60),
            ("vol_spike", vol_spike),
            ("ma20_dev", ma20_dev),
            ("tips_corr", tips_corr),
            ("tips_level", tips_level),
            ("dxy_corr", dxy_corr),
            ("uup_corr", uup_corr),
            ("vix_corr", vix_corr),
            ("oil_corr", oil_corr),
            ("brent_corr", _val("Q-PM-BRENT-CORR60")),
            ("usdzar_corr", _val("Q-PM-USDZAR-CORR60")),
            ("copper_corr", _val("Q-PM-COPPER-CORR60")),
            ("hy_oas", hy_oas),
            ("cny_delta60", cny_delta),
            ("cot_pctile", _val("Q-PM-COT-PCTILE")),
            ("sge_prem_pct", _val("Q-PM-SGE-PREM-PCT")),
            ("cn_csi300_corr60", _val("Q-PM-CN-CSI300-CORR60")),
            ("aisc_margin_pct", _val("Q-PM-AISC-MARGIN-PCT")),
        ):
            if v is not None:
                out_metrics[k] = round(v, 4)

        struct_note = f"底层结构={struct}" if args.include_structure_check else ""
        overlay_str = ",".join(overlay_tags) if overlay_tags else "NONE"
        cot_v = _val("Q-PM-COT-PCTILE")
        sge_p = _val("Q-PM-SGE-PREM-PCT")
        aisc_m = _val("Q-PM-AISC-MARGIN-PCT")
        extra_bits = []
        if cot_v is not None:
            extra_bits.append(f"CFTC-COT分位={cot_v:.1f}%")
        if sge_p is not None:
            extra_bits.append(f"上金所溢价={sge_p:+.2f}%")
        if aisc_m is not None:
            extra_bits.append(f"金矿AISC安全垫={aisc_m:.1f}%")
        extra_note = ("；" + "，".join(extra_bits)) if extra_bits else ""
        haven_note = "；⚠️避险失效信号：勿单押黄金对冲股市尾险，可考察BIL/SHY/UUP" if "HAVEN_BREAKDOWN_VIX_INV" in overlay_tags else ""
        return ToolEvidence(
            doc_id=f"tool:pm_regime_diagnostics:{sym}",
            tool_name=self.name,
            summary=(
                f"{sym} 贵金属双维诊断：主驱动={macro_regime_cn} ({macro_regime}) | "
                f"叠加标签=[{overlay_str}] | 回归拐点=({tips_inflection}；{vix_inflection})；"
                f"金银比={gsr if gsr is not None else '--'} (Z60={gsr_z60 if gsr_z60 is not None else '--'})，"
                f"5D/60D波动突增={vol_spike if vol_spike is not None else '--'}x，{struct_note}{extra_note}{haven_note}。"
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
