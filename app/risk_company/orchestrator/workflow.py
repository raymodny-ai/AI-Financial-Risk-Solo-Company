"""5-Department StateGraph builder for Solo AI Risk Desk."""
import asyncio
from datetime import date
import time
from typing import Any, Callable, Dict

from app.risk_company.agents.risk_compliance import degrade_to_quant_only
from app.risk_company.agents.schemas import (
    DebateTranscript,
    RiskAssessmentResult,
    SpecialistReport,
)
from app.risk_company.data_providers.schemas import HorizonTag
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.graph import END, CompiledGraph, StateGraph
from app.risk_company.orchestrator.repository import WorkflowRepository, _merge_llm_modes
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.quant.schemas import QuantSnapshot, RuleEvaluationResult


def build_risk_graph(
    repo: WorkflowRepository,
    run_router: LLMRouter,
    *,
    quant_fn: Callable[..., QuantSnapshot],
    specialist_fn: Callable[..., Any],
    debate_fn: Callable[..., Any],
    risk_fn: Callable[..., Any],
) -> CompiledGraph:
    """Assemble and compile the 1+5 department StateGraph workflow."""

    def _quant_sync(state: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        as_of = date.fromisoformat(state["as_of_date"]) if state.get("as_of_date") else None
        horizon = HorizonTag(state["horizon_tag"])
        provider, thresholds, holdings_map, bundle = repo.load_quant_context(state)
        portfolio_holdings = repo.load_portfolio_holdings() if hasattr(repo, "load_portfolio_holdings") else []

        snapshot = quant_fn(
            bundle=bundle,
            provider=provider,
            horizon=horizon,
            watchlist_holdings=holdings_map,
            portfolio_holdings=portfolio_holdings,
            as_of_date=as_of,
        )
        rule_eval = evaluate_rules(snapshot, bundle, horizon, config=thresholds)
        dur = round((time.perf_counter() - t0) * 1000, 1)
        tl = list(state.get("timeline") or [])
        tl.append(
            {
                "node": "quant_node",
                "department": "1. 量化风控计算部",
                "status": "DONE",
                "duration_ms": dur,
                "detail": f"计算 {len(snapshot.metrics)} 项指标 · 规则初筛: {rule_eval.radar_status}",
            }
        )
        return {
            "quant_snapshot": snapshot.model_dump(mode="json"),
            "rule_eval": rule_eval.model_dump(mode="json"),
            "bundle_meta": {
                "name": bundle.metadata.name,
                "sector": bundle.metadata.sector,
                "structure_type": bundle.metadata.structure_type,
                "events": [e.model_dump(mode="json") for e in bundle.events],
                "macro_events": [e.model_dump(mode="json") for e in bundle.macro_events],
            },
            "timeline": tl,
        }

    async def quant_node(state: Dict[str, Any]) -> Dict[str, Any]:
        return await asyncio.to_thread(_quant_sync, state)

    def route_after_quant(state: Dict[str, Any]) -> str:
        if state.get("mode") == "RADAR":
            return "radar_done"
        snap_data = state.get("quant_snapshot") or {}
        rule_data = state.get("rule_eval") or {}
        is_hard_veto = snap_data.get("sample_days", 0) == 0 or bool(rule_data.get("forced_high_red"))
        if is_hard_veto and not state.get("bypass_hard_veto"):
            return "fast_veto"
        return "deep_continue"

    async def dispatch_node(state: Dict[str, Any]) -> Dict[str, Any]:
        """Department 1.5: LLM triage dispatcher proposing system seats + optional custom specialists."""
        t0 = time.perf_counter()
        from app.risk_company.agents.registry import SEAT_REGISTRY
        from app.risk_company.agents.specialists import (
            run_dispatch_triage,
            run_specialist_briefs as default_spec_fn,
        )

        # If caller injected a custom specialist_fn (e.g. unit test mock) or dispatch already confirmed, skip triage
        if specialist_fn is not default_spec_fn or (state.get("dispatch_confirmed") and state.get("dispatch_plan")):
            return {}

        bundle = await asyncio.to_thread(repo.load_bundle_for_state, state)
        snapshot = QuantSnapshot(**state["quant_snapshot"])
        rules = RuleEvaluationResult(**state["rule_eval"]) if state.get("rule_eval") else None
        run_state = {
            **state,
            "_snapshot": snapshot,
            "_bundle": bundle,
        }
        seats, custom_specs, dispatch_plan = await run_dispatch_triage(
            snapshot=snapshot,
            bundle=bundle,
            rules=rules,
            run_state=run_state,
            router=run_router,
            reg=SEAT_REGISTRY,
            enabled_seats=state.get("enabled_seats"),
            max_custom_specialists=int(state.get("max_custom_specialists", 1)),
        )
        dur = round((time.perf_counter() - t0) * 1000, 1)
        tl = list(state.get("timeline") or [])
        custom_names = [c.role_name for c in custom_specs]
        custom_hint = f" + 临时增派[{', '.join(custom_names)}]" if custom_names else ""
        gate_hint = "（等待创始人确认放行）" if state.get("require_dispatch_confirm") else ""
        tl.append(
            {
                "node": "dispatch_node",
                "department": "1.5 智能编组调度官",
                "status": "DONE",
                "duration_ms": dur,
                "detail": f"拟派 {len(seats)} 位系统专家{custom_hint}{gate_hint}",
            }
        )
        return {
            "dispatch_plan": dispatch_plan,
            "timeline": tl,
        }

    def route_after_dispatch(state: Dict[str, Any]) -> str:
        if state.get("require_dispatch_confirm") and not state.get("dispatch_confirmed"):
            return "await_dispatch"
        return "run_specialists"

    def dispatch_gate_node(state: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    async def specialists_node(state: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        bundle = await asyncio.to_thread(repo.load_bundle_for_state, state)
        snapshot = QuantSnapshot(**state["quant_snapshot"])
        rules = RuleEvaluationResult(**state["rule_eval"]) if state.get("rule_eval") else None
        horizon = HorizonTag(state["horizon_tag"])

        from app.risk_company.agents.specialists import (
            run_specialist_briefs as default_spec_fn,
            run_specialist_briefs_with_context,
        )

        new_evidences: list = []
        matched_skills: list = list(state.get("matched_skills") or [])
        dispatch_plan: Dict[str, Any] = dict(state.get("dispatch_plan") or {})
        if specialist_fn is default_spec_fn:
            briefs, mode, new_evidences, spec_skills, dispatch_plan = await run_specialist_briefs_with_context(
                snapshot=snapshot,
                bundle=bundle,
                horizon=horizon,
                router=run_router,
                focus_note=state.get("focus_note", ""),
                historical_lessons=state.get("historical_lessons") or [],
                rules=rules,
                enabled_seats=state.get("enabled_seats"),
                enabled_tools=state.get("enabled_tools"),
                max_tool_rounds=int(state.get("max_tool_rounds_per_seat", 2)),
                max_playbooks=int(state.get("max_playbooks_per_seat", 2)),
                max_custom_specialists=int(state.get("max_custom_specialists", 1)),
                preset_dispatch_plan=dispatch_plan or None,
                return_dispatch=True,
                state=state,
            )
            matched_skills = list(dict.fromkeys(matched_skills + spec_skills))
        else:
            briefs, mode = await specialist_fn(
                snapshot=snapshot,
                bundle=bundle,
                horizon=horizon,
                router=run_router,
                focus_note=state.get("focus_note", ""),
                historical_lessons=state.get("historical_lessons") or [],
            )

        dur = round((time.perf_counter() - t0) * 1000, 1)
        tl = list(state.get("timeline") or [])
        custom_cnt = sum(1 for b in briefs if getattr(b, "is_custom", False))
        custom_hint = f" · 含 {custom_cnt} 位 AI 临时增派" if custom_cnt else ""
        tl.append(
            {
                "node": "specialists_node",
                "department": "2. 专项情报分析部",
                "status": "DONE",
                "duration_ms": dur,
                "detail": f"{len(briefs)} 路智能编组简报完成{custom_hint} ({mode})",
            }
        )
        modes = list(state.get("dept_llm_modes") or []) + [mode]
        existing_ev = list(state.get("tool_evidence") or [])
        return {
            "specialist_briefs": [b.model_dump(mode="json") for b in briefs],
            "dispatch_plan": dispatch_plan,
            "tool_evidence": existing_ev + new_evidences,
            "matched_skills": matched_skills,
            "dept_llm_modes": modes,
            "llm_mode": _merge_llm_modes(modes),
            "timeline": tl,
        }

    async def debate_node(state: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        snapshot = QuantSnapshot(**state["quant_snapshot"])
        briefs = [SpecialistReport(**b) for b in state["specialist_briefs"]]
        rules = RuleEvaluationResult(**state["rule_eval"])
        horizon = HorizonTag(state["horizon_tag"])
        rounds = int(state.get("debate_rounds", 2))
        from app.risk_company.agents.debate import run_bull_bear_debate as default_debate_fn

        debate_kwargs: Dict[str, Any] = {
            "snapshot": snapshot,
            "briefs": briefs,
            "rules": rules,
            "horizon": horizon,
            "router": run_router,
            "rounds": rounds,
            "historical_lessons": state.get("historical_lessons") or [],
        }
        if debate_fn is default_debate_fn:
            debate_kwargs["max_playbooks"] = int(state.get("max_playbooks_per_seat", 2))
        transcript, mode = await debate_fn(**debate_kwargs)
        dur = round((time.perf_counter() - t0) * 1000, 1)
        tl = list(state.get("timeline") or [])
        tl.append(
            {
                "node": "debate_node",
                "department": "3. 多空对抗辩论部",
                "status": "DONE",
                "duration_ms": dur,
                "detail": f"完成 {len(transcript.rounds)} 轮多空交锋 ({mode})",
            }
        )
        modes = list(state.get("dept_llm_modes") or []) + [mode]
        return {
            "debate_transcript": transcript.model_dump(mode="json"),
            "dept_llm_modes": modes,
            "llm_mode": _merge_llm_modes(modes),
            "timeline": tl,
        }

    async def risk_provenance_node(state: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        bundle = await asyncio.to_thread(repo.load_bundle_for_state, state)
        snapshot = QuantSnapshot(**state["quant_snapshot"])
        briefs = [SpecialistReport(**b) for b in state["specialist_briefs"]]
        debate = DebateTranscript(**state["debate_transcript"])
        rules = RuleEvaluationResult(**state["rule_eval"])
        horizon = HorizonTag(state["horizon_tag"])

        from app.risk_company.agents.risk_compliance import run_risk_and_provenance as default_risk_fn

        risk_kwargs: Dict[str, Any] = {
            "snapshot": snapshot,
            "bundle": bundle,
            "briefs": briefs,
            "debate": debate,
            "rules": rules,
            "horizon": horizon,
            "router": run_router,
            "historical_lessons": state.get("historical_lessons") or [],
        }
        if risk_fn is default_risk_fn:
            risk_kwargs["tool_evidence"] = state.get("tool_evidence") or []
        risk_res, mode = await risk_fn(**risk_kwargs)
        dur = round((time.perf_counter() - t0) * 1000, 1)
        tl = list(state.get("timeline") or [])
        tl.append(
            {
                "node": "risk_provenance_node",
                "department": "4. 独立风控与溯源质检部",
                "status": "DONE",
                "duration_ms": dur,
                "detail": f"定级={risk_res.final_rating.value} · 溯源={'通过' if risk_res.provenance_passed else '未通过'} ({mode})",
            }
        )
        modes = list(state.get("dept_llm_modes") or []) + [mode]
        return {
            "risk_result": risk_res.model_dump(mode="json"),
            "dept_llm_modes": modes,
            "llm_mode": _merge_llm_modes(modes),
            "timeline": tl,
        }

    def _assemble_sync(state: Dict[str, Any]) -> Dict[str, Any]:
        t0 = time.perf_counter()
        snap = QuantSnapshot(**state["quant_snapshot"])
        rules = RuleEvaluationResult(**state["rule_eval"])
        is_fast_veto = state.get("risk_result") is None
        if is_fast_veto:
            risk_res = degrade_to_quant_only(snap, rules, issues=[], raw_draft=None)
            risk_res.regenerated = False
            veto_msg = rules.red_vetoes[0].message if rules.red_vetoes else "缺少有效日线行情数据"
            risk_res.executive_summary = f"[⚡ 硬红线前置拦截] {veto_msg}，已零成本熔断并跳过多智能体推演。"
            debate = DebateTranscript(
                core_divergences=["第1部门触发硬红线前置熔断，已直接生成《硬红线拦截卡》。"],
                downside_liquidity_triggers=[v.message for v in rules.red_vetoes],
            )
            briefs: list = []
            eff_llm_mode = "ZERO_LLM_VETO"
            card_mode = "FAST_VETO"
        else:
            risk_res = RiskAssessmentResult(**state["risk_result"])
            debate = DebateTranscript(**state["debate_transcript"])
            briefs = state.get("specialist_briefs") or []
            eff_llm_mode = state.get("llm_mode", "RULE_BASED_FALLBACK")
            card_mode = "FULL_PIPELINE"
        bmeta = state.get("bundle_meta") or {}

        evidence_catalog: Dict[str, Any] = {}
        for mid, m in snap.metrics.items():
            evidence_catalog[mid] = {"type": "METRIC", "label": m.label, "value": m.value, "unit": m.unit, "status": m.status.value}
        for ev in (bmeta.get("events") or []) + (bmeta.get("macro_events") or []):
            evidence_catalog[ev["doc_id"]] = {"type": "DOC", "title": ev["title"], "date": ev["date"], "source": ev.get("source", ""), "summary": ev.get("summary", "")}
        for tev in (state.get("tool_evidence") or []):
            if tev.get("doc_id"):
                evidence_catalog[tev["doc_id"]] = {
                    "type": "TOOL",
                    "title": tev.get("tool_name", "ToolEvidence"),
                    "date": "",
                    "source": tev.get("tool_name", "tool"),
                    "summary": tev.get("summary", ""),
                    "metrics": tev.get("metrics", {}),
                }

        tl = list(state.get("timeline") or [])

        def _build_payload(card_id: str) -> Dict[str, Any]:
            return {
                "card_id": card_id,
                "card_mode": card_mode,
                "bypass_hard_veto": bool(state.get("bypass_hard_veto", False)),
                "symbol": snap.symbol,
                "name": bmeta.get("name") or snap.symbol,
                "sector": bmeta.get("sector") or "",
                "asset_class": snap.asset_class.value,
                "horizon_tag": snap.horizon.value,
                "as_of_date": snap.as_of_date.isoformat(),
                "last_bar_date": snap.last_bar_date.isoformat() if snap.last_bar_date else None,
                "is_data_stale": snap.is_data_stale,
                "latest_close": snap.latest_close,
                "llm_mode": eff_llm_mode,
                "focus_note": state.get("focus_note", ""),
                "final_rating": risk_res.final_rating.value,
                "forced_high_red": risk_res.forced_high_red,
                "provenance_passed": risk_res.provenance_passed,
                "provenance_issues": [i.model_dump(mode="json") for i in risk_res.provenance_issues],
                "quarantined_raw_output": risk_res.quarantined_raw_output,
                "executive_summary": risk_res.executive_summary,
                "claims": [c.model_dump(mode="json") for c in risk_res.claims],
                "perspectives": [p.model_dump(mode="json") for p in risk_res.perspectives],
                "red_vetoes": [v.model_dump(mode="json") for v in rules.red_vetoes],
                "yellow_alerts": [a.model_dump(mode="json") for a in rules.yellow_alerts],
                "metrics": {k: m.model_dump(mode="json") for k, m in snap.metrics.items()},
                "dispatch_plan": state.get("dispatch_plan") or {},
                "specialist_briefs": briefs,
                "debate": debate.model_dump(mode="json"),
                "evidence_catalog": evidence_catalog,
            }

        card_id, payload = repo.persist_risk_card(
            run_id=state["run_id"],
            symbol=snap.symbol,
            asset_class=snap.asset_class.value,
            horizon_tag=snap.horizon.value,
            as_of_date=snap.as_of_date,
            ai_rating=risk_res.final_rating.value,
            forced_high_red=risk_res.forced_high_red,
            provenance_passed=risk_res.provenance_passed,
            llm_mode=eff_llm_mode,
            build_payload_fn=_build_payload,
        )
        dur = round((time.perf_counter() - t0) * 1000, 1)
        tl.append(
            {
                "node": "assemble_card_node",
                "department": "5. 体检卡归档与复盘部",
                "status": "DONE",
                "duration_ms": dur,
                "detail": (
                    f"生成《硬红线拦截卡》{card_id}（零 LLM 熔断）"
                    if card_mode == "FAST_VETO"
                    else f"生成待审体检卡 {card_id}，等待创始人终审"
                ),
            }
        )
        return {
            "card_id": card_id,
            "card_mode": card_mode,
            "llm_mode": eff_llm_mode,
            "card_payload": payload,
            "timeline": tl,
        }

    async def assemble_card_node(state: Dict[str, Any]) -> Dict[str, Any]:
        return await asyncio.to_thread(_assemble_sync, state)

    def human_review_node(state: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    graph = StateGraph()
    graph.add_node("quant_node", quant_node)
    graph.add_node("dispatch_node", dispatch_node)
    graph.add_node("dispatch_gate", dispatch_gate_node)
    graph.add_node("specialists_node", specialists_node)
    graph.add_node("debate_node", debate_node)
    graph.add_node("risk_provenance_node", risk_provenance_node)
    graph.add_node("assemble_card_node", assemble_card_node)
    graph.add_node("human_review", human_review_node)

    graph.set_entry_point("quant_node")
    graph.add_conditional_edges(
        "quant_node",
        route_after_quant,
        {
            "radar_done": END,
            "fast_veto": "assemble_card_node",
            "deep_continue": "dispatch_node",
        },
    )
    graph.add_conditional_edges(
        "dispatch_node",
        route_after_dispatch,
        {
            "await_dispatch": "dispatch_gate",
            "run_specialists": "specialists_node",
        },
    )
    graph.add_edge("dispatch_gate", "specialists_node")
    graph.add_edge("specialists_node", "debate_node")
    graph.add_edge("debate_node", "risk_provenance_node")
    graph.add_edge("risk_provenance_node", "assemble_card_node")
    graph.add_edge("assemble_card_node", "human_review")
    graph.add_edge("human_review", END)
    return graph.compile(interrupt_before=["dispatch_gate", "human_review"])
