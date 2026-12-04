"""Workflow runner orchestrating radar, deep-dive 5-department pipeline, recovery, and HITL."""
import asyncio
import hashlib
import json
import logging
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session, sessionmaker

from app.risk_company.agents.debate import run_bull_bear_debate
from app.risk_company.agents.risk_compliance import run_risk_and_provenance
from app.risk_company.agents.schemas import (
    DebateTranscript,
    RiskAssessmentResult,
    SpecialistReport,
)
from app.risk_company.agents.specialists import run_specialist_briefs
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import (
    AssetClass,
    HorizonTag,
    MarketDataBundle,
    validate_safe_symbol,
)
from app.risk_company.llm.router import LLMRouter
from app.risk_company.models import (
    ReviewAudit,
    RiskCard,
    RuleConfig,
    WatchlistItem,
    WorkflowCheckpoint,
    WorkflowRun,
)
from app.risk_company.orchestrator.graph import END, CompiledGraph, StateGraph
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules
from app.risk_company.quant.schemas import (
    QuantSnapshot,
    RuleEvaluationResult,
    RuleThresholdsConfig,
)

logger = logging.getLogger(__name__)


def _utc_now_naive() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _merge_llm_modes(modes: List[str]) -> str:
    valid = [m for m in modes if m and m != "ZERO_LLM_RADAR"]
    if not valid:
        return "RULE_BASED_FALLBACK"
    uniq = set(valid)
    if uniq == {"LIVE"}:
        return "LIVE"
    if "LIVE" in uniq or "PARTIAL_FALLBACK" in uniq:
        return "PARTIAL_FALLBACK"
    return "RULE_BASED_FALLBACK"


def load_active_rule_config(db: Session) -> tuple[RuleThresholdsConfig, int]:
    """Load persisted thresholds and debate_rounds from rule_configs table."""
    cfg_row = db.query(RuleConfig).filter_by(config_key="thresholds").first()
    debate_row = db.query(RuleConfig).filter_by(config_key="debate_rounds").first()
    thresholds = RuleThresholdsConfig(**cfg_row.config_value) if cfg_row and cfg_row.config_value else RuleThresholdsConfig()
    rounds = int(debate_row.config_value.get("rounds", 2)) if debate_row and isinstance(debate_row.config_value, dict) else 2
    return thresholds, rounds


def _reconstruct_bundle(provider: UserFeedDataProvider, state: Dict[str, Any]) -> MarketDataBundle:
    as_of = date.fromisoformat(state["as_of_date"]) if state.get("as_of_date") else None
    return provider.load_bundle(
        symbol=state["symbol"],
        asset_class=AssetClass(state["asset_class"]),
        as_of_date=as_of,
    )


