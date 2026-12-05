"""Tests for core configuration, SQLite WAL setup, risk ORM models, and single-user auth."""
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, text

from app.core.config import Settings
from app.models.database import Base
from app.risk_company.models import (
    WatchlistItem,
    WorkflowRun,
    WorkflowCheckpoint,
    RiskCard,
    ReviewAudit,
    WeeklyBacktest,
    RuleConfig,
)
from app.risk_company.auth import (
    verify_ingest_token,
    create_session_cookie,
    verify_session_token,
    create_csrf_token,
    verify_csrf_token,
    verify_desk_session,
)
from starlette.requests import Request


def test_default_database_url_is_portable():
    s = Settings(_env_file=None)
    assert "F:/" not in s.database_url
    assert s.database_url.startswith("sqlite:///")
    assert s.scheduler_timezone == "America/New_York"
    assert s.max_concurrent_deep_dives == 2
    assert s.dev_allow_no_auth is False
    assert s.enable_legacy_routes is False
    assert "*" not in s.allowed_origins_list
    assert "*" not in s.allowed_hosts_list


def test_risk_tables_creation_and_wal(tmp_path):
    db_file = tmp_path / "test_desk.db"
    engine = create_engine(
        f"sqlite:///{db_file}",
        connect_args={"check_same_thread": False},
    )
    with engine.connect() as conn:
        conn.execute(text("PRAGMA journal_mode=WAL"))
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
    Base.metadata.create_all(bind=engine)
    assert mode.lower() == "wal"
    assert WatchlistItem.__tablename__ == "watchlist_items"
    assert WorkflowRun.__tablename__ == "workflow_runs"
    assert WorkflowCheckpoint.__tablename__ == "workflow_checkpoints"
    assert RiskCard.__tablename__ == "risk_cards"
    assert ReviewAudit.__tablename__ == "review_audits"
    assert WeeklyBacktest.__tablename__ == "weekly_backtests"
    assert RuleConfig.__tablename__ == "rule_configs"


def test_ingest_token_and_session_cookie():
    with pytest.raises(HTTPException) as exc:
        verify_ingest_token("wrong", expected_token="secret123")
    assert exc.value.status_code == 401

    verify_ingest_token("secret123", expected_token="secret123")

    token = create_session_cookie("pass123", secret="test-secret")
    assert verify_session_token(token, secret="test-secret") is True
    assert verify_session_token("bad.token", secret="test-secret") is False

def test_session_cookie_bound_to_current_password():
    token = create_session_cookie("pass123", secret="test-secret")
    assert verify_session_token(token, secret="test-secret", expected_password="pass123") is True
    assert verify_session_token(token, secret="test-secret", expected_password="changed-pass") is False


def test_fail_closed_auth_and_csrf_binding(monkeypatch):
    from app.core.config import settings

    # Empty ingest token must fail-closed by default
    with pytest.raises(HTTPException) as exc_ing:
        verify_ingest_token("", expected_token="")
    assert exc_ing.value.status_code == 401

    # Empty desk password must fail-closed unless dev_allow_no_auth=True
    monkeypatch.setattr(settings, "desk_password", "")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    req = Request({"type": "http", "method": "GET", "headers": [], "path": "/api/v1/risk/watchlist"})
    with pytest.raises(HTTPException) as exc_desk:
        verify_desk_session(req)
    assert exc_desk.value.status_code == 401

    # Explicit dev opt-in allows local open mode
    monkeypatch.setattr(settings, "dev_allow_no_auth", True)
    verify_desk_session(req)

    # CSRF token is bound to session token
    csrf = create_csrf_token("sess-abc", secret="test-secret")
    assert verify_csrf_token(csrf, "sess-abc", secret="test-secret") is True
    assert verify_csrf_token(csrf, "sess-other", secret="test-secret") is False
    assert verify_csrf_token("tampered", "sess-abc", secret="test-secret") is False
