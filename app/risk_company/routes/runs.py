"""Deep-dive workflow trigger and run status endpoints."""
import asyncio
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy import case
from sqlalchemy.orm import Session

from app.models.database import get_db
from app.risk_company.auth import verify_desk_session
from app.risk_company.models import RiskCard, WorkflowRun
from app.risk_company.orchestrator.repository import DuplicateRunError
from app.risk_company.routes.deps import get_runner
from app.risk_company.schemas import (
    BatchDeleteRunsRequest,
    ConfirmDispatchRequest,
    DeepDiveRunRequest,
)

router = APIRouter()


@router.post("/deep-dive/run", dependencies=[Depends(verify_desk_session)])
async def trigger_deep_dive(
    request: Request,
    payload: DeepDiveRunRequest,
    background_tasks: BackgroundTasks,
):
    runner = get_runner(request)
    try:
        run_id = await asyncio.to_thread(
            runner.create_deep_dive_run,
            symbol=payload.symbol,
            asset_class=payload.asset_class,
            horizon=payload.horizon_tag,
            focus_note=payload.focus_note,
            as_of_date=payload.as_of_date,
            bypass_hard_veto=payload.bypass_hard_veto,
            require_dispatch_confirm=payload.require_dispatch_confirm,
        )
    except DuplicateRunError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if payload.wait:
        await runner.execute_deep_dive_run(run_id)
    else:
        background_tasks.add_task(runner.execute_deep_dive_run, run_id)
    return {"run_id": run_id, "symbol": payload.symbol.upper(), "mode": "DEEP_DIVE", "status": "QUEUED"}


@router.get("/runs", dependencies=[Depends(verify_desk_session)])
def list_runs(
    limit: int = Query(25, ge=1, le=100),
    mode: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    q = db.query(WorkflowRun)
    if mode:
        q = q.filter(WorkflowRun.mode == mode.strip().upper())
    status_priority = case(
        (WorkflowRun.status == "RUNNING", 0),
        (WorkflowRun.status == "AWAITING_DISPATCH", 1),
        (WorkflowRun.status == "QUEUED", 2),
        else_=3,
    )
    rows = q.order_by(status_priority.asc(), WorkflowRun.started_at.desc()).limit(limit).all()
    run_ids = [r.run_id for r in rows]
    card_map = {}
    card_status_map = {}
    if run_ids:
        cards = db.query(RiskCard.run_id, RiskCard.card_id, RiskCard.status).filter(RiskCard.run_id.in_(run_ids)).all()
        card_map = {rid: cid for rid, cid, _ in cards}
        card_status_map = {rid: st for rid, _, st in cards}
    return {
        "runs": [
            {
                "run_id": r.run_id,
                "symbol": r.symbol,
                "asset_class": r.asset_class,
                "horizon_tag": r.horizon_tag,
                "mode": r.mode,
                "status": r.status,
                "current_node": r.current_node,
                "llm_mode": r.llm_mode,
                "error_message": r.error_message,
                "timeline": r.timeline or [],
                "dispatch_plan": (r.state_json or {}).get("dispatch_plan") or {},
                "require_dispatch_confirm": bool((r.state_json or {}).get("require_dispatch_confirm", False)),
                "card_id": card_map.get(r.run_id),
                "card_status": card_status_map.get(r.run_id),
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            }
            for r in rows
        ]
    }


@router.get("/runs/{run_id}", dependencies=[Depends(verify_desk_session)])
def get_run(run_id: str, db: Session = Depends(get_db)):
    r = db.query(WorkflowRun).filter_by(run_id=run_id).first()
    if r is None:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    card = db.query(RiskCard).filter_by(run_id=run_id).first()
    return {
        "run_id": r.run_id,
        "symbol": r.symbol,
        "asset_class": r.asset_class,
        "horizon_tag": r.horizon_tag,
        "mode": r.mode,
        "status": r.status,
        "current_node": r.current_node,
        "llm_mode": r.llm_mode,
        "error_message": r.error_message,
        "timeline": r.timeline or [],
        "dispatch_plan": (r.state_json or {}).get("dispatch_plan") or {},
        "require_dispatch_confirm": bool((r.state_json or {}).get("require_dispatch_confirm", False)),
        "card_id": card.card_id if card else None,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    }


@router.post("/runs/{run_id}/confirm-dispatch", dependencies=[Depends(verify_desk_session)])
async def confirm_dispatch_endpoint(
    request: Request,
    run_id: str,
    payload: ConfirmDispatchRequest,
    background_tasks: BackgroundTasks,
):
    runner = get_runner(request)
    ok, reason, step_seq = await asyncio.to_thread(
        runner.confirm_dispatch_plan,
        run_id,
        payload.selected_seats,
        [c.model_dump() for c in payload.custom_specialists],
        payload.rationale,
    )
    if not ok:
        status_code = 404 if reason == "运行记录不存在" else 409
        raise HTTPException(status_code=status_code, detail=reason or "编组确认失败")
    if payload.wait:
        await runner.execute_deep_dive_run(run_id, start_node="specialists_node", initial_step=step_seq)
    else:
        background_tasks.add_task(runner.execute_deep_dive_run, run_id, "specialists_node", step_seq)
    return {"run_id": run_id, "status": "QUEUED", "resumed_from": "specialists_node"}


@router.delete("/runs/{run_id}", dependencies=[Depends(verify_desk_session)])
def delete_run_endpoint(request: Request, run_id: str):
    runner = get_runner(request)
    ok, reason = runner.delete_run(run_id)
    if not ok:
        status_code = 404 if reason == "运行记录不存在" else 409
        raise HTTPException(status_code=status_code, detail=reason or "删除失败")
    return {"deleted": run_id}


@router.post("/runs/batch-delete", dependencies=[Depends(verify_desk_session)])
def batch_delete_runs(request: Request, payload: BatchDeleteRunsRequest):
    runner = get_runner(request)
    deleted = []
    skipped = []
    for rid in dict.fromkeys(payload.run_ids):
        ok, reason = runner.delete_run(rid)
        if ok:
            deleted.append(rid)
        else:
            skipped.append({"run_id": rid, "reason": reason or "删除失败"})
    return {"deleted": deleted, "skipped": skipped}
