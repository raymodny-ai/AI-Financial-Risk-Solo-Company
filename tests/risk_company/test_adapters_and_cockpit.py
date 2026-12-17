"""TDD tests for v5.0: ExternalFeedAdapter framework (multi-resonance 8524 + FRED macro), soft alerts, tool, & Cockpit API."""
from datetime import date

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models.database import Base, get_db
from app.risk_company.agents.risk_compliance import verify_provenance
from app.risk_company.agents.schemas import ClaimRef
from app.risk_company.data_providers.provider import UserFeedDataProvider
from app.risk_company.data_providers.schemas import AssetClass, HorizonTag
from app.risk_company.data_providers.seed_data import ensure_seed_samples
from app.risk_company.llm.router import LLMRouter
from app.risk_company.orchestrator.runner import RiskWorkflowRunner
from app.risk_company.quant.calculator import compute_quant_snapshot
from app.risk_company.quant.rules import evaluate_rules


def _sample_8524_scores(total_score=3.5, gex_cal=-1_500_000_000.0, vix_state="BACKWARDATION", dix=47.8):
    return {
        "timestamp": "2026-12-16T20:38:27",
        "resonance": {
            "total_score": total_score,
            "max_score": 5.0,
            "alert_level": "HIGH_WARNING" if total_score >= 3.0 else "NO_SIGNAL",
            "resonance_pct": round(total_score / 5.0 * 100.0, 1),
        },
        "dimensions": {
            "gex": {
                "score": 1.0,
                "state": "NEGATIVE_GAMMA",
                "details": "spot 6893 击穿 put_wall 7000 — dealer 启动保护性对冲",
                "gex_local": gex_cal,
                "gex_calibrated": gex_cal,
                "put_wall_level": 7000.0,
                "call_wall_level": 7250.0,
                "flip_zone_lower": 7230.5,
                "flip_zone_upper": 7266.6,
            },
            "vix": {
                "score": 1.0,
                "state": vix_state,
                "details": "近月升水倒挂" if vix_state == "BACKWARDATION" else "期限结构正常",
                "vix_spot": 28.4,
            },
            "crypto": {"score": 0.5, "state": "NORMAL", "details": "加密市场正常"},
            "darkpool": {"score": 0.5, "state": "ELEVATED", "details": "暗盘买盘抬升", "dix_value": dix},
            "cross_asset": {"score": 0.5, "state": "RISK_OFF", "details": "跨资产避险升温"},
        },
    }


def test_multi_resonance_adapter_fetches_caches_and_degrades_gracefully():
    from app.risk_company.data_providers.adapters.multi_resonance import (
        MultiResonanceAdapter,
        clear_resonance_cache,
    )

    clear_resonance_cache()
    adapter = MultiResonanceAdapter(base_url="http://192.168.1.190:8524", timeout_seconds=3.0)

    with respx.mock:
        route = respx.get("http://192.168.1.190:8524/api/dashboard/scores").mock(
            return_value=httpx.Response(200, json=_sample_8524_scores())
        )
        res1 = adapter.fetch_scores()
        res2 = adapter.fetch_scores()
        assert res1["ok"] is True
        assert res1["resonance"]["total_score"] == 3.5
        # TTL cache prevents duplicate HTTP call within 60s
        assert route.call_count == 1

    # Graceful degradation when 8524 is unreachable
    clear_resonance_cache()
    with respx.mock:
        respx.get("http://192.168.1.190:8524/api/dashboard/scores").mock(side_effect=httpx.ConnectError("down"))
        down_res = adapter.fetch_scores()
        assert down_res["ok"] is False


def test_fred_macro_adapter_downloads_and_caches_reference_csvs(tmp_path):
    from app.risk_company.data_providers.adapters.fred_macro import FredMacroAdapter

    feeds_dir = tmp_path / "feeds"
    adapter = FredMacroAdapter(feeds_dir=feeds_dir, timeout_seconds=5.0)
    sample_csv = "observation_date,DFII10\n2026-12-01,1.85\n2026-12-02,.\n2026-12-03,1.92\n"

    with respx.mock:
        respx.get("https://fred.stlouisfed.org/graph/fredgraph.csv").mock(
            return_value=httpx.Response(200, text=sample_csv)
        )
        summary = adapter.sync_series(series_ids=["DFII10"])
        assert summary["ok"] is True
        assert summary["synced"]["DFII10"]["rows"] == 2
        csv_path = feeds_dir / "reference" / "DFII10.csv"
        assert csv_path.exists()
        txt = csv_path.read_text(encoding="utf-8")
        assert "date,value" in txt
        assert "2026-12-03,1.92" in txt


