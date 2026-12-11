"""Workflow runner coordinating radar, deep-dive 5-department pipeline, async DB offloading, and recovery."""
import asyncio
from datetime import date
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional
import uuid

from sqlalchemy.orm import sessionmaker

from app.risk_company.agents.debate import run_bull_bear_debate
from app.risk_company.agents.risk_compliance import run_risk_and_provenance
from app.risk_company.agents.specialists import run_specialist_briefs
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.graph import CompiledGraph
from app.risk_company.orchestrator.repository import (
    DuplicateRunError,
    WorkflowRepository,
    _merge_llm_modes,
    load_active_rule_config,
    submit_human_decision,
)
from app.risk_company.orchestrator.workflow import build_risk_graph
from app.risk_company.quant.calculator import compute_quant_snapshot

logger = logging.getLogger(__name__)

__all__ = [
    "DuplicateRunError",
    "RiskWorkflowRunner",
    "load_active_rule_config",
    "submit_human_decision",
    "_merge_llm_modes",
]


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
        self.repo = WorkflowRepository(session_factory=session_factory, feeds_dir=self.feeds_dir)
        self._semaphore = asyncio.Semaphore(max(1, max_concurrent_deep_dives))
        self._active_tasks: Dict[str, asyncio.Task] = {}
        self._cancelled_ids: set[str] = set()

    def _build_graph(self, run_router: LLMRouter) -> CompiledGraph:
        return build_risk_graph(
            self.repo,
            run_router,
            quant_fn=compute_quant_snapshot,
            specialist_fn=run_specialist_briefs,
            debate_fn=run_bull_bear_debate,
            risk_fn=run_risk_and_provenance,
        )

    async def _save_checkpoint(self, run_id: str, step: int, node_name: str, state: Dict[str, Any]) -> None:
        await asyncio.to_thread(self.repo.save_checkpoint, run_id, step, node_name, state)

    async def run_radar(
        self,
        symbols: Optional[List[str]] = None,
        as_of_date: Optional[date] = None,
    ) -> List[Dict[str, Any]]:
        """Run Department 1 lightweight radar across watchlist targets (zero LLM calls, fault-tolerant per symbol)."""
        targets = await asyncio.to_thread(self.repo.load_enabled_targets, symbols)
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
            await asyncio.to_thread(self.repo.create_radar_run, run_id, sym, asset_cls, horizon_tag, init_state)

            try:
                final_state = await compiled.run(
                    init_state,
                    checkpointer=lambda step, node, st, rid=run_id: self._save_checkpoint(rid, step, node, st),
                )
                snap = final_state["quant_snapshot"]
                rule_eval = final_state["rule_eval"]
                await asyncio.to_thread(self.repo.complete_radar_run, run_id, sym, snap, rule_eval)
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
                await asyncio.to_thread(self.repo.fail_run, run_id, str(exc), True)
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

    def cancel_run(self, run_id: str) -> None:
        """Mark run_id as cancelled and cancel any active asyncio Task executing it."""
        self._cancelled_ids.add(run_id)
        task = self._active_tasks.get(run_id)
        if task is not None and not task.done():
            task.cancel()

    def find_active_deep_dive(self, symbol: str) -> Optional[str]:
        return self.repo.find_active_deep_dive(symbol)

    def delete_run(self, run_id: str) -> tuple[bool, Optional[str]]:
        self.cancel_run(run_id)
        return self.repo.delete_run(run_id)

    async def execute_deep_dive_run(self, run_id: str, start_node: Optional[str] = None, initial_step: int = 0) -> str:
        """Execute (or resume) a deep-dive run under the concurrency semaphore."""
        if run_id in self._cancelled_ids:
            return run_id
        async with self._semaphore:
            if run_id in self._cancelled_ids:
                return run_id
            can_start = await asyncio.to_thread(self.repo.mark_run_running, run_id, start_node)
            if not can_start:
                return run_id
            state = await asyncio.to_thread(self.repo.load_run_state, run_id)
            compiled = self._build_graph(self.router.for_run())
            cur_task = asyncio.current_task()
            if cur_task is not None:
                self._active_tasks[run_id] = cur_task
            try:
                final_state = await compiled.run(
                    state,
                    checkpointer=lambda step, node, st: self._save_checkpoint(run_id, step, node, st),
                    start_node=start_node,
                    initial_step=initial_step,
                )
                if run_id not in self._cancelled_ids:
                    await asyncio.to_thread(self.repo.finish_deep_dive_run, run_id, final_state)
                return run_id
            except asyncio.CancelledError:
                logger.info("Deep-dive run %s cancelled by user.", run_id)
                return run_id
            except Exception as exc:
                if run_id not in self._cancelled_ids:
                    await asyncio.to_thread(self.repo.fail_run, run_id, str(exc), False)
                raise
            finally:
                self._active_tasks.pop(run_id, None)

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
        bypass_hard_veto: bool = False,
        allow_duplicate: bool = False,
        require_dispatch_confirm: bool = False,
    ) -> str:
        """Create and persist a new DEEP_DIVE WorkflowRun record."""
        return self.repo.create_deep_dive_run(
            symbol=symbol,
            asset_class=asset_class,
            horizon=horizon,
            focus_note=focus_note,
            as_of_date=as_of_date,
            bypass_hard_veto=bypass_hard_veto,
            allow_duplicate=allow_duplicate,
            require_dispatch_confirm=require_dispatch_confirm,
        )

    def confirm_dispatch_plan(
        self,
        run_id: str,
        selected_seats: List[str],
        custom_specialists: List[Dict[str, Any]],
        rationale: str = "",
    ) -> tuple[bool, Optional[str], int]:
        """Confirm/edit dispatch plan for an AWAITING_DISPATCH run so it can resume."""
        return self.repo.confirm_dispatch_plan(
            run_id=run_id,
            selected_seats=selected_seats,
            custom_specialists=custom_specialists,
            rationale=rationale,
        )

    async def run_deep_dive(
        self,
        symbol: str,
        asset_class: AssetClass,
        horizon: HorizonTag,
        focus_note: str = "",
        as_of_date: Optional[date] = None,
        bypass_hard_veto: bool = False,
    ) -> str:
        """Create and immediately run a 5-department deep dive up to HITL interrupt."""
        run_id = await asyncio.to_thread(
            self.create_deep_dive_run,
            symbol,
            asset_class,
            horizon,
            focus_note=focus_note,
            as_of_date=as_of_date,
            bypass_hard_veto=bypass_hard_veto,
        )
        return await self.execute_deep_dive_run(run_id)

    async def resume_interrupted_runs(self) -> List[str]:
        """Mark stale RUNNING radar jobs FAILED and resume interrupted DEEP_DIVE runs via checkpoints."""
        dummy_compiled = self._build_graph(self.router.for_run())
        actions = await asyncio.to_thread(self.repo.prepare_recovery_candidates, dummy_compiled.next_node, "__end__")

        resumed: List[str] = []
        tasks = []
        for run_id, next_node, step_seq in actions:
            resumed.append(run_id)
            if next_node != "human_review":
                tasks.append(self.execute_deep_dive_run(run_id, start_node=next_node, initial_step=step_seq))

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        return resumed
