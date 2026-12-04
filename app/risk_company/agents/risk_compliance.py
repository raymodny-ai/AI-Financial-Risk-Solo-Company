"""Department 4: Three-perspective risk rating + deterministic line-level provenance verifier."""
import json
from typing import List, Optional, Set, Tuple

from app.risk_company.agents.schemas import (
    ClaimRef,
    DebateTranscript,
    PerspectiveAssessment,
    ProvenanceIssue,
    RiskAssessmentDraft,
    RiskAssessmentResult,
    RiskRating,
    SpecialistReport,
)
from app.risk_company.data_providers.schemas import HorizonTag, MarketDataBundle
from app.risk_company.llm.router import LLMRouter, ModelTier
from app.risk_company.quant.schemas import QuantSnapshot, RuleEvaluationResult


def verify_provenance(
    claims: List[ClaimRef],
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    perspectives: Optional[List[PerspectiveAssessment]] = None,
    briefs: Optional[List[SpecialistReport]] = None,
    debate: Optional[DebateTranscript] = None,
) -> List[ProvenanceIssue]:
    """Verify non-empty claims, valid metric/doc anchors across all sections, and matching numbers."""
    valid_doc_ids: Set[str] = {e.doc_id for e in (bundle.events + bundle.macro_events)}
    valid_metric_ids: Set[str] = set(snapshot.metrics.keys())
    issues: List[ProvenanceIssue] = []

    if snapshot.sample_days == 0:
        return [
            ProvenanceIssue(
                claim_text="<NO_DATA>",
                bad_ref="<EMPTY_BARS>",
                reason="标的无有效日线行情数据，无法建立量化溯源基准",
            )
        ]

    if not claims:
        issues.append(
            ProvenanceIssue(
                claim_text="<EMPTY_CLAIMS>",
                bad_ref="<MISSING>",
                reason="风控报告未提供任何带溯源锚点的关键陈述 (claims 不能为空)",
            )
        )

    for claim in claims:
        if not claim.evidence_refs:
            issues.append(
                ProvenanceIssue(
                    claim_text=claim.text,
                    bad_ref="<MISSING>",
                    reason="关键陈述缺少任何指标或文档溯源引用",
                )
            )
            continue

        for ref in claim.evidence_refs:
            if ref not in valid_metric_ids and ref not in valid_doc_ids:
                issues.append(
                    ProvenanceIssue(
                        claim_text=claim.text,
                        bad_ref=ref,
                        reason=f"引用 ID '{ref}' 不存在于本次量化快照或输入资讯中",
                    )
                )

        for mid, cited_val in claim.cited_values.items():
            metric = snapshot.metrics.get(mid)
            if metric is None or metric.value is None:
                issues.append(
                    ProvenanceIssue(
                        claim_text=claim.text,
                        bad_ref=mid,
                        reason=f"引用的数值指标 '{mid}' 在快照中不存在或不可用",
                    )
                )
                continue
            tol = max(0.05, 0.02 * abs(metric.value))
            if abs(cited_val - metric.value) > tol:
                issues.append(
                    ProvenanceIssue(
                        claim_text=claim.text,
                        bad_ref=mid,
                        reason=f"数值不一致：{mid} 报告引用 {cited_val}，快照实际为 {metric.value}",
                    )
                )

    # Also verify evidence_refs in perspectives, specialist briefs, and debate rounds
    def _check_refs(section_label: str, refs: List[str]) -> None:
        for ref in refs:
            if ref not in valid_metric_ids and ref not in valid_doc_ids:
                issues.append(
                    ProvenanceIssue(
                        claim_text=section_label,
                        bad_ref=ref,
                        reason=f"{section_label} 引用了不存在的 ID '{ref}'",
                    )
                )

    for p in (perspectives or []):
        _check_refs(f"视角({p.perspective})", p.evidence_refs)
    for b in (briefs or []):
        _check_refs(f"简报({b.department_role})", b.evidence_refs)
    if debate is not None:
        for rd in debate.rounds:
            _check_refs(f"辩论第{rd.round_num}轮", rd.evidence_refs)

    return issues


def _aggregate_ratings(perspectives: List[PerspectiveAssessment], forced_high_red: bool) -> RiskRating:
    if forced_high_red:
        return RiskRating.HIGH_RED
    ratings = [p.rating for p in perspectives]
    if ratings.count(RiskRating.HIGH_RED) >= 2:
        return RiskRating.HIGH_RED
    if RiskRating.HIGH_RED in ratings or ratings.count(RiskRating.MEDIUM_YELLOW) >= 2:
        return RiskRating.MEDIUM_YELLOW
    if RiskRating.MEDIUM_YELLOW in ratings:
        return RiskRating.MEDIUM_YELLOW
    return RiskRating.LOW_GREEN