@pytest.mark.asyncio
async def test_8524_quant_injection_soft_yellow_alerts_and_tool_provenance(tmp_path, monkeypatch):
    import app.risk_company.skills.tools.builtins  # noqa: F401
    from app.risk_company.data_providers.adapters.multi_resonance import clear_resonance_cache
    from app.risk_company.skills.tools.registry import TOOL_REGISTRY

    clear_resonance_cache()
    monkeypatch.setattr(settings, "enable_multi_resonance_adapter", True)
    monkeypatch.setattr(settings, "multi_resonance_base_url", "http://192.168.1.190:8524")

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    provider = UserFeedDataProvider(feeds)
    bundle = provider.load_bundle("AAPL", AssetClass.STOCK, as_of_date=date(2026, 2, 20))

    with respx.mock:
        respx.get("http://192.168.1.190:8524/api/dashboard/scores").mock(
            return_value=httpx.Response(200, json=_sample_8524_scores(total_score=3.5, gex_cal=-1.5e9, vix_state="BACKWARDATION"))
        )
        respx.get("http://192.168.1.190:8524/api/gex/AAPL/latest").mock(
            return_value=httpx.Response(404, json={"detail": "not tracked"})
        )
        snap = compute_quant_snapshot(bundle, provider, HorizonTag.ALLOCATION, as_of_date=date(2026, 2, 20))
        rules = evaluate_rules(snap, bundle, HorizonTag.ALLOCATION)

        assert snap.metrics["Q-RES-SCORE"].value == 3.5
        assert snap.metrics["Q-GEX-PUT-WALL"].value == 7000.0
        assert snap.metrics["Q-VIX-SPOT"].value == 28.4
        assert snap.metrics["Q-DARKPOOL-DIX"].value == 47.8

        # Soft yellow alerts triggered, never forced_high_red from 8524 alone
        yellow_ids = {a.rule_id for a in rules.yellow_alerts}
        assert "R-RES-HIGH" in yellow_ids
        assert "R-GEX-NEG-WALL" in yellow_ids
        assert "R-VIX-BACKWARDATION" in yellow_ids
        assert rules.forced_high_red is False

        # Tool lookup produces provenance-verified ToolEvidence
        tool = TOOL_REGISTRY.get("multi_resonance_lookup")
        assert tool is not None
        ev = await tool.run(tool.args_schema(), {"symbol": "AAPL"})
        assert ev.doc_id == "tool:multi_resonance:AAPL"
        assert ev.metrics["resonance_score"] == 3.5

        issues = verify_provenance(
            claims=[
                ClaimRef(
                    text="大盘多源共振升高至3.5分",
                    evidence_refs=[ev.doc_id],
                    cited_values={f"{ev.doc_id}.resonance_score": 3.5},
                )
            ],
            snapshot=snap,
            bundle=bundle,
            tool_evidence=[ev.model_dump()],
        )
        assert issues == []


def test_cockpit_overview_and_adapters_api(tmp_path, monkeypatch):
    from main import app as fastapi_app
    from app.risk_company.data_providers.adapters.multi_resonance import clear_resonance_cache

    clear_resonance_cache()
    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    db_path = tmp_path / "cockpit.db"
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

    monkeypatch.setattr(settings, "desk_password", "cpass")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    monkeypatch.setattr(settings, "enable_multi_resonance_adapter", True)
    monkeypatch.setattr(settings, "multi_resonance_base_url", "http://192.168.1.190:8524")
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))

    try:
        client = TestClient(fastapi_app)
        login = client.post("/api/v1/risk/auth/login", json={"password": "cpass"})
        csrf = login.json()["csrf_token"]

        with respx.mock:
            respx.get("http://192.168.1.190:8524/api/dashboard/scores").mock(
                return_value=httpx.Response(200, json=_sample_8524_scores(total_score=1.25, vix_state="CONTANGO"))
            )
            ov = client.get("/api/v1/risk/cockpit/overview")
            assert ov.status_code == 200
            body = ov.json()
            assert body["resonance"]["ok"] is True
            assert body["resonance"]["resonance"]["total_score"] == 1.25
            assert "briefing" in body
            assert "adapters" in body

            ad = client.get("/api/v1/risk/adapters")
            assert ad.status_code == 200
            ids = {a["adapter_id"] for a in ad.json()["adapters"]}
            assert "multi_resonance_8524" in ids
            assert "fred_macro_public" in ids

            sync_res = client.post(
                "/api/v1/risk/adapters/multi_resonance_8524/sync",
                headers={"X-CSRF-Token": csrf},
            )
            assert sync_res.status_code == 200
            assert sync_res.json()["ok"] is True
    finally:
        fastapi_app.dependency_overrides.clear()
