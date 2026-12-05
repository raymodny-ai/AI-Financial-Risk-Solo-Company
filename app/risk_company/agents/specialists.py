"""Department 2: Pluggable AI specialist seats registered in SEAT_REGISTRY."""
import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.risk_company.agents.base import AgentSeat
from app.risk_company.agents.registry import SEAT_REGISTRY, register_seat
from app.risk_company.agents.schemas import SpecialistReport
from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    MarketDataBundle,
)
from app.risk_company.llm.router import LLMRouter, ModelTier
from app.risk_company.quant.schemas import QuantSnapshot, RuleEvaluationResult

logger = logging.getLogger(__name__)


def _valid_metric_refs(snapshot: QuantSnapshot, candidates: List[str]) -> List[str]:
    refs = [m for m in candidates if m in snapshot.metrics and snapshot.metrics[m].value is not None]
    if not refs:
        refs = [k for k, v in snapshot.metrics.items() if v.value is not None][:3]
    return refs


def _snapshot_from_state(state: Dict[str, Any]) -> QuantSnapshot:
    snap = state.get("_snapshot")
    if isinstance(snap, QuantSnapshot):
        return snap
    return QuantSnapshot(**state["quant_snapshot"])


def _bundle_from_state(state: Dict[str, Any]) -> Optional[MarketDataBundle]:
    b = state.get("_bundle")
    return b if isinstance(b, MarketDataBundle) else None


def _text_blob_from_state(state: Dict[str, Any]) -> str:
    bundle = _bundle_from_state(state)
    parts: List[str] = [str(state.get("focus_note") or "")]
    if bundle is not None:
        parts.extend([bundle.metadata.name or "", bundle.metadata.sector or "", bundle.metadata.structure_type or ""])
        for ev in bundle.events + bundle.macro_events:
            parts.extend([ev.title, ev.summary])
    else:
        bmeta = state.get("bundle_meta") or {}
        parts.extend([str(bmeta.get("name") or ""), str(bmeta.get("sector") or ""), str(bmeta.get("structure_type") or "")])
        for ev in (bmeta.get("events") or []) + (bmeta.get("macro_events") or []):
            parts.extend([str(ev.get("title") or ""), str(ev.get("summary") or "")])
    return " ".join(parts).lower()


def _cross_asset_flags(state: Dict[str, Any]) -> Dict[str, bool]:
    snap = _snapshot_from_state(state)
    blob = _text_blob_from_state(state)
    bundle = _bundle_from_state(state)
    struct = ((bundle.metadata.structure_type or "") if bundle else str((state.get("bundle_meta") or {}).get("structure_type") or "")).upper()

    spy_corr = abs(snap.get_value("Q-GEN-SPY-CORR60") or 0.0)
    port_corr = abs(snap.get_value("Q-PORT-MAX-CORR") or 0.0)
    high_corr = max(spy_corr, port_corr) >= 0.65
    tips_corr = snap.get_value("Q-PM-TIPS-CORR60")

    pm_kw = any(k in blob for k in ("黄金", "白银", "贵金属", "金银", "gold", "silver", "gld", "slv", "避险"))
    etf_kw = any(k in blob for k in ("etf", "指数", "大盘", "篮子", "标普", "纳指", "spy", "qqq", "折溢价", "重仓集中"))
    stk_kw = any(k in blob for k in ("财报", "个股", "股票", "矿业", "矿企", "earnings", "equity", "stock"))

    return {
        "pm_light": pm_kw or (tips_corr is not None and abs(tips_corr) >= 0.65),
        "etf_light": etf_kw or high_corr,
        "stock_light": stk_kw or struct == "MINING" or high_corr,
    }


