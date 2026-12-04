"""Department 3: Bull vs Bear adversarial debate agent."""
import json
from typing import List, Tuple

from app.risk_company.agents.schemas import (
    DebateRound,
    DebateTranscript,
    SpecialistReport,
)
from app.risk_company.data_providers.schemas import HorizonTag
from app.risk_company.llm.router import LLMRouter, ModelTier
from app.risk_company.quant.schemas import QuantSnapshot, RuleEvaluationResult


async def run_bull_bear_debate(
    snapshot: QuantSnapshot,
    briefs: List[SpecialistReport],
    rules: RuleEvaluationResult,
    horizon: HorizonTag,
    router: LLMRouter,
    rounds: int = 2,
) -> Tuple[DebateTranscript, str]:
    """Run 1-2 rounds of adversarial Bull vs Bear debate to surface tail & liquidity risks."""
    clamped_rounds = 1 if rounds <= 1 else 2

    def fallback() -> DebateTranscript:
        base_refs = [k for k, m in snapshot.metrics.items() if m.value is not None][:4]
        veto_msgs = [v.message for v in rules.red_vetoes]
        alert_msgs = [a.message for a in rules.yellow_alerts]
        mdd = snapshot.get_value("Q-GEN-MDD")
        es95 = snapshot.get_value("Q-GEN-ES95")
        adv20 = snapshot.get_value("Q-GEN-ADV20")
        mdd_str = f"{mdd}%" if mdd is not None else "暂无有效数据"
        es95_str = f"{es95}%" if es95 is not None else "暂无有效数据"

        r1 = DebateRound(
            round_num=1,
            bull_argument=(
                f"看多方认为 {snapshot.symbol} 近20日日均成交额约 ${adv20:,.0f}，常规市场环境下可满足个人仓位进出；"
                if adv20 is not None
                else f"看多方认为 {snapshot.symbol} 具备独立配置逻辑，"
            )
            + (
                f"历史最大回撤 {mdd_str} 与单日95% ES {es95_str} 属于可观测范围。"
                if (mdd is not None or es95 is not None)
                else "但当前尚缺量化历史回撤与尾部亏损数据，需等待日线数据补充后验证。"
            ),
            bear_argument=(
                f"看空排雷方反驳：当前已触发硬红线（{'；'.join(veto_msgs)}），属于结构或合规层面的不可忽视陷阱。"
                if veto_msgs
                else f"看空排雷方反驳：即使未触发硬否决，仍存在警戒信号（{'；'.join(alert_msgs) if alert_msgs else '尾部相关性突变风险'}），入场安全边际需再打折扣。"
            ),
            evidence_refs=base_refs,
        )
        round_list = [r1]
        if clamped_rounds == 2:
            round_list.append(
                DebateRound(
                    round_num=2,
                    bull_argument=f"第二轮辩护：在 {horizon.value} 周期下，若严守仓位与分批节奏，可部分缓冲短期波动。",
                    bear_argument="第二轮质询：一旦出现跨资产流动性收紧或事件窗口跳空，估值缓冲将迅速失效，必须明确止损/弃买红线。",
                    evidence_refs=base_refs,
                )
            )
        divergences = (
            [f"核心分歧：多方看重流动性与配置逻辑，空方紧盯硬红线（{veto_msgs[0]}）"]
            if veto_msgs
            else ["核心分歧：当前价格偏离与潜在尾部回撤是否已充分计价。"]
        )
        triggers = veto_msgs + alert_msgs
        if not triggers:
            triggers = [f"若单日跌幅突破 95% ES ({es95_str}) 且成交量萎缩，立即停止介入。"]
        return DebateTranscript(
            rounds=round_list,
            core_divergences=divergences,
            downside_liquidity_triggers=triggers,
            evidence_refs=base_refs,
        )

    sys_prompt = (
        f"你是第 3 部门【多空对抗辩论主持】。请围绕同一个 QuantSnapshot 与第 2 部门简报，"
        f"生成严格 {clamped_rounds} 轮看多与看空深度交锋。重点挖掘尾部风险、流动性踩踏触发点与假设漏洞。"
        "所有 evidence_refs 必须严格引用已有指标 ID 或 doc_id。"
    )
    user_prompt = json.dumps(
        {
            "symbol": snapshot.symbol,
            "horizon": horizon.value,
            "quant_metrics": {k: v.model_dump() for k, v in snapshot.metrics.items()},
            "rules": rules.model_dump(),
            "specialist_briefs": [b.model_dump() for b in briefs],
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
