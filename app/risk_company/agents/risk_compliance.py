"""Department 4: Three-perspective risk rating + deterministic line-level provenance verifier."""
import json
from typing import Any, Dict, List, Optional, Set, Tuple

from app.risk_company.agents.context_compact import (
    compact_briefs_for_llm,
    compact_debate_for_llm,
    compact_metrics_for_llm,
    compact_rules_for_llm,
    compact_tool_evidence_for_llm,
)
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
    tool_evidence: Optional[List[Dict[str, Any]]] = None,
) -> List[ProvenanceIssue]:
    """Verify non-empty claims, valid metric/doc/tool anchors across all sections, and matching numbers."""
    valid_doc_ids: Set[str] = {e.doc_id for e in (bundle.events + bundle.macro_events)}
    tool_metrics: Dict[str, float] = {}
    for tev in (tool_evidence or []):
        doc_id = str(tev.get("doc_id") or "").strip()
        if not doc_id:
            continue
        valid_doc_ids.add(doc_id)
        for mk, mv in (tev.get("metrics") or {}).items():
            if mv is not None:
                tool_metrics[f"{doc_id}.{mk}"] = float(mv)

    valid_metric_ids: Set[str] = set(snapshot.metrics.keys()) | set(tool_metrics.keys())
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
            if metric is not None and metric.value is not None:
                actual_val = metric.value
            elif mid in tool_metrics:
                actual_val = tool_metrics[mid]
            else:
                issues.append(
                    ProvenanceIssue(
                        claim_text=claim.text,
                        bad_ref=mid,
                        reason=f"引用的数值指标 '{mid}' 在快照或工具证据中不存在或不可用",
                    )
                )
                continue
            tol = max(0.05, 0.02 * abs(actual_val))
            if abs(cited_val - actual_val) > tol:
                issues.append(
                    ProvenanceIssue(
                        claim_text=claim.text,
                        bad_ref=mid,
                        reason=f"数值不一致：{mid} 报告引用 {cited_val}，实际基准为 {actual_val}",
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


def degrade_to_quant_only(
    snapshot: QuantSnapshot,
    rules: RuleEvaluationResult,
    issues: List[ProvenanceIssue],
    raw_draft: Optional[RiskAssessmentDraft] = None,
) -> RiskAssessmentResult:
    """Quarantine unverified AI output and fall back strictly to deterministic quant+rule wording."""
    mdd = snapshot.get_value("Q-GEN-MDD")
    es95 = snapshot.get_value("Q-GEN-ES95")
    mdd_str = f"{mdd}%" if mdd is not None else "暂无"
    es95_str = f"{es95}%" if es95 is not None else "暂无"

    if snapshot.sample_days == 0:
        det_summary = f"标的 {snapshot.symbol} 缺少有效日线行情数据，强制高风险拦截。"
        base_rating = RiskRating.HIGH_RED
    elif rules.forced_high_red:
        base_rating = RiskRating.HIGH_RED
        det_summary = f"触发硬风控否决红线（{rules.red_vetoes[0].message}），综合评级强制红灯。"
    elif rules.yellow_alerts:
        base_rating = RiskRating.MEDIUM_YELLOW
        det_summary = f"存在 {len(rules.yellow_alerts)} 项警戒信号（{rules.yellow_alerts[0].message}），历史最大回撤 {mdd_str} / 95% ES {es95_str}。"
    else:
        base_rating = RiskRating.LOW_GREEN
        det_summary = f"未触发硬红黄线，历史最大回撤 {mdd_str} / 95% ES {es95_str}。"

    exec_summary = f"[⚠️ 溯源未通过] [已强降级纯量化口径] {det_summary}"
    if rules.forced_high_red:
        exec_summary = f"[硬红线强制拦截] {exec_summary}"

    verified_claims: List[ClaimRef] = []
    if "Q-GEN-MDD" in snapshot.metrics and mdd is not None:
        verified_claims.append(
            ClaimRef(
                text=f"确定性量化快照记录历史最大回撤 {mdd}%",
                evidence_refs=["Q-GEN-MDD"],
                cited_values={"Q-GEN-MDD": mdd},
            )
        )

    safe_refs = [c.evidence_refs[0] for c in verified_claims] or (
        [k for k, m in snapshot.metrics.items() if m.value is not None][:1]
    )
    perspectives = [
        PerspectiveAssessment(
            perspective="conservative",
            rating=RiskRating.HIGH_RED if rules.forced_high_red else (RiskRating.MEDIUM_YELLOW if rules.yellow_alerts else RiskRating.LOW_GREEN),
            tolerance_note="溯源降级：纯量化与硬规则基线",
            rationale=det_summary,
            evidence_refs=safe_refs,
        ),
        PerspectiveAssessment(
            perspective="neutral",
            rating=base_rating,
            tolerance_note="溯源降级：纯量化与硬规则基线",
            rationale=det_summary,
            evidence_refs=safe_refs,
        ),
        PerspectiveAssessment(
            perspective="aggressive",
            rating=RiskRating.HIGH_RED if rules.forced_high_red else (RiskRating.LOW_GREEN if not rules.yellow_alerts else RiskRating.MEDIUM_YELLOW),
            tolerance_note="溯源降级：纯量化与硬规则基线",
            rationale=det_summary,
            evidence_refs=safe_refs,
        ),
    ]

    quarantined = None
    if raw_draft is not None:
        quarantined = json.dumps(
            {
                "executive_summary": raw_draft.executive_summary,
                "claims": [c.model_dump(mode="json") for c in raw_draft.claims],
            },
            ensure_ascii=False,
        )

    return RiskAssessmentResult(
        final_rating=base_rating,
        forced_high_red=rules.forced_high_red,
        perspectives=perspectives,
        executive_summary=exec_summary,
        claims=verified_claims,
        provenance_passed=False,
        provenance_issues=issues,
        regenerated=True,
        quarantined_raw_output=quarantined,
    )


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


def _merge_split_drafts(cons_draft: RiskAssessmentDraft, na_draft: RiskAssessmentDraft) -> RiskAssessmentDraft:
    """Merge independent Conservative red-team draft with Neutral+Aggressive draft."""
    chosen: Dict[str, PerspectiveAssessment] = {}
    for p in cons_draft.perspectives:
        if p.perspective.lower() == "conservative" and "conservative" not in chosen:
            chosen["conservative"] = p
    if "conservative" not in chosen and cons_draft.perspectives:
        chosen["conservative"] = cons_draft.perspectives[0]

    for p in na_draft.perspectives:
        key = p.perspective.lower()
        if key in {"neutral", "aggressive"} and key not in chosen:
            chosen[key] = p
    for p in na_draft.perspectives + cons_draft.perspectives:
        key = p.perspective.lower()
        if key not in chosen:
            chosen[key] = p

    ordered_perspectives = [chosen[k] for k in ("conservative", "neutral", "aggressive") if k in chosen]
    for k, v in chosen.items():
        if k not in {"conservative", "neutral", "aggressive"}:
            ordered_perspectives.append(v)

    merged_claims: List[ClaimRef] = []
    seen_claims = set()
    for c in list(cons_draft.claims) + list(na_draft.claims):
        sig = (c.text, tuple(c.evidence_refs))
        if sig not in seen_claims:
            seen_claims.add(sig)
            merged_claims.append(c)

    c_sum = (cons_draft.executive_summary or "").strip()
    na_sum = (na_draft.executive_summary or "").strip()
    if c_sum and na_sum and c_sum != na_sum:
        summary = f"[红队风控] {c_sum} | [综合评估] {na_sum}"
    else:
        summary = c_sum or na_sum
    return RiskAssessmentDraft(perspectives=ordered_perspectives, executive_summary=summary, claims=merged_claims)


async def run_risk_and_provenance(
    snapshot: QuantSnapshot,
    bundle: MarketDataBundle,
    briefs: List[SpecialistReport],
    debate: DebateTranscript,
    rules: RuleEvaluationResult,
    horizon: HorizonTag,
    router: LLMRouter,
    historical_lessons: Optional[List[Dict[str, Any]]] = None,
    tool_evidence: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[RiskAssessmentResult, str]:
    """Run Dept 4 split risk synthesis (Conservative red-team vs Neutral+Aggressive) + provenance gate."""
    import asyncio

    valid_metrics = [k for k, m in snapshot.metrics.items() if m.value is not None]
    anchor_id = valid_metrics[0] if valid_metrics else None
    mdd = snapshot.get_value("Q-GEN-MDD")
    es95 = snapshot.get_value("Q-GEN-ES95")

    def _base_draft(only_perspectives: set[str]) -> RiskAssessmentDraft:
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

        all_perspectives = [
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
        return RiskAssessmentDraft(
            perspectives=[p for p in all_perspectives if p.perspective in only_perspectives],
            executive_summary=summary,
            claims=claims,
        )

    def conservative_fallback() -> RiskAssessmentDraft:
        return _base_draft({"conservative"})

    def neutral_aggr_fallback() -> RiskAssessmentDraft:
        return _base_draft({"neutral", "aggressive"})

    lesson_hint = ""
    if historical_lessons:
        lesson_hint = "\n【历史误判警示】必须对照以下历史复盘教训核查是否存在同类盲区：" + "；".join(
            str(l.get("lesson_text", ""))[:120] for l in historical_lessons[:3]
        )

    portfolio_hint = ""
    max_corr = snapshot.get_value("Q-PORT-MAX-CORR")
    same_cls_cnt = snapshot.get_value("Q-PORT-SAME-CLASS-CNT")
    most_corr_sym = snapshot.most_correlated_symbol or "现有高相关持仓"
    if (max_corr is not None and max_corr >= 0.65) or (same_cls_cnt is not None and same_cls_cnt >= 2):
        portfolio_hint = (
            f"\n【组合级风控要求】当前标的与现有持仓最大相关性={max_corr}（最相关：{most_corr_sym}），"
            f"同资产类别已持仓={same_cls_cnt}只。必须在 executive_summary 或视角理由中明确给出“减仓对冲 / 替代 {most_corr_sym} 等已有持仓”的组合级操作建议。"
        )

    tool_ref_rule = (
        "若 cited_values 引用工具证据的数值，键名必须使用 'doc_id.指标名'（见 valid_tool_metric_keys），严禁仅写 doc_id 本身；每条 claim 请简明扼要（3-5条即可）。"
    )
    cons_sys_prompt = (
        "你是第 4 部门【红队独立风控评审 (Conservative)】。"
        "你只关注极端下行风险、尾部亏损、流动性枯竭与规则漏洞，禁止与进攻视角折中妥协。"
        f"请输出 perspectives=[conservative]、executive_summary 与非空 claims（每条必须附合法 evidence_refs 与 cited_values）。{tool_ref_rule}"
        f"{portfolio_hint}{lesson_hint}"
    )
    na_sys_prompt = (
        "你是第 4 部门【收益风险平衡与进取评估 (Neutral & Aggressive)】。"
        "请分别从 中性(neutral) 与 进取(aggressive) 两个视角综合评估赔率与缓冲，严禁编造不存在的指标 ID 或数字。"
        f"请输出 perspectives=[neutral, aggressive]、executive_summary 与非空 claims。{tool_ref_rule}"
        f"{portfolio_hint}{lesson_hint}"
    )
    payload: Dict[str, Any] = {
        "symbol": snapshot.symbol,
        "horizon": horizon.value,
        "forced_high_red": rules.forced_high_red,
        "rules": compact_rules_for_llm(rules),
        "quant_metrics": compact_metrics_for_llm(snapshot),
        "valid_doc_ids": [e.doc_id for e in (bundle.events + bundle.macro_events)] + [str(t.get("doc_id")) for t in (tool_evidence or []) if t.get("doc_id")],
        "valid_tool_metric_keys": [
            f"{t['doc_id']}.{mk}"
            for t in (tool_evidence or [])
            if t.get("doc_id")
            for mk in (t.get("metrics") or {})
        ],
        "debate": compact_debate_for_llm(debate),
        "briefs": compact_briefs_for_llm(briefs),
    }
    if tool_evidence:
        payload["tool_evidence"] = compact_tool_evidence_for_llm(tool_evidence)
    if historical_lessons:
        payload["historical_lessons"] = historical_lessons[:3]

    async def _run_pair(fix_note: str = "", issues_dump: Optional[List[Dict[str, Any]]] = None):
        user_obj = {**payload, "provenance_fix_required": issues_dump} if issues_dump is not None else payload
        u_txt = json.dumps(user_obj, ensure_ascii=False)
        (c_draft, m1), (na_draft, m2) = await asyncio.gather(
            router.generate_structured(
                tier=ModelTier.REASONING,
                system_prompt=cons_sys_prompt + fix_note,
                user_prompt=u_txt,
                schema_cls=RiskAssessmentDraft,
                fallback_fn=conservative_fallback,
            ),
            router.generate_structured(
                tier=ModelTier.REASONING,
                system_prompt=na_sys_prompt + fix_note,
                user_prompt=u_txt,
                schema_cls=RiskAssessmentDraft,
                fallback_fn=neutral_aggr_fallback,
            ),
        )
        modes = {m1, m2}
        if modes == {"LIVE"}:
            merged_mode = "LIVE"
        elif "LIVE" in modes:
            merged_mode = "PARTIAL_FALLBACK"
        else:
            merged_mode = "RULE_BASED_FALLBACK"
        return _merge_split_drafts(c_draft, na_draft), merged_mode

    draft, mode = await _run_pair()

    issues = verify_provenance(
        draft.claims,
        snapshot,
        bundle,
        perspectives=draft.perspectives,
        briefs=briefs,
        debate=debate,
        tool_evidence=tool_evidence,
    )
    regenerated = False
    if issues and snapshot.sample_days > 0:
        regenerated = True
        draft, mode = await _run_pair(
            fix_note="\n上一次生成存在溯源错误，请严格修正为合法引用并保证 claims 非空。",
            issues_dump=[i.model_dump() for i in issues],
        )
        issues = verify_provenance(
            draft.claims,
            snapshot,
            bundle,
            perspectives=draft.perspectives,
            briefs=briefs,
            debate=debate,
            tool_evidence=tool_evidence,
        )

    provenance_passed = len(issues) == 0
    if not provenance_passed and regenerated:
        return degrade_to_quant_only(snapshot, rules, issues, raw_draft=draft), "PROVENANCE_DEGRADED"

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
