"""Tests for deep-dive QUEUED vs RUNNING status, active-first ordering, deduplication, and selectable deletion."""
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.models import RiskCard, WatchlistItem, WorkflowRun
from app.risk_company.orchestrator.runner import RiskWorkflowRunner, submit_human_decision


def _setup_api(tmp_path, monkeypatch):
    from main import app as fastapi_app

    db_path = tmp_path / "queue_mgmt.db"
    feeds_dir = tmp_path / "feeds"
    ensure_seed_samples(feeds_dir)
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def _override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(settings, "desk_password", "qpass")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    fastapi_app.dependency_overrides[get_db] = _override_db
    runner = RiskWorkflowRunner(SessionLocal, feeds_dir, LLMRouter(provider="none"), max_concurrent_deep_dives=1)
    fastapi_app.state.risk_runner = runner

    client = TestClient(fastapi_app)
    login = client.post("/api/v1/risk/auth/login", json={"password": "qpass"})
    csrf = login.json()["csrf_token"]
    return fastapi_app, SessionLocal, runner, client, csrf


def test_queued_status_running_first_ordering_dedupe_and_selectable_delete(tmp_path, monkeypatch):
    fastapi_app, SessionLocal, runner, client, csrf = _setup_api(tmp_path, monkeypatch)
    try:
        # 1. Newly created deep-dive run starts in QUEUED status
        rid_aapl = runner.create_deep_dive_run("AAPL", AssetClass.STOCK, HorizonTag.ALLOCATION, as_of_date=date(2026, 12, 2))
        with SessionLocal() as db:
            r = db.query(WorkflowRun).filter_by(run_id=rid_aapl).first()
            assert r.status == "QUEUED"

        # 2. Duplicate deep-dive request for AAPL is blocked with HTTP 409
        dup = client.post(
            "/api/v1/risk/deep-dive/run",
            headers={"X-CSRF-Token": csrf},
            json={"symbol": "AAPL", "asset_class": "STOCK", "horizon_tag": "ALLOCATION", "wait": False},
        )
        assert dup.status_code == 409

        # 3. Watchlist deep-dive-all skips AAPL (already active) and queues only GLD
        with SessionLocal() as db:
            db.add(WatchlistItem(symbol="AAPL", asset_class="STOCK", horizon_tag="ALLOCATION", display_name="Apple"))
            db.add(WatchlistItem(symbol="GLD", asset_class="PM_ETF", horizon_tag="ALLOCATION", display_name="Gold"))
            db.commit()

        # Patch execute_deep_dive_batch so background task doesn't mutate statuses before we assert ordering
        async def _noop_batch(run_ids):
            return None

        monkeypatch.setattr(runner, "execute_deep_dive_batch", _noop_batch)
        all_res = client.post("/api/v1/risk/watchlist/deep-dive-all", headers={"X-CSRF-Token": csrf})
        assert all_res.status_code == 200
        body = all_res.json()
        assert body["queued"] == 1
        assert body["skipped"] == 1
        assert body["skipped_symbols"] == ["AAPL"]
        rid_gld = body["run_ids"][0]

        # 4. Mark older AAPL as RUNNING and add a newer COMPLETED run -> RUNNING must sort first, then QUEUED, then others
        with SessionLocal() as db:
            db.query(WorkflowRun).filter_by(run_id=rid_aapl).update({"status": "RUNNING", "current_node": "specialists_node"})
            db.add(
                WorkflowRun(
                    run_id="DEEP-SPY-DONE",
                    symbol="SPY",
                    asset_class="ETF",
                    horizon_tag="ALLOCATION",
                    mode="DEEP_DIVE",
                    status="COMPLETED",
                    current_node="assemble_card_node",
                )
            )
            db.commit()

        runs_resp = client.get("/api/v1/risk/runs?limit=10&mode=DEEP_DIVE")
        assert runs_resp.status_code == 200
        ordered_ids = [item["run_id"] for item in runs_resp.json()["runs"]]
        assert ordered_ids[0] == rid_aapl  # RUNNING pinned at top
        assert ordered_ids[1] == rid_gld   # QUEUED second
        assert ordered_ids[2] == "DEEP-SPY-DONE"

        # 5. Single delete removes QUEUED run cleanly
        del_one = client.delete(f"/api/v1/risk/runs/{rid_gld}", headers={"X-CSRF-Token": csrf})
        assert del_one.status_code == 200
        assert del_one.json()["deleted"] == rid_gld

        # 6. Batch delete removes selected runs but protects ARCHIVED audit card runs
        with SessionLocal() as db:
            db.add(
                WorkflowRun(
                    run_id="DEEP-ARCH-1",
                    symbol="SLV",
                    asset_class="PM_ETF",
                    horizon_tag="ALLOCATION",
                    mode="DEEP_DIVE",
                    status="COMPLETED",
                )
            )
            db.add(
                RiskCard(
                    card_id="CARD-ARCH-1",
                    run_id="DEEP-ARCH-1",
                    symbol="SLV",
                    asset_class="PM_ETF",
                    horizon_tag="ALLOCATION",
                    as_of_date=date(2026, 12, 2),
                    ai_rating="LOW_GREEN",
                    status="PENDING_REVIEW",
                    card_payload={},
                )
            )
            db.commit()
            submit_human_decision(db, "CARD-ARCH-1", decision="WATCH", notes="sealed")

        batch = client.post(
            "/api/v1/risk/runs/batch-delete",
            headers={"X-CSRF-Token": csrf},
            json={"run_ids": [rid_aapl, "DEEP-SPY-DONE", "DEEP-ARCH-1"]},
        )
        assert batch.status_code == 200
        bjson = batch.json()
        assert set(bjson["deleted"]) == {rid_aapl, "DEEP-SPY-DONE"}
        assert len(bjson["skipped"]) == 1
        assert bjson["skipped"][0]["run_id"] == "DEEP-ARCH-1"
    finally:
        fastapi_app.dependency_overrides.clear()
