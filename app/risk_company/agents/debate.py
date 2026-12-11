"""Department 3: Two-stage context-isolated Bull vs Bear adversarial debate agent."""
import asyncio
import json
import os
from typing import Any, Dict, List, Optional, Tuple

from app.risk_company.agents.context_compact import (
    compact_briefs_for_llm,
    compact_metrics_for_llm,
    compact_rules_for_llm,
)
from app.risk_company.agents.schemas import (
    DebateRound,
    DebateTranscript,
    SideArgument,
    SpecialistReport,
)
from app.risk_company.data_providers.schemas import HorizonTag
from app.risk_company.llm.router import LLMRouter, ModelTier
from app.risk_company.quant.schemas import QuantSnapshot, RuleEvaluationResult


def _merge_debate_modes(modes: List[str]) -> str:
    uniq = set(modes)
    if uniq == {"LIVE"}:
        return "LIVE"
    if "LIVE" in uniq:
        return "PARTIAL_FALLBACK"
    return "RULE_BASED_FALLBACK"


async def run_bull_advocate(
    snapshot: QuantSnapshot,
    briefs: List[SpecialistReport],
    rules: RuleEvaluationResult,
    horizon: HorizonTag,
    router: LLMRouter,
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    skill_snippets: Optional[List[str]] = None,
) -> Tuple[SideArgument, str]:
    """Stage 1 (isolated): Bull analyst searches strictly for safety margins, catalysts, and buffers."""
    base_refs = [k for k, m in snapshot.metrics.items() if m.value is not None][:4]
    adv20 = snapshot.get_value("Q-GEN-ADV20")
    mdd = snapshot.get_value("Q-GEN-MDD")

    def fallback() -> SideArgument:
        liq_note = f"近20日日均成交额约 ${adv20:,.0f}，" if adv20 is not None else ""
        mdd_note = f"历史最大回撤 {mdd}% 处于可量化观测范围。" if mdd is not None else "等待更多历史回撤样本以验证安全边际。"
        return SideArgument(
            side="BULL",
            thesis=f"{snapshot.symbol} ({horizon.value}) {liq_note}{mdd_note}",
            key_evidence_refs=base_refs or ["Q-GEN-VOL20"],
            invalidation_triggers=["若触发核心硬红线或成交额跌破安全阈，做多逻辑失效"],
            confidence=0.45 if rules.forced_high_red else 0.65,
        )

    lesson_hint = ""
    if historical_lessons:
        lesson_hint = "\n【历史误判警示】：" + "；".join(str(l.get("lesson_text", ""))[:100] for l in historical_lessons[:3])
    skill_block = "\n\n【辩论核查技能框架】\n" + "\n\n".join(skill_snippets) if skill_snippets else ""

    sys_prompt = (
        "你是第 3 部门上下文隔离的【做多研究员】。"
        "你只能从安全边际、流动性缓冲与潜在上行催化角度立论，严禁编造任何未提供的指标 ID 或数值。"
        "请额外评估【仓位与赔率非对称性】：结合当前盈亏比，区分小仓试探与重仓配置在安全边际上的差异。"
        f"{lesson_hint}{skill_block}"
    )
    payload: Dict[str, Any] = {
        "symbol": snapshot.symbol,
        "horizon": horizon.value,
        "quant_metrics": compact_metrics_for_llm(snapshot),
        "rules": compact_rules_for_llm(rules),
        "specialist_briefs": compact_briefs_for_llm(briefs),
    }
    if historical_lessons:
        payload["historical_lessons"] = historical_lessons[:3]
    arg, mode = await router.generate_structured(
        tier=ModelTier.FAST,
        system_prompt=sys_prompt,
        user_prompt=json.dumps(payload, ensure_ascii=False),
        schema_cls=SideArgument,
        fallback_fn=fallback,
    )
    arg.side = "BULL"
    return arg, mode


