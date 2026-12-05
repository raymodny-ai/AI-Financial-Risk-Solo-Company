"""End-to-end FastAPI TestClient tests for Solo AI Risk Desk endpoints."""
from datetime import date
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.data_providers.schemas import AssetClass
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.models import WatchlistItem
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
import app.risk_company.models  # noqa: F401
from main import app as fastapi_app


@pytest.fixture()
def isolated_client(tmp_path, monkeypatch):
    db_file = tmp_path / "api_test.db"
    feeds_dir = tmp_path / "feeds"
    backups_dir = tmp_path / "backups"
    ensure_seed_samples(feeds_dir)

    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    with TestingSession() as db:
        db.add(WatchlistItem(symbol="GLD", asset_class="PM_ETF", horizon_tag="ALLOCATION", display_name="SPDR Gold"))
        db.add(WatchlistItem(symbol="UGL", asset_class="PM_ETF", horizon_tag="ALLOCATION", display_name="2x Gold"))
        db.commit()

    def override_get_db():
        db = TestingSession()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds_dir))
    monkeypatch.setattr(settings, "backups_dir", str(backups_dir))
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{db_file}")
    monkeypatch.setattr(settings, "desk_password", "nas-secret")
    monkeypatch.setattr(settings, "ingest_token", "feed-token-123")
    monkeypatch.setattr(settings, "enable_scheduler", False)

    fastapi_app.dependency_overrides[get_db] = override_get_db
    fastapi_app.state.risk_session_factory = TestingSession
    fastapi_app.state.risk_runner = RiskWorkflowRunner(
        session_factory=TestingSession,
        feeds_dir=feeds_dir,
        router=LLMRouter(provider="none"),
        max_concurrent_deep_dives=2,
    )
    with TestClient(fastapi_app) as client:
        yield client
    fastapi_app.dependency_overrides.clear()


def test_auth_watchlist_radar_deep_dive_hitl_and_ingest(isolated_client: TestClient):
    client = isolated_client

    # 1. Protected endpoint rejects unauthenticated caller when DESK_PASSWORD is set
    r_unauth = client.get("/api/v1/risk/watchlist")
    assert r_unauth.status_code == 401

    # Login sets HttpOnly session cookie + CSRF cookie
    r_login = client.post("/api/v1/risk/auth/login", json={"password": "nas-secret"})
    assert r_login.status_code == 200
    csrf_headers = {"X-CSRF-Token": client.cookies.get("solo_risk_csrf", "")}
    assert client.get("/api/v1/risk/watchlist").status_code == 200

    # Unsafe POST without CSRF header must fail with 403
    r_no_csrf = client.post("/api/v1/risk/watchlist", json={"symbol": "AAPL", "asset_class": "STOCK", "horizon_tag": "ALLOCATION", "display_name": "Apple"})
    assert r_no_csrf.status_code == 403

    # 2. Add & patch watchlist item
    r_add = client.post("/api/v1/risk/watchlist", headers=csrf_headers, json={"symbol": "AAPL", "asset_class": "STOCK", "horizon_tag": "ALLOCATION", "display_name": "Apple"})
    assert r_add.status_code == 200
    r_patch = client.patch("/api/v1/risk/watchlist/AAPL", headers=csrf_headers, json={"horizon_tag": "SWING"})
    assert r_patch.status_code == 200
    assert r_patch.json()["horizon_tag"] == "SWING"

    # 3. Run lightweight radar (returns UGL as HIGH_RED and checks staleness)
    r_radar = client.post("/api/v1/risk/radar/run", headers=csrf_headers, json={"as_of_date": "2026-12-02"})
    assert r_radar.status_code == 200
    radar_map = {item["symbol"]: item for item in r_radar.json()["results"]}
    assert radar_map["UGL"]["radar_status"] == "HIGH_RED"
    assert radar_map["GLD"]["is_data_stale"] is False

    # 4. Run on-demand deep dive synchronously (wait=true) -> creates PENDING_REVIEW card
    r_deep = client.post(
        "/api/v1/risk/deep-dive/run",
        headers=csrf_headers,
        json={"symbol": "AAPL", "asset_class": "STOCK", "horizon_tag": "ALLOCATION", "focus_note": "检查现金流", "as_of_date": "2026-12-02", "wait": True},
    )
    assert r_deep.status_code == 200
    run_id = r_deep.json()["run_id"]
    r_run = client.get(f"/api/v1/risk/runs/{run_id}")
    assert r_run.json()["status"] == "PENDING_REVIEW"

    pending = client.get("/api/v1/risk/cards/pending").json()["cards"]
    assert len(pending) == 1
    card_id = pending[0]["card_id"]

    # 5. Founder HITL sign-off & duplicate sign-off 409 conflict
    r_dec = client.post(f"/api/v1/risk/cards/{card_id}/decision", headers=csrf_headers, json={"decision": "APPROVE", "notes": "现金流稳健"})
    assert r_dec.status_code == 200
    assert r_dec.json()["status"] == "ARCHIVED"
    r_dup = client.post(f"/api/v1/risk/cards/{card_id}/decision", headers=csrf_headers, json={"decision": "REJECT", "notes": "dup"})
    assert r_dup.status_code == 409

    archive = client.get("/api/v1/risk/archive").json()["items"]
    assert len(archive) == 1
    assert len(archive[0]["sha256_hash"]) == 64

    # 6. HTTP feed ingest token enforcement
    r_bad_ing = client.post("/api/v1/risk/feeds/ingest", json={"symbol": "MSFT", "asset_class": "STOCK", "bars": []})
    assert r_bad_ing.status_code == 401
    r_ok_ing = client.post(
        "/api/v1/risk/feeds/ingest",
        headers={"X-Ingest-Token": "feed-token-123"},
        json={"symbol": "MSFT", "asset_class": "STOCK", "metadata": {"name": "Microsoft"}},
    )
    assert r_ok_ing.status_code == 200

    # 7. Weekly backtest, runs mode filter with card_id & system backup endpoints
    r_bt = client.post("/api/v1/risk/backtest/run", headers=csrf_headers, json={"as_of_date": "2026-12-02"})
    assert r_bt.status_code == 200
    r_bk = client.post("/api/v1/risk/system/backup", headers=csrf_headers)
    assert r_bk.status_code == 200

    # Trigger another radar run then query /runs?mode=DEEP_DIVE&limit=1
    assert client.post("/api/v1/risk/radar/run", headers=csrf_headers, json={"as_of_date": "2026-12-02"}).status_code == 200
    deep_list = client.get("/api/v1/risk/runs?mode=DEEP_DIVE&limit=1").json()["runs"]
    assert len(deep_list) == 1
    assert deep_list[0]["run_id"] == run_id
    assert deep_list[0]["card_id"] == card_id
