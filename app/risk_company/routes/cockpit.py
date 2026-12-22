"""Decision Cockpit overview & External Data Source Adapters management endpoints."""
import asyncio
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.database import get_db
from app.risk_company.agents.secretary import build_executive_briefing
from app.risk_company.auth import verify_desk_session, verify_ingest_token
from app.risk_company.data_providers.adapters import ADAPTER_REGISTRY
from app.risk_company.data_providers.adapters.multi_resonance import MULTI_RESONANCE_ADAPTER
from app.risk_company.data_providers.adapters.us_macro_calendar import UsMacroCalendarAdapter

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


@router.post("/calendar/ingest-te", dependencies=[Depends(verify_ingest_token)])
async def ingest_tradingeconomics_us_calendar(payload: Dict[str, Any] = Body(...)):
    """Fail-closed silent ingest for NAS Chromium TradingEconomics US macro calendar captures (08:00 & 17:05 ET)."""
    rows: List[Dict[str, Any]] = list(payload.get("rows") or [])
    slot = str(payload.get("slot") or "manual").strip()
    fetched_at_utc: Optional[str] = payload.get("fetched_at_utc")
    source_tz_offset_min = int(payload.get("source_tz_offset_min") or 0)
    status = str(payload.get("status") or "ok").strip()
    error = payload.get("error")
    source_url = str(payload.get("source_url") or "https://zh.tradingeconomics.com/calendar").strip()

    adapter = UsMacroCalendarAdapter(feeds_dir=settings.user_feeds_dir)
    return await asyncio.to_thread(
        adapter.ingest_te_rows,
        rows=rows,
        slot=slot,
        fetched_at_utc=fetched_at_utc,
        source_tz_offset_min=source_tz_offset_min,
        status=status,
        error=error,
        source_url=source_url,
    )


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
