"""TDD tests for v6.0 dual-mode MCP Server (Streamable HTTP /mcp + stdio), 12 deterministic tools, & Markdown card export."""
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
from app.risk_company.orchestrator.runner import RiskWorkflowRunner


def _setup_mcp_client(tmp_path, monkeypatch):
    from main import app as fastapi_app

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    db_path = tmp_path / "mcp_v6.db"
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

    monkeypatch.setattr(settings, "desk_password", "mpass")
    monkeypatch.setattr(settings, "ingest_token", "mcp-secret-token")
    monkeypatch.setattr(settings, "dev_allow_no_auth", False)
    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", False)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    monkeypatch.setattr(settings, "obsidian_cards_dir", str(tmp_path / "obsidian_cards"))
    fastapi_app.dependency_overrides[get_db] = _override_db
    fastapi_app.state.risk_runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))

    return fastapi_app, TestClient(fastapi_app), feeds, tmp_path / "obsidian_cards", SessionLocal


def _rpc(client, method, params=None, req_id=1, headers=None):
    payload = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        payload["params"] = params
    return client.post("/mcp", json=payload, headers=headers or {})


def test_mcp_auth_handshake_tools_and_resources(tmp_path, monkeypatch):
    fastapi_app, client, _, _, _ = _setup_mcp_client(tmp_path, monkeypatch)
    try:
        # 1. Auth enforced when mcp_allow_lan_no_auth=False
        unauth = _rpc(client, "initialize")
        assert unauth.status_code == 401

        hdr = {"Authorization": "Bearer mcp-secret-token"}
        init = _rpc(client, "initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "qoder-cn"}}, headers=hdr)
        assert init.status_code == 200
        body = init.json()
        assert body["result"]["serverInfo"]["name"] == "solo-ai-risk-desk"

        # 2. List all 12 deterministic tools
        tools_res = _rpc(client, "tools/list", headers=hdr).json()
        tool_names = {t["name"] for t in tools_res["result"]["tools"]}
        expected = {
            "risk_get_briefing",
            "risk_manage_watchlist",
            "risk_fetch_market_data",
            "risk_compute_quant",
            "risk_get_8524_slice",
            "risk_pm_regime_diagnostics",
            "risk_get_lessons",
            "risk_run_light_radar",
            "risk_verify_provenance",
            "risk_save_card",
            "risk_submit_decision",
            "risk_push_notification",
        }
        assert expected.issubset(tool_names)

        # 3. Resources list & read playbooks
        res_list = _rpc(client, "resources/list", headers=hdr).json()
        uris = [r["uri"] for r in res_list["result"]["resources"]]
        assert any(u.startswith("risk://playbooks/") for u in uris)
        read_res = _rpc(client, "resources/read", {"uri": uris[0]}, headers=hdr).json()
        assert len(read_res["result"]["contents"][0]["text"]) > 20
    finally:
        fastapi_app.dependency_overrides.clear()


def test_mcp_e2e_quant_provenance_save_markdown_and_decision_seal(tmp_path, monkeypatch):
    fastapi_app, client, feeds, obs_dir, _ = _setup_mcp_client(tmp_path, monkeypatch)
    hdr = {"Authorization": "Bearer mcp-secret-token"}
    try:
        # 1. Compute deterministic quant snapshot for AAPL
        q_res = _rpc(
            client,
            "tools/call",
            {
                "name": "risk_compute_quant",
                "arguments": {"symbol": "AAPL", "asset_class": "STOCK", "horizon_tag": "ALLOCATION", "as_of_date": "2026-02-20"},
            },
            headers=hdr,
        ).json()
        q_data = json.loads(q_res["result"]["content"][0]["text"])
        assert q_data["symbol"] == "AAPL"
        vol20 = q_data["metrics"]["Q-GEN-VOL20"]["value"]
        assert vol20 is not None

        # 2. Provenance verification catches hallucinated number
        bad_prov = _rpc(
            client,
            "tools/call",
            {
                "name": "risk_verify_provenance",
                "arguments": {
                    "symbol": "AAPL",
                    "asset_class": "STOCK",
                    "horizon_tag": "ALLOCATION",
                    "as_of_date": "2026-02-20",
                    "claims": [
                        {
                            "text": "20日波动率飙升至99.9%",
                            "evidence_refs": ["Q-GEN-VOL20"],
                            "cited_values": {"Q-GEN-VOL20": 99.9},
                        }
                    ],
                },
            },
            headers=hdr,
        ).json()
        bad_data = json.loads(bad_prov["result"]["content"][0]["text"])
        assert bad_data["provenance_passed"] is False
        assert len(bad_data["issues"]) >= 1

        # 3. Provenance verification passes with real metric value
        good_claims = [
            {
                "text": f"AAPL 20日年化波动率为 {vol20}%",
                "evidence_refs": ["Q-GEN-VOL20"],
                "cited_values": {"Q-GEN-VOL20": vol20},
            }
        ]
        good_prov = _rpc(
            client,
            "tools/call",
            {
                "name": "risk_verify_provenance",
                "arguments": {
                    "symbol": "AAPL",
                    "asset_class": "STOCK",
                    "horizon_tag": "ALLOCATION",
                    "as_of_date": "2026-02-20",
                    "claims": good_claims,
                },
            },
            headers=hdr,
        ).json()
        good_data = json.loads(good_prov["result"]["content"][0]["text"])
        assert good_data["provenance_passed"] is True

        # 4. Save verified risk card -> persists to SQLite AND exports Markdown to feeds/reports + obsidian_cards_dir
        save_res = _rpc(
            client,
            "tools/call",
            {
                "name": "risk_save_card",
                "arguments": {
                    "symbol": "AAPL",
                    "asset_class": "STOCK",
                    "horizon_tag": "ALLOCATION",
                    "as_of_date": "2026-02-20",
                    "ai_rating": "MEDIUM_YELLOW",
                    "executive_summary": "Qoder CN 综合研判：AAPL 波动受控，可小仓分批关注。",
                    "claims": good_claims,
                    "specialist_notes": [{"role": "美股个股专家", "summary": "均线与暗盘正常"}],
                    "debate_summary": "多方看现金流缓冲，空方提示估值约束。",
                },
            },
            headers=hdr,
        ).json()
        saved = json.loads(save_res["result"]["content"][0]["text"])
        card_id = saved["card_id"]
        assert saved["provenance_passed"] is True
        assert saved["markdown_path"].endswith(".md")
        md_files = list(obs_dir.glob(f"*{card_id}*.md"))
        assert len(md_files) == 1
        assert "Qoder CN 综合研判" in md_files[0].read_text(encoding="utf-8")

        # 5. Submit founder decision via MCP -> SHA-256 audit sealed & Markdown updated
        dec_res = _rpc(
            client,
            "tools/call",
            {
                "name": "risk_submit_decision",
                "arguments": {
                    "card_id": card_id,
                    "decision": "APPROVE",
                    "notes": "创始人确认小仓试探",
                },
            },
            headers=hdr,
        ).json()
        sealed = json.loads(dec_res["result"]["content"][0]["text"])
        assert sealed["status"] == "ARCHIVED"
        assert sealed["sha256_hash"]
        updated_md = md_files[0].read_text(encoding="utf-8")
        assert "APPROVE" in updated_md and sealed["sha256_hash"] in updated_md
    finally:
        fastapi_app.dependency_overrides.clear()


def test_mcp_stdio_handler_processes_jsonrpc_line(tmp_path, monkeypatch):
    from app.risk_company.mcp.server import handle_jsonrpc_request

    feeds = tmp_path / "feeds"
    ensure_seed_samples(feeds)
    db_path = tmp_path / "stdio.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(settings, "user_feeds_dir", str(feeds))
    runner = RiskWorkflowRunner(SessionLocal, feeds, LLMRouter(provider="none"))

    with SessionLocal() as db:
        resp = handle_jsonrpc_request(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "risk_get_briefing", "arguments": {}}},
            db=db,
            runner=runner,
        )
    assert resp["id"] == 7
    assert "counts" in json.loads(resp["result"]["content"][0]["text"])


