"""Decision Cockpit overview & External Data Source Adapters management endpoints."""
import asyncio

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.models.database import get_db
from app.risk_company.agents.secretary import build_executive_briefing
from app.risk_company.auth import verify_desk_session
from app.risk_company.data_providers.adapters import ADAPTER_REGISTRY
from app.risk_company.data_providers.adapters.multi_resonance import MULTI_RESONANCE_ADAPTER

router = APIRouter()


@router.get("/adapters", dependencies=[Depends(verify_desk_session)])
def list_external_adapters():
    return {
        "adapters": [a.status_summary() for a in ADAPTER_REGISTRY.list_adapters()],
    }


@router.post("/adapters/{adapter_id}/sync", dependencies=[Depends(verify_desk_session)])
async def sync_external_adapter(adapter_id: str):
    adapter = ADAPTER_REGISTRY.get(adapter_id)
    if adapter is None:
        raise HTTPException(status_code=404, detail=f"未找到外部数据源适配器: {adapter_id}")
    res = await asyncio.to_thread(adapter.sync_now)
    return {
        "adapter_id": adapter_id,
        **res,
        "status": adapter.status_summary(),
    }


@router.get("/cockpit/overview", dependencies=[Depends(verify_desk_session)])
async def get_cockpit_overview(db: Session = Depends(get_db)):
    """Aggregated one-screen Decision Cockpit payload: 8524 macro/microstructure weather + action queue + adapters."""
    briefing = build_executive_briefing(db)
    if MULTI_RESONANCE_ADAPTER.is_enabled():
        resonance = await asyncio.to_thread(MULTI_RESONANCE_ADAPTER.fetch_scores, False)
    else:
        resonance = {
            "ok": False,
            "error": "multi_resonance_8524 未启用（请在 .env 设置 ENABLE_MULTI_RESONANCE_ADAPTER=true）",
            "source": "multi_resonance_8524",
        }
    return {
        "resonance": resonance,
        "briefing": briefing,
        "adapters": [a.status_summary() for a in ADAPTER_REGISTRY.list_adapters()],
    }