def submit_human_decision(
    db: Session,
    card_id: str,
    decision: str,
    notes: str = "",
) -> RiskCard:
    """Record founder HITL decision and seal an immutable SHA-256 ReviewAudit record."""
    norm_dec = decision.upper().strip()
    if norm_dec not in {"APPROVE", "WATCH", "REJECT"}:
        raise ValueError(f"不支持的裁决类型: {decision}")

    card = db.query(RiskCard).filter_by(card_id=card_id).first()
    if card is None:
        raise LookupError(f"找不到体检卡: {card_id}")
    if card.status != "PENDING_REVIEW":
        raise ValueError(f"体检卡 {card_id} 状态为 {card.status}，不可重复签发")

    now = _utc_now_naive()
    card.status = "ARCHIVED"
    card.human_decision = norm_dec
    card.human_notes = notes
    card.reviewed_at = now

    run_row = db.query(WorkflowRun).filter_by(run_id=card.run_id).first()
    if run_row is not None:
        run_row.status = "COMPLETED"
        run_row.current_node = "archive_audit_node"
        run_row.finished_at = now
        tl = list(run_row.timeline or [])
        tl.append({"node": "human_review", "status": "DONE", "detail": f"创始人签发: {norm_dec}", "ts": now.isoformat()})
        run_row.timeline = tl

    sealed_payload = {
        "card_id": card.card_id,
        "run_id": card.run_id,
        "symbol": card.symbol,
        "asset_class": card.asset_class,
        "horizon_tag": card.horizon_tag,
        "as_of_date": card.as_of_date.isoformat(),
        "ai_rating": card.ai_rating,
        "forced_high_red": card.forced_high_red,
        "provenance_passed": card.provenance_passed,
        "human_decision": norm_dec,
        "human_notes": notes,
        "reviewed_at": now.isoformat(),
        "card_payload": card.card_payload,
    }
    canonical = json.dumps(sealed_payload, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    audit = ReviewAudit(
        card_id=card.card_id,
        run_id=card.run_id,
        symbol=card.symbol,
        ai_rating=card.ai_rating,
        human_decision=norm_dec,
        human_notes=notes,
        sha256_hash=digest,
        sealed_payload=sealed_payload,
    )
    db.add(audit)
    db.commit()
    db.refresh(card)
    return card


class RiskWorkflowRunner:
    """Coordinates radar scans, deep-dive 5-department workflows, and crash recovery."""

    def __init__(
        self,
        session_factory: sessionmaker,
        feeds_dir: str | Path,
        router: LLMRouter,
        max_concurrent_deep_dives: int = 2,
    ):
        self.session_factory = session_factory
        self.feeds_dir = Path(feeds_dir)
        self.router = router
        self._semaphore = asyncio.Semaphore(max(1, max_concurrent_deep_dives))

    def _build_graph(self, run_router: LLMRouter) -> CompiledGraph:
        def _quant_sync(state: Dict[str, Any]) -> Dict[str, Any]:
            t0 = time.perf_counter()
            as_of = date.fromisoformat(state["as_of_date"]) if state.get("as_of_date") else None
            horizon = HorizonTag(state["horizon_tag"])
            with self.session_factory() as db:
                provider = UserFeedDataProvider(self.feeds_dir, db_session=db)
                thresholds, _ = load_active_rule_config(db)
                watchlist_syms = [w.symbol for w in db.query(WatchlistItem).filter_by(enabled=True).all()]
                holdings_map = provider.load_watchlist_holdings_map(watchlist_syms)
                bundle = provider.load_bundle(state["symbol"], AssetClass(state["asset_class"]), as_of_date=as_of)

            snapshot = compute_quant_snapshot(
                bundle=bundle,
                provider=provider,
                horizon=horizon,
                watchlist_holdings=holdings_map,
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
            return "radar_done" if state.get("mode") == "RADAR" else "deep_continue"

        async def specialists_node(state: Dict[str, Any]) -> Dict[str, Any]:
            t0 = time.perf_counter()

            def _load() -> MarketDataBundle:
                with self.session_factory() as db:
                    provider = UserFeedDataProvider(self.feeds_dir, db_session=db)
                    return _reconstruct_bundle(provider, state)

            bundle = await asyncio.to_thread(_load)
            snapshot = QuantSnapshot(**state["quant_snapshot"])
            horizon = HorizonTag(state["horizon_tag"])
            briefs, mode = await run_specialist_briefs(
                snapshot=snapshot,
                bundle=bundle,
                horizon=horizon,
                router=run_router,
                focus_note=state.get("focus_note", ""),
            )
            dur = round((time.perf_counter() - t0) * 1000, 1)
            tl = list(state.get("timeline") or [])
            tl.append(
                {
                    "node": "specialists_node",
                    "department": "2. 专项情报分析部",
                    "status": "DONE",
                    "duration_ms": dur,
                    "detail": f"4 路并行简报完成 ({mode})",
                }
            )
            modes = list(state.get("dept_llm_modes") or []) + [mode]
            return {
                "specialist_briefs": [b.model_dump(mode="json") for b in briefs],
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
            transcript, mode = await run_bull_bear_debate(
                snapshot=snapshot,
                briefs=briefs,
                rules=rules,
                horizon=horizon,
                router=run_router,
                rounds=rounds,
            )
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

            def _load() -> MarketDataBundle:
                with self.session_factory() as db:
                    provider = UserFeedDataProvider(self.feeds_dir, db_session=db)
                    return _reconstruct_bundle(provider, state)

            bundle = await asyncio.to_thread(_load)
            snapshot = QuantSnapshot(**state["quant_snapshot"])
            briefs = [SpecialistReport(**b) for b in state["specialist_briefs"]]
            debate = DebateTranscript(**state["debate_transcript"])
            rules = RuleEvaluationResult(**state["rule_eval"])
            horizon = HorizonTag(state["horizon_tag"])

            risk_res, mode = await run_risk_and_provenance(
                snapshot=snapshot,
                bundle=bundle,
                briefs=briefs,
                debate=debate,
                rules=rules,
                horizon=horizon,
                router=run_router,
            )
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
            risk_res = RiskAssessmentResult(**state["risk_result"])
            debate = DebateTranscript(**state["debate_transcript"])
            briefs = state["specialist_briefs"]
            bmeta = state.get("bundle_meta") or {}

            evidence_catalog: Dict[str, Any] = {}
            for mid, m in snap.metrics.items():
                evidence_catalog[mid] = {"type": "METRIC", "label": m.label, "value": m.value, "unit": m.unit, "status": m.status.value}
            for ev in (bmeta.get("events") or []) + (bmeta.get("macro_events") or []):
                evidence_catalog[ev["doc_id"]] = {"type": "DOC", "title": ev["title"], "date": ev["date"], "source": ev.get("source", ""), "summary": ev.get("summary", "")}

            with self.session_factory() as db:
                existing_card = db.query(RiskCard).filter_by(run_id=state["run_id"]).first()
                card_id = existing_card.card_id if existing_card is not None else f"CARD-{snap.symbol}-{uuid.uuid4().hex[:8].upper()}"

                eff_llm_mode = state.get("llm_mode", "RULE_BASED_FALLBACK")
                payload = {
                    "card_id": card_id,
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
                    "executive_summary": risk_res.executive_summary,
                    "claims": [c.model_dump(mode="json") for c in risk_res.claims],
                    "perspectives": [p.model_dump(mode="json") for p in risk_res.perspectives],
                    "red_vetoes": [v.model_dump(mode="json") for v in rules.red_vetoes],
                    "yellow_alerts": [a.model_dump(mode="json") for a in rules.yellow_alerts],
                    "metrics": {k: m.model_dump(mode="json") for k, m in snap.metrics.items()},
                    "specialist_briefs": briefs,
                    "debate": debate.model_dump(mode="json"),
                    "evidence_catalog": evidence_catalog,
                }
                dur = round((time.perf_counter() - t0) * 1000, 1)
                tl = list(state.get("timeline") or [])
                tl.append(
                    {
                        "node": "assemble_card_node",
                        "department": "5. 体检卡归档与复盘部",
                        "status": "DONE",
                        "duration_ms": dur,
                        "detail": f"生成待审体检卡 {card_id}，等待创始人终审",
                    }
                )
                if existing_card is None:
                    db.add(
                        RiskCard(
                            card_id=card_id,
                            run_id=state["run_id"],
                            symbol=snap.symbol,
                            asset_class=snap.asset_class.value,
                            horizon_tag=snap.horizon.value,
                            as_of_date=snap.as_of_date,
                            ai_rating=risk_res.final_rating.value,
                            forced_high_red=risk_res.forced_high_red,
                            provenance_passed=risk_res.provenance_passed,
                            llm_mode=eff_llm_mode,
                            status="PENDING_REVIEW",
                            card_payload=payload,
                        )
                    )
                    db.commit()

            return {"card_id": card_id, "card_payload": payload, "timeline": tl}

        async def assemble_card_node(state: Dict[str, Any]) -> Dict[str, Any]:
            return await asyncio.to_thread(_assemble_sync, state)

        def human_review_node(state: Dict[str, Any]) -> Dict[str, Any]:
            return {}

        graph = StateGraph()
        graph.add_node("quant_node", quant_node)
        graph.add_node("specialists_node", specialists_node)
        graph.add_node("debate_node", debate_node)
        graph.add_node("risk_provenance_node", risk_provenance_node)
        graph.add_node("assemble_card_node", assemble_card_node)
        graph.add_node("human_review", human_review_node)

        graph.set_entry_point("quant_node")
        graph.add_conditional_edges(
            "quant_node",
            route_after_quant,
            {"radar_done": END, "deep_continue": "specialists_node"},
        )
        graph.add_edge("specialists_node", "debate_node")
        graph.add_edge("debate_node", "risk_provenance_node")
        graph.add_edge("risk_provenance_node", "assemble_card_node")
        graph.add_edge("assemble_card_node", "human_review")
        graph.add_edge("human_review", END)
        return graph.compile(interrupt_before=["human_review"])

    def _save_checkpoint(self, run_id: str, step: int, node_name: str, state: Dict[str, Any]) -> None:
        with self.session_factory() as db:
            db.add(
                WorkflowCheckpoint(
                    run_id=run_id,
                    step_seq=step,
                    node_name=node_name,
                    state_snapshot=state,
                )
            )
            run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
            if run_row is not None:
                run_row.current_node = node_name
                run_row.llm_mode = state.get("llm_mode", run_row.llm_mode)
                run_row.timeline = state.get("timeline", [])
                run_row.state_json = state
            db.commit()

    async def run_radar(
        self,
        symbols: Optional[List[str]] = None,
        as_of_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """Run Department 1 lightweight radar across watchlist targets (zero LLM calls, fault-tolerant per symbol)."""
        with self.session_factory() as db:
            q = db.query(WatchlistItem).filter_by(enabled=True)
            if symbols:
                upper_syms = [validate_safe_symbol(s) for s in symbols]
                q = q.filter(WatchlistItem.symbol.in_(upper_syms))
            items = q.order_by(WatchlistItem.symbol.asc()).all()
            targets = [(i.symbol, i.asset_class, i.horizon_tag) for i in items]

        results: List[Dict[str, Any]] = []
        compiled = self._build_graph(self.router.for_run())

        for sym, asset_cls, horizon_tag in targets:
            run_id = f"RADAR-{sym}-{uuid.uuid4().hex[:8].upper()}"
            init_state = {
                "run_id": run_id,
                "symbol": sym,
                "asset_class": asset_cls,
                "horizon_tag": horizon_tag,
                "mode": "RADAR",
                "as_of_date": as_of_date.isoformat() if as_of_date else None,
                "llm_mode": "ZERO_LLM_RADAR",
                "timeline": [],
            }
            with self.session_factory() as db:
                db.add(
                    WorkflowRun(
                        run_id=run_id,
                        symbol=sym,
                        asset_class=asset_cls,
                        horizon_tag=horizon_tag,
                        mode="RADAR",
                        status="RUNNING",
                        llm_mode="ZERO_LLM_RADAR",
                        state_json=init_state,
                    )
                )
                db.commit()

            try:
                final_state = await compiled.run(
                    init_state,
                    checkpointer=lambda step, node, st, rid=run_id: self._save_checkpoint(rid, step, node, st),
                )
                snap = final_state["quant_snapshot"]
                rule_eval = final_state["rule_eval"]
                now = _utc_now_naive()
                last_bar = date.fromisoformat(snap["last_bar_date"]) if snap.get("last_bar_date") else None
                with self.session_factory() as db:
                    run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                    if run_row:
                        run_row.status = "RADAR_DONE"
                        run_row.finished_at = now
                    item = db.query(WatchlistItem).filter_by(symbol=sym).first()
                    if item:
                        item.last_radar_status = rule_eval["radar_status"]
                        item.last_radar_at = now
                        item.last_data_date = last_bar
                        item.is_data_stale = bool(snap.get("is_data_stale", False))
                        item.last_radar_summary = {
                            "vol20": (snap["metrics"].get("Q-GEN-VOL20") or {}).get("value"),
                            "mdd": (snap["metrics"].get("Q-GEN-MDD") or {}).get("value"),
                            "var95": (snap["metrics"].get("Q-GEN-VAR95") or {}).get("value"),
                            "prem": (snap["metrics"].get("Q-ETF-PREM") or snap["metrics"].get("Q-PM-PREM") or {}).get("value"),
                            "red_count": len(rule_eval["red_vetoes"]),
                            "yellow_count": len(rule_eval["yellow_alerts"]),
                            "red_vetoes": rule_eval["red_vetoes"],
                            "yellow_alerts": rule_eval["yellow_alerts"],
                        }
                    db.commit()

                results.append(
                    {
                        "symbol": sym,
                        "run_id": run_id,
                        "radar_status": rule_eval["radar_status"],
                        "is_data_stale": snap.get("is_data_stale", False),
                        "last_bar_date": snap.get("last_bar_date"),
                    }
                )
            except Exception as exc:
                logger.exception("Radar failed for %s: %s", sym, exc)
                with self.session_factory() as db:
                    run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                    if run_row:
                        run_row.status = "FAILED"
                        run_row.error_message = str(exc)
                        run_row.finished_at = _utc_now_naive()
                    db.commit()
                results.append(
                    {
                        "symbol": sym,
                        "run_id": run_id,
                        "radar_status": "HIGH_RED",
                        "is_data_stale": True,
                        "error": str(exc),
                    }
                )

        return results

    async def execute_deep_dive_run(self, run_id: str, start_node: Optional[str] = None, initial_step: int = 0) -> str:
        """Execute (or resume) a deep-dive run under the concurrency semaphore."""
        async with self._semaphore:
            with self.session_factory() as db:
                run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                if run_row is None:
                    raise LookupError(f"WorkflowRun not found: {run_id}")
                state = dict(run_row.state_json or {})

            compiled = self._build_graph(self.router.for_run())
            try:
                final_state = await compiled.run(
                    state,
                    checkpointer=lambda step, node, st: self._save_checkpoint(run_id, step, node, st),
                    start_node=start_node,
                    initial_step=initial_step,
                )
                with self.session_factory() as db:
                    run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                    if run_row:
                        run_row.status = "PENDING_REVIEW" if final_state.get("_interrupted_before") == "human_review" else "COMPLETED"
                        run_row.state_json = final_state
                        run_row.timeline = final_state.get("timeline", [])
                        run_row.llm_mode = final_state.get("llm_mode", run_row.llm_mode)
                        db.commit()
                return run_id
            except Exception as exc:
                with self.session_factory() as db:
                    run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                    if run_row:
                        run_row.status = "FAILED"
                        run_row.error_message = str(exc)
                        db.commit()
                raise

    async def execute_deep_dive_batch(self, run_ids: List[str]) -> None:
        """Execute multiple deep dives concurrently (bounded by self._semaphore)."""
        await asyncio.gather(
            *[self.execute_deep_dive_run(rid) for rid in run_ids],
            return_exceptions=True,
        )

    def create_deep_dive_run(
        self,
        symbol: str,
        asset_class: AssetClass,
        horizon: HorizonTag,
        focus_note: str = "",
        as_of_date: Optional[date] = None,
    ) -> str:
        """Create and persist a new DEEP_DIVE WorkflowRun record."""
        sym = validate_safe_symbol(symbol)
        run_id = f"DEEP-{sym}-{uuid.uuid4().hex[:8].upper()}"
        with self.session_factory() as db:
            _, debate_rounds = load_active_rule_config(db)
            init_state = {
                "run_id": run_id,
                "symbol": sym,
                "asset_class": asset_class.value,
                "horizon_tag": horizon.value,
                "mode": "DEEP_DIVE",
                "focus_note": focus_note,
                "as_of_date": as_of_date.isoformat() if as_of_date else None,
                "debate_rounds": debate_rounds,
                "dept_llm_modes": [],
                "llm_mode": "RULE_BASED_FALLBACK",
                "timeline": [],
            }
            db.add(
                WorkflowRun(
                    run_id=run_id,
                    symbol=sym,
                    asset_class=asset_class.value,
                    horizon_tag=horizon.value,
                    mode="DEEP_DIVE",
                    status="RUNNING",
                    focus_note=focus_note,
                    state_json=init_state,
                )
            )
            db.commit()
        return run_id

    async def run_deep_dive(
        self,
        symbol: str,
        asset_class: AssetClass,
        horizon: HorizonTag,
        focus_note: str = "",
        as_of_date: Optional[date] = None,
    ) -> str:
        """Create and immediately run a 5-department deep dive up to HITL interrupt."""
        run_id = self.create_deep_dive_run(symbol, asset_class, horizon, focus_note=focus_note, as_of_date=as_of_date)
        return await self.execute_deep_dive_run(run_id)

    async def resume_interrupted_runs(self) -> List[str]:
        """Mark stale RUNNING radar jobs FAILED and resume interrupted DEEP_DIVE runs via checkpoints."""
        resumed: List[str] = []
        with self.session_factory() as db:
            stale_radars = db.query(WorkflowRun).filter_by(status="RUNNING", mode="RADAR").all()
            for sr in stale_radars:
                sr.status = "FAILED"
                sr.error_message = "进程重启中断"
                sr.finished_at = _utc_now_naive()
            running = db.query(WorkflowRun).filter_by(status="RUNNING", mode="DEEP_DIVE").all()
            candidates = [(r.run_id,) for r in running]
            db.commit()

        dummy_compiled = self._build_graph(self.router.for_run())
        tasks = []
        for (run_id,) in candidates:
            with self.session_factory() as db:
                last_cp = (
                    db.query(WorkflowCheckpoint)
                    .filter_by(run_id=run_id)
                    .order_by(WorkflowCheckpoint.step_seq.desc())
                    .first()
                )
                run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                if last_cp is not None and run_row is not None:
                    run_row.state_json = last_cp.state_snapshot
                    db.commit()
                    next_node = dummy_compiled.next_node(last_cp.node_name, last_cp.state_snapshot)
                    step_seq = last_cp.step_seq
                else:
                    next_node = None
                    step_seq = 0

            if next_node == "human_review":
                with self.session_factory() as db:
                    run_row = db.query(WorkflowRun).filter_by(run_id=run_id).first()
                    if run_row:
                        run_row.status = "PENDING_REVIEW"
                        db.commit()
                resumed.append(run_id)
                continue

            if next_node == END:
                continue

            tasks.append(self.execute_deep_dive_run(run_id, start_node=next_node, initial_step=step_seq))
            resumed.append(run_id)

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        return resumed