def _context_payload(
    snapshot: QuantSnapshot,
    bundle: Optional[MarketDataBundle],
    focus_note: str,
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    state: Optional[Dict[str, Any]] = None,
) -> str:
    metrics_compact = {
        k: {"label": m.label, "value": m.value, "unit": m.unit, "status": m.status.value}
        for k, m in snapshot.metrics.items()
    }
    if bundle is not None:
        meta_dump = bundle.metadata.model_dump(mode="json")
        docs = [
            {"doc_id": e.doc_id, "date": e.date.isoformat(), "title": e.title, "summary": e.summary, "type": e.event_type}
            for e in (bundle.events + bundle.macro_events)[:12]
        ]
    else:
        bmeta = (state or {}).get("bundle_meta") or {}
        meta_dump = {"name": bmeta.get("name"), "sector": bmeta.get("sector"), "structure_type": bmeta.get("structure_type")}
        docs = [
            {"doc_id": e.get("doc_id"), "date": e.get("date"), "title": e.get("title"), "summary": e.get("summary"), "type": e.get("event_type")}
            for e in ((bmeta.get("events") or []) + (bmeta.get("macro_events") or []))[:12]
        ]
    payload: Dict[str, Any] = {
        "symbol": snapshot.symbol,
        "asset_class": snapshot.asset_class.value,
        "horizon": snapshot.horizon.value,
        "focus_note": focus_note,
        "metadata": meta_dump,
        "quant_metrics": metrics_compact,
        "events": docs,
    }
    if historical_lessons:
        payload["historical_lessons"] = historical_lessons[:3]
    return json.dumps(payload, ensure_ascii=False)


class _CoreSpecialistSeat(AgentSeat):
    """Shared base for the 4 built-in Department 2 specialist seats."""

    department = "specialists"
    model_tier = ModelTier.FAST
    default_enabled = True
    primary_asset_class: Optional[AssetClass] = None
    cross_flag_key: Optional[str] = None

    def resolve_focus_mode(self, state: Dict[str, Any]) -> str:
        if self.primary_asset_class is None:
            return "FULL"
        return "FULL" if state.get("asset_class") == self.primary_asset_class.value else "LIGHT_CROSS"

    def should_run(self, state: Dict[str, Any]) -> bool:
        if self.primary_asset_class is None:
            return True
        if state.get("asset_class") == self.primary_asset_class.value:
            return True
        if self.cross_flag_key:
            return bool(_cross_asset_flags(state).get(self.cross_flag_key, False))
        return False

    def build_prompts(self, state: Dict[str, Any], skill_snippets: List[str]) -> Tuple[str, str]:
        snap = _snapshot_from_state(state)
        bundle = _bundle_from_state(state)
        focus_mode = self.resolve_focus_mode(state)
        focus_note = str(state.get("focus_note") or "")
        lessons = state.get("historical_lessons") or []

        lesson_hint = ""
        if lessons:
            lesson_hint = "\n【历史误判警示】请参考历史复盘教训并在风险拆解中重点核查：" + "；".join(
                str(l.get("lesson_text", ""))[:120] for l in lessons[:3]
            )
        skill_block = "\n\n【专业分析技能框架】\n" + "\n\n".join(skill_snippets) if skill_snippets else ""
        tool_hint = (
            "若调用了只读工具并获得 tool_evidence，可将工具返回的 doc_id 写入 evidence_refs。"
            if self.allowed_tools
            else ""
        )
        sys_prompt = (
            f"你是 1 人 AI 风控公司第 2 部门的【{self.display_name}】（执行深度：{focus_mode}）。"
            "严禁自己编造或心算数字，所有引用必须来自提供的 quant_metrics 键名（如 Q-GEN-VOL20）或 events/tool_evidence 的 doc_id。"
            "evidence_refs 数组每项只能填纯 ID（如 \"Q-GEN-VOL20\" 或 \"tool:macro_calendar:GLD\"），严禁写成 \"ID=数值\" 形式，保留最关键的 3-8 条引用即可。"
            f"{tool_hint}"
            f"当前评估周期：{snap.horizon.value}。重点检查：{focus_note or '常规入场前排雷'}。"
            f"{lesson_hint}{skill_block}"
        )
        user_prompt = _context_payload(snap, bundle, focus_note, historical_lessons=lessons, state=state)
        return sys_prompt, user_prompt


