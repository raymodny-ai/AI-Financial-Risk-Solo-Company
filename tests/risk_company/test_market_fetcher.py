"""Tests for online market data auto-fetch (Yahoo Finance v8 + Stooq fallback) and atomic CSV caching."""
from datetime import date
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.runner import RiskWorkflowRunner


def _sample_yahoo_payload():
    # 5 daily bars ending 2026-12-04
    base_ts = 1796050800  # 2026-11-30 15:00:00 UTC (10:00 EST)
    stamps = [base_ts + i * 86400 for i in range(5)]
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": "INTC",
                        "longName": "Intel Corporation",
                        "currency": "USD",
                        "exchangeName": "NMS",
                    },
                    "timestamp": stamps,
                    "indicators": {
                        "quote": [
                            {
                                "open": [24.0, 24.5, 25.0, 24.8, 25.2],
                                "high": [24.8, 25.1, 25.4, 25.3, 25.9],
                                "low": [23.8, 24.2, 24.7, 24.5, 25.0],
                                "close": [24.5, 25.0, 24.8, 25.2, 25.7],
                                "volume": [45_000_000, 48_000_000, 41_000_000, 39_000_000, 52_000_000],
                            }
                        ],
                        "adjclose": [{"adjclose": [24.5, 25.0, 24.8, 25.2, 25.7]}],
                    },
                }
            ],
            "error": None,
        }
    }


def test_auto_fetch_yahoo_caches_bars_and_metadata_and_respects_cooldown(tmp_path):
    from app.risk_company.data_providers.fetcher import clear_fetch_cooldowns

    clear_fetch_cooldowns()
    feeds_dir = tmp_path / "feeds"
    provider = UserFeedDataProvider(feeds_dir, auto_fetch=True)

    with respx.mock:
        route = respx.get("https://query1.finance.yahoo.com/v8/finance/chart/INTC").mock(
            return_value=httpx.Response(200, json=_sample_yahoo_payload())
        )
        bundle = provider.load_bundle("INTC", AssetClass.STOCK, as_of_date=date(2026, 12, 4))
        assert route.call_count == 1
        assert len(bundle.bars) == 5
        assert bundle.metadata.name == "Intel Corporation"
        assert (feeds_dir / "bars" / "INTC.csv").exists()
        assert (feeds_dir / "metadata" / "INTC.json").exists()

        # Second load uses cached CSV without hitting Yahoo again
        bundle2 = provider.load_bundle("INTC", AssetClass.STOCK, as_of_date=date(2026, 12, 4))
        assert route.call_count == 1
        assert len(bundle2.bars) == 5


def test_auto_fetch_falls_back_to_stooq_when_yahoo_fails(tmp_path):
    from app.risk_company.data_providers.fetcher import clear_fetch_cooldowns

    clear_fetch_cooldowns()
    feeds_dir = tmp_path / "feeds"
    provider = UserFeedDataProvider(feeds_dir, auto_fetch=True)

    stooq_csv = (
        "Date,Open,High,Low,Close,Volume\n"
        "2026-12-01,24.1,24.9,24.0,24.6,40000000\n"
        "2026-12-02,24.6,25.2,24.5,25.1,42000000\n"
        "2026-12-03,25.1,25.5,24.9,25.3,41000000\n"
        "2026-12-04,25.3,26.0,25.1,25.8,50000000\n"
    )
    with respx.mock:
        respx.get("https://query1.finance.yahoo.com/v8/finance/chart/NVDA").mock(
            return_value=httpx.Response(429, text="Too Many Requests")
        )
        stooq_route = respx.get("https://stooq.com/q/d/l/").mock(
            return_value=httpx.Response(200, text=stooq_csv)
        )
        bundle = provider.load_bundle("NVDA", AssetClass.STOCK, as_of_date=date(2026, 12, 4))
        assert stooq_route.call_count == 1
        assert len(bundle.bars) == 4
        assert float(bundle.bars["close"].iloc[-1]) == pytest.approx(25.8)
        assert (feeds_dir / "bars" / "NVDA.csv").exists()


def test_manual_fetch_endpoint_returns_fetched_summary(tmp_path, monkeypatch):
    from app.risk_company.data_providers.fetcher import clear_fetch_cooldowns
    from main import app as fastapi_app

    clear_fetch_cooldowns()
    db_path = tmp_path / "fetch_api.db"
    feeds_dir = tmp_path / "feeds"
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
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds_dir))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds_dir, LLMRouter(provider="none"))

    try:
        client = TestClient(fastapi_app)
        login = client.post("/api/v1/risk/auth/login", json={"password": "fpass"})
        csrf = login.json()["csrf_token"]

        with respx.mock:
            respx.get("https://query1.finance.yahoo.com/v8/finance/chart/INTC").mock(
                return_value=httpx.Response(200, json=_sample_yahoo_payload())
            )
            resp = client.post(
                "/api/v1/risk/feeds/fetch",
                headers={"X-CSRF-Token": csrf},
                json={"symbol": "INTC", "asset_class": "STOCK", "force": True},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["fetched"] is True
        assert body["source"] == "yahoo"
        assert body["rows"] == 5
        assert (feeds_dir / "bars" / "INTC.csv").exists()
    finally:
        fastapi_app.dependency_overrides.clear()
