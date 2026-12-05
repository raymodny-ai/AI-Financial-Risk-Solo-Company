"""Tests verifying built Vanilla frontend is served at / on the same port as FastAPI."""
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
import app.risk_company.models  # noqa: F401
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from main import app as fastapi_app


def test_root_serves_solo_risk_desk_frontend_html(tmp_path, monkeypatch):
    db_file = tmp_path / "fe_test.db"
    feeds_dir = tmp_path / "feeds"
    backups_dir = tmp_path / "backups"
    ensure_seed_samples(feeds_dir)

    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds_dir))
    monkeypatch.setattr(settings, "backups_dir", str(backups_dir))
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(settings, "enable_scheduler", False)
    monkeypatch.setattr(settings, "desk_password", "")
    monkeypatch.setattr(settings, "dev_allow_no_auth", True)

    fastapi_app.dependency_overrides[get_db] = override_get_db
    fastapi_app.state.risk_session_factory = TestingSession
    fastapi_app.state.risk_runner = RiskWorkflowRunner(
        session_factory=TestingSession,
        feeds_dir=feeds_dir,
        router=LLMRouter(provider="none"),
        max_concurrent_deep_dives=2,
    )

    with TestClient(fastapi_app) as client:
        r_root = client.get("/")
        assert r_root.status_code == 200
        assert "text/html" in r_root.headers.get("content-type", "")
        assert "1人AI风控工作台" in r_root.text
        assert "GoldDash" not in r_root.text

        r_status = client.get("/api/v1/risk/system/status")
        assert r_status.status_code == 200
        assert "available_feed_symbols" in r_status.json()

    fastapi_app.dependency_overrides.clear()
