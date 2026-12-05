"""Tests for backend log reader/filter/download/clear service and API endpoints."""
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.log_service import clear_system_logs, read_system_logs
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from main import app as fastapi_app


SAMPLE_LOG = """2026-12-04 14:10:01,120 - app.risk_company.runner - INFO - Starting AAPL deep dive
2026-12-04 14:10:12,340 - httpx - INFO - HTTP Request: POST http://192.168.1.208:8095/v1/chat/completions "HTTP/1.1 200 OK"
2026-12-04 14:10:25,500 - app.risk_company.llm.router - WARNING - LLM call failed (attempt 1, provider=openai): ReadTimeout('')
Traceback (most recent call last):
  File "router.py", line 100, in _call_openai
    resp = await client.post(url)
httpx.ReadTimeout
2026-12-04 14:10:30,900 - app.risk_company.orchestrator - ERROR - Deep dive failed for INTC
"""


def test_read_system_logs_parses_multiline_and_filters(tmp_path):
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "risk_desk.log").write_text(SAMPLE_LOG, encoding="utf-8")

    all_res = read_system_logs(logs_dir, limit=100, level="ALL", query="")
    assert all_res["exists"] is True
    assert all_res["total_matched"] == 4
    assert all_res["level_counts"] == {"DEBUG": 0, "INFO": 2, "WARNING": 1, "ERROR": 1}

    warn_entry = all_res["entries"][2]
    assert warn_entry["level"] == "WARNING"
    assert warn_entry["logger"] == "app.risk_company.llm.router"
    assert "httpx.ReadTimeout" in warn_entry["message"]
    assert "Traceback (most recent call last):" in warn_entry["message"]

    err_only = read_system_logs(logs_dir, limit=100, level="ERROR", query="")
    assert len(err_only["entries"]) == 1
    assert "INTC" in err_only["entries"][0]["message"]

    warn_or_err = read_system_logs(logs_dir, limit=100, level="WARN_ERROR", query="ReadTimeout")
    assert len(warn_or_err["entries"]) == 1
    assert warn_or_err["entries"][0]["level"] == "WARNING"


def test_read_and_clear_missing_log_file_is_safe(tmp_path):
    logs_dir = tmp_path / "empty_logs"
    res = read_system_logs(logs_dir)
    assert res["exists"] is False
    assert res["entries"] == []
    assert res["total_matched"] == 0

    cleared = clear_system_logs(logs_dir)
    assert cleared["cleared"] is True
    assert Path(cleared["log_file"]).exists()


@pytest.fixture()
def log_api_client(tmp_path, monkeypatch):
    db_file = tmp_path / "log_api.db"
    feeds_dir = tmp_path / "feeds"
    backups_dir = tmp_path / "backups"
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "risk_desk.log").write_text(SAMPLE_LOG, encoding="utf-8")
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
    monkeypatch.setattr(settings, "logs_dir", str(logs_dir))
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(settings, "desk_password", "secret-pass")
    monkeypatch.setattr(settings, "enable_scheduler", False)

    fastapi_app.dependency_overrides[get_db] = override_get_db
    fastapi_app.state.risk_session_factory = TestingSession
    fastapi_app.state.risk_runner = RiskWorkflowRunner(
        session_factory=TestingSession,
        feeds_dir=feeds_dir,
        router=LLMRouter(provider="none"),
        max_concurrent_deep_dives=1,
    )
    with TestClient(fastapi_app) as client:
        yield client, logs_dir
    fastapi_app.dependency_overrides.clear()


def test_system_logs_endpoints_auth_filter_download_clear(log_api_client):
    client, logs_dir = log_api_client

    # Unauthenticated calls must be blocked
    assert client.get("/api/v1/risk/system/logs").status_code == 401
    assert client.get("/api/v1/risk/system/logs/download").status_code == 401
    assert client.post("/api/v1/risk/system/logs/clear").status_code == 401

    assert client.post("/api/v1/risk/auth/login", json={"password": "secret-pass"}).status_code == 200
    csrf_headers = {"X-CSRF-Token": client.cookies.get("solo_risk_csrf", "")}

    res = client.get("/api/v1/risk/system/logs?level=ALL&q=AAPL&limit=50")
    assert res.status_code == 200
    body = res.json()
    assert body["total_matched"] == 1
    assert "AAPL" in body["entries"][0]["message"]

    dl = client.get("/api/v1/risk/system/logs/download")
    assert dl.status_code == 200
    assert "attachment;" in dl.headers.get("content-disposition", "")
    assert "Starting AAPL deep dive" in dl.text

    assert client.post("/api/v1/risk/system/logs/clear").status_code == 403
    clr = client.post("/api/v1/risk/system/logs/clear", headers=csrf_headers)
    assert clr.status_code == 200
    assert clr.json()["cleared"] is True

    after = client.get("/api/v1/risk/system/logs").json()
    assert after["total_matched"] <= 2
    assert not any("Starting AAPL deep dive" in e["message"] for e in after["entries"])
