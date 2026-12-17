"""FastAPI router aggregator for Solo AI Risk Desk (/api/v1/risk)."""
from fastapi import APIRouter

from app.risk_company.routes.auth import router as auth_router
from app.risk_company.routes.cards_backtest import router as cards_backtest_router
from app.risk_company.routes.cockpit import router as cockpit_router
from app.risk_company.routes.extensions import router as extensions_router
from app.risk_company.routes.runs import router as runs_router
from app.risk_company.routes.secretary import router as secretary_router
from app.risk_company.routes.system import router as system_router
from app.risk_company.routes.watchlist_radar import router as watchlist_radar_router

risk_router = APIRouter()
risk_router.include_router(auth_router)
risk_router.include_router(cockpit_router)
risk_router.include_router(watchlist_radar_router)
risk_router.include_router(runs_router)
risk_router.include_router(cards_backtest_router)
risk_router.include_router(extensions_router)
risk_router.include_router(secretary_router)
risk_router.include_router(system_router)
