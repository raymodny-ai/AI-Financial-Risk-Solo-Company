"""Shared FastAPI route dependencies for Solo AI Risk Desk."""
from fastapi import Request

from app.models.database import SessionLocal
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from app.core.config import settings


def get_session_factory(request: Request):
    sf = getattr(request.app.state, "risk_session_factory", None)
    return sf or SessionLocal


def get_runner(request: Request) -> RiskWorkflowRunner:
    runner = getattr(request.app.state, "risk_runner", None)
    if runner is None:
        runner = RiskWorkflowRunner(
            session_factory=get_session_factory(request),
            feeds_dir=settings.user_feeds_dir,
            router=LLMRouter(),
            max_concurrent_deep_dives=settings.max_concurrent_deep_dives,
        )
        request.app.state.risk_runner = runner
    return runner
