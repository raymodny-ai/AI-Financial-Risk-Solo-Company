"""Department 2: Four parallel specialist intelligence agents."""
import asyncio
import json
from typing import List, Tuple

from app.risk_company.agents.schemas import SpecialistReport
from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    MarketDataBundle,
)
from app.risk_company.llm.router import LLMRouter, ModelTier
from app.risk_company.quant.schemas import QuantSnapshot


def _valid_metric_refs(snapshot: QuantSnapshot, candidates: List[str]) -> List[str]:
    refs = [m for m in candidates if m in snapshot.metrics and snapshot.metrics[m].value is not None]
    if not refs:
        refs = [k for k, v in snapshot.metrics.items() if v.value is not None][:3]
    return refs


def _context_payload(snapshot: QuantSnapshot, bundle: MarketDataBundle, focus_note: str) -> str:
    metrics_compact = {
        k: {"label": m.label, "value": m.value, "unit": m.unit, "status": m.status.value}
        for k, m in snapshot.metrics.items()
    }
    docs = [
        {"doc_id": e.doc_id, "date": e.date.isoformat(), "title": e.title, "summary": e.summary, "type": e.event_type}
        for e in (bundle.events + bundle.macro_events)[:12]
    ]
    return json.dumps(
        {
            "symbol": bundle.symbol,
            "asset_class": bundle.asset_class.value,
            "horizon": snapshot.horizon.value,
            "focus_note": focus_note,
            "metadata": bundle.metadata.model_dump(mode="json"),
            "quant_metrics": metrics_compact,
            "events": docs,
        },
        ensure_ascii=False,
    )