@register_seat
class PmEtfSpecialistSeat(_CoreSpecialistSeat):
    seat_id = "pm_etf_specialist"
    display_name = "贵金属专职Agent"
    primary_asset_class = AssetClass.PM_ETF
    cross_flag_key = "pm_light"
    allowed_tools = ("macro_calendar_lookup",)

    def fallback(self, state: Dict[str, Any]) -> SpecialistReport:
        snap = _snapshot_from_state(state)
        bundle = _bundle_from_state(state)
        focus_mode = self.resolve_focus_mode(state)
        horizon_cn = "中长线[配置]" if snap.horizon == HorizonTag.ALLOCATION else "短周期[波段]"
        event_ids = [e.doc_id for e in bundle.events[:2]] if bundle else []
        struct_type = bundle.metadata.structure_type if bundle else None
        refs = _valid_metric_refs(snap, ["Q-PM-TIPS-CORR60", "Q-PM-GSR", "Q-PM-PREM", "Q-GEN-VOL20"]) + event_ids[:1]
        risks = []
        if struct_type == "LEVERAGED":
            risks.append("标的使用杠杆/衍生品结构，存在长期波动率损耗与每日再平衡偏离。")
        if snap.get_value("Q-PM-HAVEN-BREAKDOWN") == 1.0:
            risks.append("与美股 SPY 60日相关性转正(>0.4)，避险对冲属性阶段性减弱。")
        if not risks:
            risks.append(f"贵金属维度({horizon_cn})需持续关注实际利率变化与资金流向。")
        return SpecialistReport(
            department_role=self.display_name,
            focus_mode=focus_mode,
            summary=f"[{focus_mode}] 从贵金属与避险视角评估 {snap.symbol}（当前结构：{struct_type or '参考对照'}）。",
            key_risks=risks,
            buffers=["参考黄金/白银比与实际利率联动指标作为对冲锚点。"],
            key_assumptions=["假设后续美债实际利率与美元未出现单边极端飙升。"],
            evidence_refs=refs or ["Q-GEN-VOL20"],
        )


@register_seat
class StockSpecialistSeat(_CoreSpecialistSeat):
    seat_id = "stock_specialist"
    display_name = "股票专职Agent"
    primary_asset_class = AssetClass.STOCK
    cross_flag_key = "stock_light"
    allowed_tools = ("portfolio_corr_check",)

    def fallback(self, state: Dict[str, Any]) -> SpecialistReport:
        snap = _snapshot_from_state(state)
        bundle = _bundle_from_state(state)
        focus_mode = self.resolve_focus_mode(state)
        horizon_cn = "中长线[配置]" if snap.horizon == HorizonTag.ALLOCATION else "短周期[波段]"
        event_ids = [e.doc_id for e in bundle.events[:2]] if bundle else []
        refs = _valid_metric_refs(snap, ["Q-STK-DEBT-ASSETS", "Q-STK-EARN-DAYS", "Q-STK-IDIO-VOL", "Q-GEN-MDD"]) + event_ids[:1]
        risks = []
        if bundle and (bundle.metadata.sec_probe_or_restatement or bundle.metadata.late_filing or bundle.metadata.audit_issue):
            risks.append("治理与财报合规存在重大硬伤（SEC询问/迟交财报/审计异常）。")
        if bundle and bundle.metadata.fcf_negative_2y:
            risks.append("连续两年自由现金流为负，内生造血能力承压。")
        if not risks:
            risks.append(f"个股维度({horizon_cn})关注特质残差波动与估值/业绩匹配。")
        return SpecialistReport(
            department_role=self.display_name,
            focus_mode=focus_mode,
            summary=f"[{focus_mode}] 从美股公司基本面与治理排雷视角评估 {snap.symbol}。",
            key_risks=risks,
            buffers=["日均成交额与流动性尚可支持常规仓位进出。" if (snap.get_value("Q-GEN-ADV20") or 0) >= 5_000_000 else "需严控单日成交占比。"],
            key_assumptions=["假设不存在未披露的表外负债或突发监管诉讼。"],
            evidence_refs=refs or ["Q-GEN-MDD"],
        )