async def run_bear_advocate(
    snapshot: QuantSnapshot,
    briefs: List[SpecialistReport],
    rules: RuleEvaluationResult,
    horizon: HorizonTag,
    router: LLMRouter,
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    skill_snippets: Optional[List[str]] = None,
) -> Tuple[SideArgument, str]:
    """Stage 1 (isolated red-team): Bear analyst hunts exclusively for tail, valuation, and correlation flaws."""
    base_refs = [k for k, m in snapshot.metrics.items() if m.value is not None][:4]
    veto_msgs = [v.message for v in rules.red_vetoes]
    alert_msgs = [a.message for a in rules.yellow_alerts]

    def fallback() -> SideArgument:
        if veto_msgs:
            thesis = f"红队看空警示：已触发硬红线（{'；'.join(veto_msgs)}），下行与合规风险显著高于常规阈值。"
        elif alert_msgs:
            thesis = f"红队看空警示：存在规则警戒（{'；'.join(alert_msgs)}），尾部及相关性集中风险不容低估。"
        else:
            thesis = "红队看空警示：即便暂无规则硬红线，仍须防范跨资产相关性突增与事件跳空。"
        return SideArgument(
            side="BEAR",
            thesis=thesis,
            key_evidence_refs=base_refs or ["Q-GEN-MDD"],
            invalidation_triggers=veto_msgs + alert_msgs or ["若流动性恶化且突破 95% ES，风险将加速暴露"],
            confidence=0.85 if rules.forced_high_red else 0.68,
        )

    lesson_hint = ""
    if historical_lessons:
        lesson_hint = "\n【历史误判警示】：" + "；".join(str(l.get("lesson_text", ""))[:100] for l in historical_lessons[:3])
    skill_block = "\n\n【辩论核查技能框架】\n" + "\n\n".join(skill_snippets) if skill_snippets else ""

    sys_prompt = (
        "你是第 3 部门上下文隔离的【红队做空研究员】。"
        "你必须站在最严苛的排雷视角，专注挖掘流动性错配、估值泡沫、高杠杆与组合相关性集中风险，严禁编造数据。"
        "请额外评估【仓位与赔率非对称性】：明确指出在当前波动与回撤结构下，重仓配置相比小仓试探会如何放大尾部破产风险。"
        f"{lesson_hint}{skill_block}"
    )
    payload: Dict[str, Any] = {
        "symbol": snapshot.symbol,
        "horizon": horizon.value,
        "quant_metrics": compact_metrics_for_llm(snapshot),
        "rules": compact_rules_for_llm(rules),
        "specialist_briefs": compact_briefs_for_llm(briefs),
    }
    if historical_lessons:
        payload["historical_lessons"] = historical_lessons[:3]
    arg, mode = await router.generate_structured(
        tier=ModelTier.FAST,
        system_prompt=sys_prompt,
        user_prompt=json.dumps(payload, ensure_ascii=False),
        schema_cls=SideArgument,
        fallback_fn=fallback,
    )
    arg.side = "BEAR"
    return arg, mode


