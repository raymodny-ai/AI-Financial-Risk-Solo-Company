"""Watchlist management and Department 1 lightweight radar endpoints."""
from typing import List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.models.database import get_db
from app.risk_company.auth import verify_desk_session
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.models import WatchlistItem
from app.risk_company.routes.deps import get_runner
from app.risk_company.schemas import RadarRunRequest, WatchlistCreateRequest, WatchlistUpdateRequest

router = APIRouter()


@router.get("/watchlist", dependencies=[Depends(verify_desk_session)])
def list_watchlist(db: Session = Depends(get_db)):
    items = db.query(WatchlistItem).order_by(WatchlistItem.symbol.asc()).all()
    return {
        "items": [
            {
                "id": i.id,
                "symbol": i.symbol,
                "asset_class": i.asset_class,
                "horizon_tag": i.horizon_tag,
                "display_name": i.display_name,
                "enabled": i.enabled,
                "is_holding": bool(getattr(i, "is_holding", False)),
                "target_weight": getattr(i, "target_weight", None),
                "last_radar_status": i.last_radar_status,
                "last_radar_at": i.last_radar_at.isoformat() if i.last_radar_at else None,
                "last_data_date": i.last_data_date.isoformat() if i.last_data_date else None,
                "is_data_stale": i.is_data_stale,
                "last_radar_summary": i.last_radar_summary or {},
            }
            for i in items
        ]
    }


@router.post("/watchlist", dependencies=[Depends(verify_desk_session)])
def upsert_watchlist_item(payload: WatchlistCreateRequest, db: Session = Depends(get_db)):
    sym = payload.symbol.upper().strip()
    existing = db.query(WatchlistItem).filter_by(symbol=sym).first()
    if existing:
        existing.asset_class = payload.asset_class.value
        existing.horizon_tag = payload.horizon_tag.value
        existing.display_name = payload.display_name or existing.display_name
        existing.enabled = payload.enabled
        existing.is_holding = payload.is_holding
        existing.target_weight = payload.target_weight
        db.commit()
        db.refresh(existing)
        item = existing
    else:
        item = WatchlistItem(
            symbol=sym,
            asset_class=payload.asset_class.value,
            horizon_tag=payload.horizon_tag.value,
            display_name=payload.display_name or sym,
            enabled=payload.enabled,
            is_holding=payload.is_holding,
            target_weight=payload.target_weight,
        )
        db.add(item)
        db.commit()
        db.refresh(item)
    return {
        "symbol": item.symbol,
        "asset_class": item.asset_class,
        "horizon_tag": item.horizon_tag,
        "display_name": item.display_name,
        "enabled": item.enabled,
        "is_holding": bool(item.is_holding),
        "target_weight": item.target_weight,
    }


@router.patch("/watchlist/{symbol}", dependencies=[Depends(verify_desk_session)])
def update_watchlist_item(symbol: str, payload: WatchlistUpdateRequest, db: Session = Depends(get_db)):
    item = db.query(WatchlistItem).filter_by(symbol=symbol.upper()).first()
    if item is None:
        raise HTTPException(status_code=404, detail=f"观察池未找到 {symbol}")
    if payload.horizon_tag is not None:
        item.horizon_tag = payload.horizon_tag.value
    if payload.display_name is not None:
        item.display_name = payload.display_name
    if payload.enabled is not None:
        item.enabled = payload.enabled
    if payload.is_holding is not None:
        item.is_holding = payload.is_holding
    if payload.target_weight is not None:
        item.target_weight = payload.target_weight
    db.commit()
    db.refresh(item)
    return {
        "symbol": item.symbol,
        "asset_class": item.asset_class,
        "horizon_tag": item.horizon_tag,
        "display_name": item.display_name,
        "enabled": item.enabled,
        "is_holding": bool(item.is_holding),
        "target_weight": item.target_weight,
    }


@router.delete("/watchlist/{symbol}", dependencies=[Depends(verify_desk_session)])
def delete_watchlist_item(symbol: str, db: Session = Depends(get_db)):
    item = db.query(WatchlistItem).filter_by(symbol=symbol.upper()).first()
    if item is None:
        raise HTTPException(status_code=404, detail=f"观察池未找到 {symbol}")
    db.delete(item)
    db.commit()
    return {"deleted": symbol.upper()}


@router.post("/radar/run", dependencies=[Depends(verify_desk_session)])
async def trigger_radar(request: Request, payload: Optional[RadarRunRequest] = None):
    runner = get_runner(request)
    syms = payload.symbols if payload else None
    as_of = payload.as_of_date if payload else None
    results = await runner.run_radar(symbols=syms, as_of_date=as_of)
    return {"count": len(results), "results": results}


@router.post("/watchlist/deep-dive-all", dependencies=[Depends(verify_desk_session)])
def trigger_watchlist_deep_dive_all(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    from app.risk_company.orchestrator.repository import DuplicateRunError

    runner = get_runner(request)
    items = db.query(WatchlistItem).filter_by(enabled=True).order_by(WatchlistItem.symbol.asc()).all()
    run_ids: List[str] = []
    skipped_symbols: List[str] = []
    for item in items:
        try:
            rid = runner.create_deep_dive_run(
                symbol=item.symbol,
                asset_class=AssetClass(item.asset_class),
                horizon=HorizonTag(item.horizon_tag),
                focus_note="观察池全盘深度体检",
            )
            run_ids.append(rid)
        except DuplicateRunError:
            skipped_symbols.append(item.symbol)
    if run_ids:
        background_tasks.add_task(runner.execute_deep_dive_batch, run_ids)
    return {
        "queued": len(run_ids),
        "run_ids": run_ids,
        "skipped": len(skipped_symbols),
        "skipped_symbols": skipped_symbols,
    }