@register_seat
class EtfSpecialistSeat(_CoreSpecialistSeat):
    seat_id = "etf_specialist"
    display_name = "ETF专职Agent"
    primary_asset_class = AssetClass.ETF
    cross_flag_key = "etf_light"
    allowed_tools = ("portfolio_corr_check",)

    def fallback(self, state: Dict[str, Any]) -> SpecialistReport:
        snap = _snapshot_from_state(state)
        bundle = _bundle_from_state(state)
        focus_mode = self.resolve_focus_mode(state)
        event_ids = [e.doc_id for e in bundle.events[:2]] if bundle else []
        refs = _valid_metric_refs(snap, ["Q-ETF-PREM", "Q-PM-PREM", "Q-ETF-CR10", "Q-ETF-TE", "Q-GEN-SPREAD"]) + event_ids[:1]
        risks = []
        prem = snap.get_value("Q-ETF-PREM") or snap.get_value("Q-PM-PREM")
        if prem is not None and prem > 1.0:
            risks.append(f"场内收盘溢价率达 {prem:.2f}%，存在二级市场追高或底层流动性滞后错配。")
        cr10 = snap.get_value("Q-ETF-CR10")
        if cr10 is not None and cr10 > 60:
            risks.append(f"前十大重仓集中度 {cr10:.1f}%，存在表面分散实则重仓集中风险。")
        if not risks:
            risks.append("需持续监测二级市场买卖价差与底层资产流动性匹配度。")
        return SpecialistReport(
            department_role=self.display_name,
            focus_mode=focus_mode,
            summary=f"[{focus_mode}] 从 ETF 结构、折溢价及双层流动性错配视角评估 {snap.symbol}。",
            key_risks=risks,
            buffers=["ETF 具备分散单一标的特质风险的基础结构。"],
            key_assumptions=["假设做市商申赎机制在压力行情下保持正常运作。"],
            evidence_refs=refs or ["Q-GEN-SPREAD"],
        )


@register_seat
class MacroSpecialistSeat(_CoreSpecialistSeat):
    seat_id = "macro_specialist"
    display_name = "宏观联动Agent"
    primary_asset_class = None
    cross_flag_key = None
    allowed_tools = ("macro_calendar_lookup",)

    def fallback(self, state: Dict[str, Any]) -> SpecialistReport:
        snap = _snapshot_from_state(state)
        bundle = _bundle_from_state(state)
        macro_ids = [e.doc_id for e in bundle.macro_events[:2]] if bundle else []
        refs = _valid_metric_refs(snap, ["Q-GEN-SPY-BETA", "Q-GEN-SPY-CORR60", "Q-PM-MACRO-DAYS", "Q-GEN-VAR95"]) + macro_ids
        var95 = snap.get_value("Q-GEN-VAR95")
        var95_str = f"{var95}%" if var95 is not None else "暂无"
        return SpecialistReport(
            department_role=self.display_name,
            focus_mode="FULL",
            summary=f"[FULL] 从美股宏观利率、美元及跨资产波动传导视角评估 {snap.symbol}。",
            key_risks=[f"宏观窗口倒计时及跨资产相关性波动（95%单日VaR={var95_str}）。"],
            buffers=["已将美股基准 β 与尾部 ES 纳入量化底座监测。"],
            key_assumptions=["假设宏观日历事件未引发流动性系统性踩踏。"],
            evidence_refs=refs or ["Q-GEN-VAR95"],
        )