@respx.mock
def test_mcp_8524_role_slice_pm_regime_and_watchlist_radar(tmp_path, monkeypatch):
    from app.risk_company.data_providers.adapters.multi_resonance import clear_resonance_cache

    fastapi_app, client, _, _, _ = _setup_mcp_client(tmp_path, monkeypatch)
    monkeypatch.setattr(settings, "mcp_allow_lan_no_auth", True)
    monkeypatch.setattr(settings, "enable_multi_resonance_adapter", True)
    monkeypatch.setattr(settings, "multi_resonance_base_url", "http://127.0.0.1:8524")
    clear_resonance_cache()

    respx.get("http://127.0.0.1:8524/api/dashboard/scores").mock(
        return_value=httpx.Response(
            200,
            json={
                "timestamp": "2026-02-20T12:00:00Z",
                "resonance": {"total_score": 2.4, "alert_level": "MODERATE"},
                "dimensions": {
                    "gex": {"gex_calibrated": -1.25e9, "put_wall_level": 580.0, "call_wall_level": 610.0},
                    "vix": {"vix_spot": 21.5, "state": "CONTANGO"},
                    "darkpool": {"dix_value": 46.2, "state": "ACCUMULATION"},
                    "crypto": {"funding_rate": 0.01},
                    "cross_asset": {"gold_beta": 0.35},
                },
            },
        )
    )
    respx.get("http://127.0.0.1:8524/api/gex/SPY/latest").mock(
        return_value=httpx.Response(200, json={"symbol": "SPY", "gex_calibrated": -1.25e9, "put_wall_level": 580.0})
    )

    try:
        # 1. LAN no-auth works when mcp_allow_lan_no_auth=True; darkpool slice excludes gex/crypto noise
        dp_res = _rpc(client, "tools/call", {"name": "risk_get_8524_slice", "arguments": {"scope": "darkpool"}}).json()
        dp_data = json.loads(dp_res["result"]["content"][0]["text"])
        assert dp_data["ok"] is True
        assert list(dp_data["dimensions"].keys()) == ["darkpool"]

        # 2. options_gex slice returns gex+vix+symbol_gex without darkpool/crypto
        opt_res = _rpc(
            client,
            "tools/call",
            {"name": "risk_get_8524_slice", "arguments": {"scope": "options_gex", "symbol": "SPY"}},
        ).json()
        opt_data = json.loads(opt_res["result"]["content"][0]["text"])
        assert set(opt_data["dimensions"].keys()) == {"gex", "vix"}
        assert opt_data["symbol_gex"]["put_wall_level"] == 580.0

        # 3. Watchlist add + light radar + PM regime diagnostics
        add_res = _rpc(
            client,
            "tools/call",
            {"name": "risk_manage_watchlist", "arguments": {"action": "add", "symbol": "GLD", "asset_class": "PM_ETF"}},
        ).json()
        assert json.loads(add_res["result"]["content"][0]["text"])["status"] == "added"

        radar_res = _rpc(
            client,
            "tools/call",
            {"name": "risk_run_light_radar", "arguments": {"symbols": ["GLD"], "as_of_date": "2026-02-20"}},
        ).json()
        radar_data = json.loads(radar_res["result"]["content"][0]["text"])
        assert radar_data["scanned"] == 1
        assert radar_data["results"][0]["symbol"] == "GLD"

        pm_res = _rpc(
            client,
            "tools/call",
            {"name": "risk_pm_regime_diagnostics", "arguments": {"symbol": "GLD", "as_of_date": "2026-02-20"}},
        ).json()
        pm_data = json.loads(pm_res["result"]["content"][0]["text"])
        assert pm_data["doc_id"] == "tool:pm_regime_diagnostics:GLD"
    finally:
        clear_resonance_cache()
        fastapi_app.dependency_overrides.clear()