async def run_debate_moderator(
    snapshot: QuantSnapshot,
    rules: RuleEvaluationResult,
    horizon: HorizonTag,
    bull_arg: SideArgument,
    bear_arg: SideArgument,
    router: LLMRouter,
    rounds: int = 2,
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    skill_snippets: Optional[List[str]] = None,
) -> Tuple[DebateTranscript, str]:
    """Stage 2 (REASONING): Moderator synthesizes isolated Bull & Bear briefs into structured rounds."""
    clamped_rounds = 1 if rounds <= 1 else 2

    def fallback() -> DebateTranscript:
        base_refs = list(dict.fromkeys(
            (bull_arg.key_evidence_refs or [])
            + (bear_arg.key_evidence_refs or [])
            + [k for k, m in snapshot.metrics.items() if m.value is not None][:4]
        ))[:6]
        veto_msgs = [v.message for v in rules.red_vetoes]
        alert_msgs = [a.message for a in rules.yellow_alerts]
        es95 = snapshot.get_value("Q-GEN-ES95")
        es95_str = f"{es95}%" if es95 is not None else "暂无有效数据"

        r1 = DebateRound(
            round_num=1,
            bull_argument=f"看多立论(信心 {bull_arg.confidence:.0%})：{bull_arg.thesis}",
            bear_argument=f"看空质询(信心 {bear_arg.confidence:.0%})：{bear_arg.thesis}",
            evidence_refs=base_refs,
        )
        round_list = [r1]
        if clamped_rounds == 2:
            round_list.append(
                DebateRound(
                    round_num=2,
                    bull_argument=f"第二轮收敛({horizon.value})：若严守失效触发器（{'；'.join(bull_arg.invalidation_triggers[:2]) or '预设止损'}），仍可控制单一仓位敞口。",
                    bear_argument=f"第二轮反驳：须重点验证红队触发条件（{'；'.join(bear_arg.invalidation_triggers[:2]) or '尾部相关性飙升'}），防止安全边际在波动放大期快速坍塌。",
                    evidence_refs=base_refs,
                )
            )
        divergences = (
            [f"核心分歧：多方强调配置安全边际，空方紧盯硬红线（{veto_msgs[0]}）"]
            if veto_msgs
            else ["核心分歧：当前缓冲空间与相关性/尾部亏损风险的权重分配。"]
        )
        triggers = list(dict.fromkeys(veto_msgs + alert_msgs + bear_arg.invalidation_triggers))
        if not triggers:
            triggers = [f"若单日跌幅突破 95% ES ({es95_str}) 且成交量萎缩，立即停止介入。"]
        return DebateTranscript(
            rounds=round_list,
            core_divergences=divergences,
            downside_liquidity_triggers=triggers,
            evidence_refs=base_refs,
        )

    lesson_hint = ""
    if historical_lessons:
        lesson_hint = "\n【历史误判警示】：" + "；".join(str(l.get("lesson_text", ""))[:100] for l in historical_lessons[:3])
    skill_block = "\n\n【辩论核查技能框架】\n" + "\n\n".join(skill_snippets) if skill_snippets else ""

    sys_prompt = (
        f"你是第 3 部门【多空对抗辩论主持】。双方研究员已彼此隔离完成独立立论，请围绕 QuantSnapshot 与双边立论，"
        f"裁决并生成严格 {clamped_rounds} 轮实质性交锋。重点提炼不可调和的核心分歧、下行止损触发器，"
        f"并在辩论收敛中显式对比【小仓试探 vs 重仓配置】的仓位与赔率非对称性。"
        f"所有 evidence_refs 必须严格引用已有指标 ID 或 doc_id。{lesson_hint}{skill_block}"
    )
    user_prompt = json.dumps(
        {
            "symbol": snapshot.symbol,
            "horizon": horizon.value,
            "quant_metrics": compact_metrics_for_llm(snapshot),
            "rules": compact_rules_for_llm(rules),
            "bull_argument": bull_arg.model_dump(),
            "bear_argument": bear_arg.model_dump(),
            "required_rounds": clamped_rounds,
        },
        ensure_ascii=False,
    )
    transcript, mode = await router.generate_structured(
        tier=ModelTier.REASONING,
        system_prompt=sys_prompt,
        user_prompt=user_prompt,
        schema_cls=DebateTranscript,
        fallback_fn=fallback,
    )
    if not transcript.rounds:
        return fallback(), "RULE_BASED_FALLBACK"
    return transcript, mode


async def run_bull_bear_debate(
    snapshot: QuantSnapshot,
    briefs: List[SpecialistReport],
    rules: RuleEvaluationResult,
    horizon: HorizonTag,
    router: LLMRouter,
    rounds: int = 2,
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    max_playbooks: int = 2,
) -> Tuple[DebateTranscript, str]:
    """Run Stage 1 parallel isolated advocates (FAST) then Stage 2 moderator synthesis (REASONING)."""
    skill_snippets: List[str] = []
    try:
        from app.risk_company.skills.loader import SKILL_LOADER

        active_rules = [t.rule_id for t in (rules.red_vetoes + rules.yellow_alerts)]
        matched = SKILL_LOADER.match_playbooks(
            department="debate",
            asset_class=snapshot.asset_class.value,
            active_rule_ids=active_rules,
            max_count=max_playbooks,
        )
        skill_snippets = [m.rendered_snippet for m in matched]
    except ImportError:
        pass

    bull_router = router.for_provider(os.getenv("DEBATE_BULL_PROVIDER"))
    bear_router = router.for_provider(os.getenv("DEBATE_BEAR_PROVIDER"))

    (bull_arg, bull_mode), (bear_arg, bear_mode) = await asyncio.gather(
        run_bull_advocate(
            snapshot, briefs, rules, horizon, bull_router, historical_lessons=historical_lessons, skill_snippets=skill_snippets
        ),
        run_bear_advocate(
            snapshot, briefs, rules, horizon, bear_router, historical_lessons=historical_lessons, skill_snippets=skill_snippets
        ),
    )
    transcript, mod_mode = await run_debate_moderator(
        snapshot,
        rules,
        horizon,
        bull_arg,
        bear_arg,
        router,
        rounds=rounds,
        historical_lessons=historical_lessons,
        skill_snippets=skill_snippets,
    )
    return transcript, _merge_debate_modes([bull_mode, bear_mode, mod_mode])