@register_seat
class OptionsTailSpecialist(AgentSeat):
    """Example pluggable seat (default disabled): high-volatility & SWING tail risk analyst."""

    seat_id = "options_tail_specialist"
    display_name = "期权尾部风险专职Agent"
    department = "specialists"
    model_tier = ModelTier.FAST
    allowed_tools = ("portfolio_corr_check", "macro_calendar_lookup")
    default_enabled = False

    def resolve_focus_mode(self, state: Dict[str, Any]) -> str:
        return "FULL" if state.get("horizon_tag") == "SWING" else "LIGHT_CROSS"

    def should_run(self, state: Dict[str, Any]) -> bool:
        if state.get("horizon_tag") == "SWING":
            return True
        snap = _snapshot_from_state(state)
        vol20 = snap.get_value("Q-GEN-VOL20")
        z60 = snap.get_value("Q-GEN-Z60")
        return (vol20 is not None and vol20 >= 30.0) or (z60 is not None and abs(z60) >= 2.0)

    def build_prompts(self, state: Dict[str, Any], skill_snippets: List[str]) -> Tuple[str, str]:
        snap = _snapshot_from_state(state)
        bundle = _bundle_from_state(state)
        focus_note = str(state.get("focus_note") or "")
        lessons = state.get("historical_lessons") or []
        skill_block = "\n\n【专业分析技能框架】\n" + "\n\n".join(skill_snippets) if skill_snippets else ""
        lesson_hint = ""
        if lessons:
            lesson_hint = "\n【历史误判警示】：" + "；".join(str(l.get("lesson_text", ""))[:100] for l in lessons[:3])
        sys_prompt = (
            f"你是第 2 部门可插拔的【{self.display_name}】（执行深度：{self.resolve_focus_mode(state)}）。"
            "重点分析高波窗口下的尾部跳跃、95%/99% VaR/ES 扩张与短期偏离反转风险。"
            "严禁编造数字，evidence_refs 数组中每项只能写纯键名或 doc_id（如 \"Q-GEN-VOL20\"、\"tool:portfolio_corr:GLD\"），严禁写成 \"ID=数值\" 格式，仅列最核心的 3-8 个引用。"
            f"{lesson_hint}{skill_block}"
        )
        user_prompt = _context_payload(snap, bundle, focus_note, historical_lessons=lessons, state=state)
        return sys_prompt, user_prompt

    def fallback(self, state: Dict[str, Any]) -> SpecialistReport:
        snap = _snapshot_from_state(state)
        focus_mode = self.resolve_focus_mode(state)
        refs = _valid_metric_refs(snap, ["Q-GEN-VOL20", "Q-GEN-VAR95", "Q-GEN-ES95", "Q-GEN-CURDD", "Q-GEN-Z60"])
        vol20 = snap.get_value("Q-GEN-VOL20")
        es95 = snap.get_value("Q-GEN-ES95")
        return SpecialistReport(
            department_role=self.display_name,
            focus_mode=focus_mode,
            summary=f"[{focus_mode}] 从已实现波动率 ({vol20 if vol20 is not None else '--'}%) 与尾部 ES 代理评估 {snap.symbol} 极端跳跃风险。",
            key_risks=[
                f"20日年化波动率={vol20 if vol20 is not None else '--'}%，95%尾部预期亏损={es95 if es95 is not None else '--'}%，短周期须防隐含波动率跳升。"
            ],
            buffers=["建议结合 95% ES 设置事件前对冲或仓位上限。"],
            key_assumptions=["当前离线兜底仅依赖历史实现波动率代理（未接入实时期权链 IV 曲面）。"],
            evidence_refs=refs or ["Q-GEN-VOL20"],
        )


def _active_rule_ids(rules: Optional[RuleEvaluationResult], state: Optional[Dict[str, Any]]) -> List[str]:
    if rules is not None:
        return [t.rule_id for t in (rules.red_vetoes + rules.yellow_alerts)]
    re = (state or {}).get("rule_eval") or {}
    return [t.get("rule_id", "") for t in (re.get("red_vetoes") or []) + (re.get("yellow_alerts") or []) if t.get("rule_id")]


