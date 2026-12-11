"""Tests for Phase C: Feishu interactive cards, token caching, bidirectional chat callback, and dispatch-gate card action."""
import json

import httpx
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.notifications.feishu import FeishuClient, clear_feishu_token_cache
from app.risk_company.orchestrator.runner import RiskWorkflowRunner


def test_feishu_client_caches_token_and_sends_interactive_card():
    clear_feishu_token_cache()
    client = FeishuClient(app_id="cli_test123", app_secret="sec_test456")

    with respx.mock:
        tok_route = respx.post("https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal").mock(
            return_value=httpx.Response(200, json={"code": 0, "tenant_access_token": "t-abc123", "expire": 7200})
        )
        msg_route = respx.post("https://open.feishu.cn/open-apis/im/v1/messages").mock(
            return_value=httpx.Response(200, json={"code": 0, "data": {"message_id": "om_1"}})
        )
        card = FeishuClient.build_dispatch_gate_card(
            run_id="DEEP-INTC-1234",
            symbol="INTC",
            asset_class="STOCK",
            horizon_tag="ALLOCATION",
            dispatch_plan={
                "selected_seats": ["stock_specialist", "macro_specialist"],
                "custom_specialists": [{"role_name": "半导体周期专家", "focus_area": "晶圆代工CapEx"}],
                "rationale": "精准派单",
            },
        )
        res1 = client.send_card("oc_chat1", "chat_id", card)
        res2 = client.send_card("oc_chat1", "chat_id", card)
        assert res1["ok"] is True
        assert res2["ok"] is True
        # Token should be fetched once and reused from cache
        assert tok_route.call_count == 1
        assert msg_route.call_count == 2


def test_feishu_callback_challenge_bidirectional_chat_and_card_confirm_dispatch(tmp_path, monkeypatch):
    from main import app as fastapi_app

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    db_path = tmp_path / "feishu_test.db"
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

    monkeypatch.setattr(settings, "desk_password", "fpass")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))

    try:
        client = TestClient(fastapi_app)
        login = client.post("/api/v1/risk/auth/login", json={"password": "fpass"})
        csrf = login.json()["csrf_token"]

        # 1. URL verification challenge
        ch = client.post("/api/v1/risk/feishu/callback", json={"type": "url_verification", "challenge": "xyz-999"})
        assert ch.status_code == 200
        assert ch.json()["challenge"] == "xyz-999"

        # 2. Bidirectional text command -> adds TSLA to watchlist via Founder Secretary
        ev = client.post(
            "/api/v1/risk/feishu/callback",
            json={"event": {"message": {"content": json.dumps({"text": "帮我把 TSLA 加入观察池"})}}},
        )
        assert ev.status_code == 200
        assert ev.json()["ok"] is True
        assert "TSLA" in ev.json()["reply"]

        # 3. Create a deep-dive paused at AWAITING_DISPATCH, then approve via Feishu interactive card action!
        dd = client.post(
            "/api/v1/risk/deep-dive/run",
            headers={"X-CSRF-Token": csrf},
            json={
                "symbol": "AAPL",
                "asset_class": "STOCK",
                "horizon_tag": "ALLOCATION",
                "as_of_date": "2026-02-20",
                "wait": True,
                "require_dispatch_confirm": True,
            },
        )
        run_id = dd.json()["run_id"]
        assert client.get(f"/api/v1/risk/runs/{run_id}").json()["status"] == "AWAITING_DISPATCH"

        card_cb = client.post(
            "/api/v1/risk/feishu/callback",
            json={
                "action": {
                    "value": {
                        "action": "confirm_dispatch",
                        "run_id": run_id,
                        "selected_seats": ["stock_specialist"],
                        "custom_specialists": [],
                        "rationale": "飞书一键放行",
                    }
                }
            },
        )
        assert card_cb.status_code == 200
        assert card_cb.json()["ok"] is True
        # Background task in TestClient completes before response returns -> run finishes at PENDING_REVIEW
        after = client.get(f"/api/v1/risk/runs/{run_id}").json()
        assert after["status"] == "PENDING_REVIEW"
        assert after["card_id"] is not None

        # 4. Guardrail: unauthorized card action rejected
        bad_cb = client.post(
            "/api/v1/risk/feishu/callback",
            json={"action": {"value": {"action": "approve_red_card", "card_id": after["card_id"]}}},
        )
        assert bad_cb.status_code == 200
        assert bad_cb.json()["ok"] is False
    finally:
        fastapi_app.dependency_overrides.clear()
