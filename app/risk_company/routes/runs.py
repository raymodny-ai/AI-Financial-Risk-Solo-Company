"""Deep-dive workflow trigger and run status endpoints."""
import asyncio
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request
from sqlalchemy.orm import Session

from app.models.database import get_db
from app.risk_company.auth import verify_desk_session
from app.risk_company.models import RiskCard, WorkflowRun
from app.risk_company.routes.deps import get_runner
from app.risk_company.schemas import DeepDiveRunRequest

router = APIRouter()


@router.post("/deep-dive/run", dependencies=[Depends(verify_desk_session)])
async def trigger_deep_dive(
    request: Request,
    payload: DeepDiveRunRequest,
    background_tasks: BackgroundTasks,
):
    runner = get_runner(request)
    run_id = await asyncio.to_thread(
        runner.create_deep_dive_run,
        symbol=payload.symbol,
        asset_class=payload.asset_class,
        horizon=payload.horizon_tag,
        focus_note=payload.focus_note,
        as_of_date=payload.as_of_date,
        bypass_hard_veto=payload.bypass_hard_veto,
    )
    if payload.wait:
        await runner.execute_deep_dive_run(run_id)
    else:
        background_tasks.add_task(runner.execute_deep_dive_run, run_id)
    return {"run_id": run_id, "symbol": payload.symbol.upper(), "mode": "DEEP_DIVE"}


@router.get("/runs", dependencies=[Depends(verify_desk_session)])
def list_runs(
    limit: int = Query(25, ge=1, le=100),
    mode: Optional[str] = Query(None),
    db: Session = Depends(get_db),
):
    q = db.query(WorkflowRun)
    if mode:
        q = q.filter(WorkflowRun.mode == mode.strip().upper())
    rows = q.order_by(WorkflowRun.started_at.desc()).limit(limit).all()
    run_ids = [r.run_id for r in rows]
    card_map = {}
    if run_ids:
        cards = db.query(RiskCard.run_id, RiskCard.card_id).filter(RiskCard.run_id.in_(run_ids)).all()
        card_map = {rid: cid for rid, cid in cards}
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
                "card_id": card_map.get(r.run_id),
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
        "card_id": card.card_id if card else None,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
    }