async def run_specialist_briefs_with_context(
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    horizon: HorizonTag,
    router: LLMRouter,
    focus_note: str = "",
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    *,
    rules: Optional[RuleEvaluationResult] = None,
    enabled_seats: Optional[Sequence[str]] = None,
    enabled_tools: Optional[Sequence[str]] = None,
    max_tool_rounds: int = 2,
    max_playbooks: int = 2,
    state: Optional[Dict[str, Any]] = None,
    seat_registry=None,
) -> Tuple[List[SpecialistReport], str, List[Dict[str, Any]], List[str]]:
    """Run active Department 2 AgentSeats concurrently with matched Playbooks and allowed ReadOnlyTools."""
    reg = seat_registry or SEAT_REGISTRY
    run_state: Dict[str, Any] = {
        **(state or {}),
        "symbol": snapshot.symbol,
        "asset_class": snapshot.asset_class.value,
        "horizon_tag": horizon.value,
        "focus_note": focus_note,
        "historical_lessons": historical_lessons if historical_lessons is not None else (state or {}).get("historical_lessons", []),
        "quant_snapshot": snapshot.model_dump(mode="json"),
        "_snapshot": snapshot,
        "_bundle": bundle,
    }
    seats = reg.select_seats(run_state, enabled_seats=enabled_seats, department="specialists")
    if not seats:
        return [], "RULE_BASED_FALLBACK", [], []

    # Optional Phase 2 Playbook matching (gracefully no-op before loader exists)
    matched_skill_ids: List[str] = []
    skill_snippets: List[str] = []
    try:
        from app.risk_company.skills.loader import SKILL_LOADER

        matched = SKILL_LOADER.match_playbooks(
            department="specialists",
            asset_class=snapshot.asset_class.value,
            active_rule_ids=_active_rule_ids(rules, run_state),
            max_count=max_playbooks,
        )
        matched_skill_ids = [m.skill_id for m in matched]
        skill_snippets = [m.rendered_snippet for m in matched]
    except ImportError:
        pass

    # Optional Phase 3 ReadOnlyTool resolution (gracefully no-op before tool registry exists)
    tool_registry = None
    try:
        from app.risk_company.skills.tools.registry import TOOL_REGISTRY

        tool_registry = TOOL_REGISTRY
    except ImportError:
        pass

    # Dynamic call budget guard for extensible seats + tool loops
    hard_cap = max(router.max_calls_per_run, 14)
    dynamic_budget = min(max(hard_cap, 24), 4 + len(seats) * (1 + max(0, max_tool_rounds)))
    if dynamic_budget > router.max_calls_per_run:
        router.max_calls_per_run = dynamic_budget

    async def _run_seat(seat: AgentSeat) -> Tuple[SpecialistReport, str, List[Dict[str, Any]]]:
        t0 = time.perf_counter()
        seat_tools: List[Any] = []
        if tool_registry is not None and enabled_tools is not None and seat.allowed_tools:
            seat_tools = tool_registry.resolve_for_seat(seat.allowed_tools, enabled_tools)
        report, mode, evidences = await seat.execute(
            run_state,
            router,
            skill_snippets,
            tools=seat_tools or None,
            max_tool_rounds=max_tool_rounds,
        )
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        logger.info(
            "Seat completed (seat=%s, mode=%s, skills=%s, tool_evidences=%d, elapsed_ms=%.1f)",
            seat.seat_id,
            mode,
            matched_skill_ids,
            len(evidences),
            elapsed_ms,
        )
        return report, mode, evidences

    results = await asyncio.gather(*[_run_seat(seat) for seat in seats])
    reports = [r[0] for r in results]
    modes = {r[1] for r in results}
    all_evidences: List[Dict[str, Any]] = []
    for _, _, ev_list in results:
        all_evidences.extend(ev_list)

    if modes == {"LIVE"}:
        overall_mode = "LIVE"
    elif "LIVE" in modes:
        overall_mode = "PARTIAL_FALLBACK"
    else:
        overall_mode = "RULE_BASED_FALLBACK"
    return reports, overall_mode, all_evidences, matched_skill_ids


async def run_specialist_briefs(
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    horizon: HorizonTag,
    router: LLMRouter,
    focus_note: str = "",
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    *,
    rules: Optional[RuleEvaluationResult] = None,
    enabled_seats: Optional[Sequence[str]] = None,
    enabled_tools: Optional[Sequence[str]] = None,
    max_tool_rounds: int = 2,
    max_playbooks: int = 2,
    state: Optional[Dict[str, Any]] = None,
    seat_registry=None,
) -> Tuple[List[SpecialistReport], str]:
    """Backward-compatible wrapper returning (reports, overall_mode)."""
    reports, overall_mode, _, _ = await run_specialist_briefs_with_context(
        snapshot=snapshot,
        bundle=bundle,
        horizon=horizon,
        router=router,
        focus_note=focus_note,
        historical_lessons=historical_lessons,
        rules=rules,
        enabled_seats=enabled_seats,
        enabled_tools=enabled_tools,
        max_tool_rounds=max_tool_rounds,
        max_playbooks=max_playbooks,
        state=state,
        seat_registry=seat_registry,
    )
    return reports, overall_mode