async def run_risk_and_provenance(
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    briefs: List[SpecialistReport],
    debate: DebateTranscript,
    rules: RuleEvaluationResult,
    horizon: HorizonTag,
    router: LLMRouter,
) -> Tuple[RiskAssessmentResult, str]:
    """Run 3-perspective risk grading, verify provenance across all sections, and enforce hard vetoes."""
    valid_metrics = [k for k, m in snapshot.metrics.items() if m.value is not None]
    anchor_id = valid_metrics[0] if valid_metrics else None
    mdd = snapshot.get_value("Q-GEN-MDD")
    es95 = snapshot.get_value("Q-GEN-ES95")

    def fallback() -> RiskAssessmentDraft:
        if snapshot.sample_days == 0:
            summary = f"标的 {bundle.symbol} 缺少有效日线行情数据，强制高风险拦截。"
            base_rating = RiskRating.HIGH_RED
            refs: List[str] = []
        elif rules.forced_high_red:
            base_rating = RiskRating.HIGH_RED
            summary = f"触发硬风控否决红线（{rules.red_vetoes[0].message}），综合评级强制红灯。"
            refs = [r for t in rules.red_vetoes + rules.yellow_alerts for r in t.evidence_refs if r in snapshot.metrics]
        elif rules.yellow_alerts:
            base_rating = RiskRating.MEDIUM_YELLOW
            summary = f"存在 {len(rules.yellow_alerts)} 项警戒信号（{rules.yellow_alerts[0].message}），建议谨慎观察。"
            refs = [r for t in rules.yellow_alerts for r in t.evidence_refs if r in snapshot.metrics]
        else:
            base_rating = RiskRating.LOW_GREEN
            mdd_str = f"{mdd}%" if mdd is not None else "暂无"
            es95_str = f"{es95}%" if es95 is not None else "暂无"
            summary = f"未触发红黄线，历史最大回撤 {mdd_str} / 95% ES {es95_str}，处于可控候选区间。"
            refs = [anchor_id] if anchor_id else []

        if not refs and anchor_id:
            refs = [anchor_id]

        perspectives = [
            PerspectiveAssessment(
                perspective="conservative",
                rating=RiskRating.HIGH_RED if rules.forced_high_red else (RiskRating.MEDIUM_YELLOW if rules.yellow_alerts else RiskRating.LOW_GREEN),
                tolerance_note="严格一票否决与尾部优先",
                rationale=summary,
                evidence_refs=refs,
            ),
            PerspectiveAssessment(
                perspective="neutral",
                rating=base_rating,
                tolerance_note="均衡风险收益比",
                rationale=summary,
                evidence_refs=refs,
            ),
            PerspectiveAssessment(
                perspective="aggressive",
                rating=RiskRating.HIGH_RED if rules.forced_high_red else (RiskRating.LOW_GREEN if not rules.yellow_alerts else RiskRating.MEDIUM_YELLOW),
                tolerance_note="容忍常规波动但不突破硬红线",
                rationale=summary,
                evidence_refs=refs,
            ),
        ]
        claims = [ClaimRef(text=summary, evidence_refs=refs)] if refs else []
        if "Q-GEN-MDD" in snapshot.metrics and mdd is not None:
            claims.append(
                ClaimRef(
                    text=f"历史最大回撤为 {mdd}%",
                    evidence_refs=["Q-GEN-MDD"],
                    cited_values={"Q-GEN-MDD": mdd},
                )
            )
        return RiskAssessmentDraft(perspectives=perspectives, executive_summary=summary, claims=claims)

    sys_prompt = (
        "你是第 4 部门【独立风控与溯源质检部】。请分别站在 保守(conservative)、中性(neutral)、激进(aggressive) 三个风控视角评估，"
        "并输出 executive_summary 与非空的 claims 列表（每条 claim 必须包含合法 evidence_refs，涉及具体数值时必须填入 cited_values 映射）。"
        "严禁编造不存在的指标 ID 或数字。"
    )
    payload = {
        "symbol": snapshot.symbol,
        "horizon": horizon.value,
        "forced_high_red": rules.forced_high_red,
        "rules": rules.model_dump(),
        "quant_metrics": {k: v.model_dump() for k, v in snapshot.metrics.items()},
        "valid_doc_ids": [e.doc_id for e in (bundle.events + bundle.macro_events)],
        "debate": debate.model_dump(),
        "briefs": [b.model_dump() for b in briefs],
    }

    draft, mode = await router.generate_structured(
        tier=ModelTier.REASONING,
        system_prompt=sys_prompt,
        user_prompt=json.dumps(payload, ensure_ascii=False),
        schema_cls=RiskAssessmentDraft,
        fallback_fn=fallback,
    )

    issues = verify_provenance(
        draft.claims,
        snapshot,
        bundle,
        perspectives=draft.perspectives,
        briefs=briefs,
        debate=debate,
    )
    regenerated = False
    if issues and snapshot.sample_days > 0:
        regenerated = True
        retry_prompt = json.dumps(
            {
                **payload,
                "provenance_fix_required": [i.model_dump() for i in issues],
            },
            ensure_ascii=False,
        )
        draft, mode = await router.generate_structured(
            tier=ModelTier.REASONING,
            system_prompt=sys_prompt + "\n上一次生成存在溯源错误，请严格修正为合法引用并保证 claims 非空。",
            user_prompt=retry_prompt,
            schema_cls=RiskAssessmentDraft,
            fallback_fn=fallback,
        )
        issues = verify_provenance(
            draft.claims,
            snapshot,
            bundle,
            perspectives=draft.perspectives,
            briefs=briefs,
            debate=debate,
        )

    provenance_passed = len(issues) == 0
    exec_summary = draft.executive_summary
    if not provenance_passed and "[⚠️ 溯源未通过]" not in exec_summary:
        exec_summary = f"[⚠️ 溯源未通过] {exec_summary}"

    final_rating = _aggregate_ratings(draft.perspectives, rules.forced_high_red)
    if rules.forced_high_red and "[硬红线强制拦截]" not in exec_summary:
        exec_summary = f"[硬红线强制拦截] {exec_summary}"

    return (
        RiskAssessmentResult(
            final_rating=final_rating,
            forced_high_red=rules.forced_high_red,
            perspectives=draft.perspectives,
            executive_summary=exec_summary,
            claims=draft.claims,
            provenance_passed=provenance_passed,
            provenance_issues=issues,
            regenerated=regenerated,
        ),
        mode,
    )