async def _run_one_specialist(
    role_name: str,
    primary_asset: AssetClass,
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    horizon: HorizonTag,
    router: LLMRouter,
    focus_note: str,
) -> Tuple[SpecialistReport, str]:
    if role_name == "宏观联动Agent":
        focus_mode = "FULL"
    elif (
        (role_name == "贵金属专职Agent" and primary_asset == AssetClass.PM_ETF)
        or (role_name == "股票专职Agent" and primary_asset == AssetClass.STOCK)
        or (role_name == "ETF专职Agent" and primary_asset == AssetClass.ETF)
    ):
        focus_mode = "FULL"
    else:
        focus_mode = "LIGHT_CROSS"

    event_ids = [e.doc_id for e in bundle.events[:2]]
    macro_ids = [e.doc_id for e in bundle.macro_events[:2]]

    def fallback() -> SpecialistReport:
        horizon_cn = "中长线[配置]" if horizon == HorizonTag.ALLOCATION else "短周期[波段]"
        if role_name == "贵金属专职Agent":
            refs = _valid_metric_refs(snapshot, ["Q-PM-TIPS-CORR60", "Q-PM-GSR", "Q-PM-PREM", "Q-GEN-VOL20"]) + event_ids[:1]
            risks = []
            if bundle.metadata.structure_type == "LEVERAGED":
                risks.append("标的使用杠杆/衍生品结构，存在长期波动率损耗与每日再平衡偏离。")
            if snapshot.get_value("Q-PM-HAVEN-BREAKDOWN") == 1.0:
                risks.append("与美股 SPY 60日相关性转正(>0.4)，避险对冲属性阶段性减弱。")
            if not risks:
                risks.append(f"贵金属维度({horizon_cn})需持续关注实际利率变化与资金流向。")
            return SpecialistReport(
                department_role=role_name,
                focus_mode=focus_mode,
                summary=f"[{focus_mode}] 从贵金属与避险视角评估 {bundle.symbol}（当前结构：{bundle.metadata.structure_type or '参考对照'}）。",
                key_risks=risks,
                buffers=[f"参考黄金/白银比与实际利率联动指标作为对冲锚点。"],
                key_assumptions=["假设后续美债实际利率与美元未出现单边极端飙升。"],
                evidence_refs=refs or ["Q-GEN-VOL20"],
            )
        if role_name == "股票专职Agent":
            refs = _valid_metric_refs(snapshot, ["Q-STK-DEBT-ASSETS", "Q-STK-EARN-DAYS", "Q-STK-IDIO-VOL", "Q-GEN-MDD"]) + event_ids[:1]
            risks = []
            if bundle.metadata.sec_probe_or_restatement or bundle.metadata.late_filing or bundle.metadata.audit_issue:
                risks.append("治理与财报合规存在重大硬伤（SEC询问/迟交财报/审计异常）。")
            if bundle.metadata.fcf_negative_2y:
                risks.append("连续两年自由现金流为负，内生造血能力承压。")
            if not risks:
                risks.append(f"个股维度({horizon_cn})关注特质残差波动与估值/业绩匹配。")
            return SpecialistReport(
                department_role=role_name,
                focus_mode=focus_mode,
                summary=f"[{focus_mode}] 从美股公司基本面与治理排雷视角评估 {bundle.symbol}。",
                key_risks=risks,
                buffers=["日均成交额与流动性尚可支持常规仓位进出。" if (snapshot.get_value("Q-GEN-ADV20") or 0) >= 5_000_000 else "需严控单日成交占比。"],
                key_assumptions=["假设不存在未披露的表外负债或突发监管诉讼。"],
                evidence_refs=refs or ["Q-GEN-MDD"],
            )
        if role_name == "ETF专职Agent":
            refs = _valid_metric_refs(snapshot, ["Q-ETF-PREM", "Q-PM-PREM", "Q-ETF-CR10", "Q-ETF-TE", "Q-GEN-SPREAD"]) + event_ids[:1]
            risks = []
            prem = snapshot.get_value("Q-ETF-PREM") or snapshot.get_value("Q-PM-PREM")
            if prem is not None and prem > 1.0:
                risks.append(f"场内收盘溢价率达 {prem:.2f}%，存在二级市场追高或底层流动性滞后错配。")
            cr10 = snapshot.get_value("Q-ETF-CR10")
            if cr10 is not None and cr10 > 60:
                risks.append(f"前十大重仓集中度 {cr10:.1f}%，存在表面分散实则重仓集中风险。")
            if not risks:
                risks.append("需持续监测二级市场买卖价差与底层资产流动性匹配度。")
            return SpecialistReport(
                department_role=role_name,
                focus_mode=focus_mode,
                summary=f"[{focus_mode}] 从 ETF 结构、折溢价及双层流动性错配视角评估 {bundle.symbol}。",
                key_risks=risks,
                buffers=["ETF 具备分散单一标的特质风险的基础结构。"],
                key_assumptions=["假设做市商申赎机制在压力行情下保持正常运作。"],
                evidence_refs=refs or ["Q-GEN-SPREAD"],
            )
        # 宏观联动Agent
        refs = _valid_metric_refs(snapshot, ["Q-GEN-SPY-BETA", "Q-GEN-SPY-CORR60", "Q-PM-MACRO-DAYS", "Q-GEN-VAR95"]) + macro_ids
        var95 = snapshot.get_value("Q-GEN-VAR95")
        var95_str = f"{var95}%" if var95 is not None else "暂无"
        return SpecialistReport(
            department_role=role_name,
            focus_mode="FULL",
            summary=f"[FULL] 从美股宏观利率、美元及跨资产波动传导视角评估 {bundle.symbol}。",
            key_risks=[f"宏观窗口倒计时及跨资产相关性波动（95%单日VaR={var95_str}）。"],
            buffers=["已将美股基准 β 与尾部 ES 纳入量化底座监测。"],
            key_assumptions=["假设宏观日历事件未引发流动性系统性踩踏。"],
            evidence_refs=refs or ["Q-GEN-VAR95"],
        )

    sys_prompt = (
        f"你是 1 人 AI 风控公司第 2 部门的【{role_name}】（执行深度：{focus_mode}）。"
        "严禁自己编造或心算数字，所有引用必须来自提供的 quant_metrics 键名（如 Q-GEN-VOL20）或 events 的 doc_id。"
        f"当前评估周期：{horizon.value}。重点检查：{focus_note or '常规入场前排雷'}。"
    )
    user_prompt = _context_payload(snapshot, bundle, focus_note)
    report, mode = await router.generate_structured(
        tier=ModelTier.FAST,
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        schema_cls=SpecialistReport,
        fallback_fn=fallback,
    )
    report.department_role = role_name
    report.focus_mode = focus_mode
    return report, mode


async def run_specialist_briefs(
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    horizon: HorizonTag,
    router: LLMRouter,
    focus_note: str = "",
) -> Tuple[List[SpecialistReport], str]:
    """Run all 4 Department 2 specialist agents concurrently via asyncio.gather."""
    roles = ["贵金属专职Agent", "股票专职Agent", "ETF专职Agent", "宏观联动Agent"]
    results = await asyncio.gather(
        *[
            _run_one_specialist(r, bundle.asset_class, snapshot, bundle, horizon, router, focus_note)
            for r in roles
        ]
    )
    reports = [r[0] for r in results]
    modes = {r[1] for r in results}
    if modes == {"LIVE"}:
        overall_mode = "LIVE"
    elif "LIVE" in modes:
        overall_mode = "PARTIAL_FALLBACK"
    else:
        overall_mode = "RULE_BASED_FALLBACK"
    return reports, overall_mode
