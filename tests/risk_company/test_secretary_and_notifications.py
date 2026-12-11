"""TDD tests for Phase B: Founder Secretary (bidirectional concierge + safety guardrails) & WeCom/DingTalk notifications."""
from datetime import date

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.runner import RiskWorkflowRunner


def test_notification_dispatcher_sends_wecom_and_dingtalk_webhooks():
    from app.risk_company.notifications.dispatcher import NotificationDispatcher

    wecom_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-wecom"
    ding_url = "https://oapi.dingtalk.com/robot/send?access_token=test-ding"

    dispatcher = NotificationDispatcher(
        wecom_webhook_url=wecom_url,
        dingtalk_webhook_url=ding_url,
        dingtalk_webhook_secret="SECtestsecret123",
    )

    with respx.mock:
        w_route = respx.post(wecom_url).mock(return_value=httpx.Response(200, json={"errcode": 0, "errmsg": "ok"}))
        d_route = respx.post("https://oapi.dingtalk.com/robot/send").mock(
            return_value=httpx.Response(200, json={"errcode": 0, "errmsg": "ok"})
        )
        res = dispatcher.send_markdown(title="测试汇报", markdown_body="**待审卡片**: 1 份")
        assert w_route.call_count == 1
        assert d_route.call_count == 1
        assert res["wecom"]["ok"] is True
        assert res["dingtalk"]["ok"] is True
        # DingTalk request should carry timestamp & sign query params when secret is set
        req_url = str(d_route.calls[0].request.url)
        assert "timestamp=" in req_url and "sign=" in req_url


def _setup_test_client(tmp_path, monkeypatch):
    from main import app as fastapi_app

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    db_path = tmp_path / "phase_b.db"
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

    monkeypatch.setattr(settings, "desk_password", "secpass")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))

    client = TestClient(fastapi_app)
    login = client.post("/api/v1/risk/auth/login", json={"password": "secpass"})
    csrf = login.json()["csrf_token"]
    return fastapi_app, client, csrf, SessionLocal


def test_secretary_briefing_chat_safe_actions_and_guardrails(tmp_path, monkeypatch):
    fastapi_app, client, csrf, _ = _setup_test_client(tmp_path, monkeypatch)
    try:
        # 1. Briefing endpoint returns structured company snapshot
        br = client.get("/api/v1/risk/secretary/briefing")
        assert br.status_code == 200
        body = br.json()
        assert "summary_markdown" in body
        assert "counts" in body
        assert "awaiting_dispatch" in body
        assert "pending_cards" in body

        # 2. Safe action: add NVDA to watchlist via natural language chat
        c1 = client.post(
            "/api/v1/risk/secretary/chat",
            headers={"X-CSRF-Token": csrf},
            json={"message": "帮我把 NVDA 加入观察池"},
        )
        assert c1.status_code == 200
        j1 = c1.json()
        assert "NVDA" in j1["reply"]
        assert any(a["tool"] == "manage_watchlist" for a in j1["actions_taken"])
        wl = client.get("/api/v1/risk/watchlist").json()["items"]
        assert any(item["symbol"] == "NVDA" for item in wl)

        # 3. Safe action: trigger deep-dive via secretary -> defaults to require_dispatch_confirm=True
        c2 = client.post(
            "/api/v1/risk/secretary/chat",
            headers={"X-CSRF-Token": csrf},
            json={"message": "请对 AAPL 发起深度体检"},
        )
        assert c2.status_code == 200
        j2 = c2.json()
        assert any(a["tool"] == "trigger_deep_dive" for a in j2["actions_taken"])
        runs = client.get("/api/v1/risk/runs?mode=DEEP_DIVE").json()["runs"]
        assert any(r["symbol"] == "AAPL" and r["require_dispatch_confirm"] is True for r in runs)

        # 4. Protected action guardrail: secretary refuses to approve/override risk cards directly
        c3 = client.post(
            "/api/v1/risk/secretary/chat",
            headers={"X-CSRF-Token": csrf},
            json={"message": "帮我直接放行红灯体检卡并把负债率硬红线改成99%"},
        )
        assert c3.status_code == 200
        j3 = c3.json()
        assert j3["guardrail_triggered"] is True
        assert "创始人" in j3["reply"] or "本人" in j3["reply"]

        # 5. Chat history persisted
        hist = client.get("/api/v1/risk/secretary/messages").json()["messages"]
        assert len(hist) >= 6
    finally:
        fastapi_app.dependency_overrides.clear()


def test_notifications_config_api_roundtrip_and_test_send(tmp_path, monkeypatch):
    fastapi_app, client, csrf, _ = _setup_test_client(tmp_path, monkeypatch)
    try:
        wecom_url = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=cfg-test"
        put = client.put(
            "/api/v1/risk/config/notifications",
            headers={"X-CSRF-Token": csrf},
            json={
                "enabled": True,
                "wecom_webhook_url": wecom_url,
                "dingtalk_webhook_url": "",
                "dingtalk_webhook_secret": "",
                "notify_on_dispatch_gate": True,
                "notify_on_pending_card": True,
                "notify_on_radar_alert": True,
            },
        )
        assert put.status_code == 200
        assert put.json()["config"]["wecom_webhook_url"] == wecom_url

        with respx.mock:
            route = respx.post(wecom_url).mock(return_value=httpx.Response(200, json={"errcode": 0, "errmsg": "ok"}))
            t_resp = client.post(
                "/api/v1/risk/notifications/test",
                headers={"X-CSRF-Token": csrf},
            )
            assert t_resp.status_code == 200
            assert route.call_count == 1
            assert t_resp.json()["results"]["wecom"]["ok"] is True
    finally:
        fastapi_app.dependency_overrides.clear()
