"""MCP 2025-03-26 JSON-RPC 2.0 protocol core + FastAPI Streamable HTTP endpoint (/mcp)."""
from __future__ import annotations

import hmac
import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.database import get_db
from app.risk_company.export_markdown import render_risk_card_markdown
from app.risk_company.mcp.tools import TOOL_DEFINITIONS, dispatch_tool_call
from app.risk_company.models import ReviewAudit, RiskCard
from app.risk_company.skills.loader import SKILL_LOADER

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {
    "name": "solo-ai-risk-desk",
    "version": "6.0.0",
}

mcp_router = APIRouter()


def _rpc_result(req_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str, data: Any = None) -> Dict[str, Any]:
    err: Dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _list_resources(db: Session) -> List[Dict[str, Any]]:
    resources: List[Dict[str, Any]] = []
    SKILL_LOADER.reload()
    for pb in SKILL_LOADER.list_playbooks():
        resources.append(
            {
                "uri": f"risk://playbooks/{pb.skill_id}",
                "name": pb.name,
                "description": f"风控投研 Playbook ({pb.skill_id})",
                "mimeType": "text/markdown",
            }
        )

    recent_cards = (
        db.query(RiskCard)
        .order_by(RiskCard.created_at.desc())
        .limit(20)
        .all()
    )
    for card in recent_cards:
        resources.append(
            {
                "uri": f"risk://cards/{card.card_id}",
                "name": f"{card.symbol} {card.ai_rating} ({card.card_id})",
                "description": f"体检卡 {card.card_id} ({card.status})",
                "mimeType": "text/markdown",
            }
        )
    return resources


def _read_resource(uri: str, db: Session) -> Dict[str, Any]:
    if uri.startswith("risk://playbooks/"):
        skill_id = uri[len("risk://playbooks/") :].strip()
        SKILL_LOADER.reload()
        for pb in SKILL_LOADER.list_playbooks():
            if pb.skill_id == skill_id:
                return {
                    "contents": [
                        {
                            "uri": uri,
                            "mimeType": "text/markdown",
                            "text": pb.rendered_snippet,
                        }
                    ]
                }
        raise FileNotFoundError(f"Playbook not found: {skill_id}")

    if uri.startswith("risk://cards/"):
        card_id = uri[len("risk://cards/") :].strip()
        card = db.query(RiskCard).filter_by(card_id=card_id).first()
        if card is None:
            raise FileNotFoundError(f"RiskCard not found: {card_id}")
        audit = db.query(ReviewAudit).filter_by(card_id=card.card_id).order_by(ReviewAudit.id.desc()).first()
        return {
            "contents": [
                {
                    "uri": uri,
                    "mimeType": "text/markdown",
                    "text": render_risk_card_markdown(card, audit=audit),
                }
            ]
        }

    raise FileNotFoundError(f"Unsupported resource URI: {uri}")


def handle_jsonrpc_request(
    req_obj: Dict[str, Any],
    db: Session,
    runner: Any = None,
) -> Optional[Dict[str, Any]]:
    """Process a single MCP JSON-RPC 2.0 request object (returns None for notifications)."""
    if not isinstance(req_obj, dict) or req_obj.get("jsonrpc") != "2.0":
        return _rpc_error(None, -32600, "Invalid Request: expected JSON-RPC 2.0 object")

    req_id = req_obj.get("id")
    method = str(req_obj.get("method") or "")
    params = req_obj.get("params") or {}

    # Notifications have no id and require no JSON-RPC response payload
    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        client_ver = str(params.get("protocolVersion") or MCP_PROTOCOL_VERSION)
        return _rpc_result(
            req_id,
            {
                "protocolVersion": client_ver if client_ver else MCP_PROTOCOL_VERSION,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": SERVER_INFO,
                "instructions": (
                    "Solo AI Risk Desk v6.0 确定性风控内核 MCP 服务。"
                    "先调用 risk_compute_quant 获取精准量化基准，严禁凭空编造数字；"
                    "落盘前必须通过 risk_verify_provenance 溯源质检。"
                ),
            },
        )

    if method == "ping":
        return _rpc_result(req_id, {})

    if method == "tools/list":
        return _rpc_result(req_id, {"tools": TOOL_DEFINITIONS})

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        try:
            data = dispatch_tool_call(tool_name, tool_args, db=db, runner=runner)
            return _rpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(data, ensure_ascii=False, default=str),
                        }
                    ],
                    "isError": False,
                },
            )
        except KeyError as exc:
            return _rpc_error(req_id, -32601, str(exc))
        except Exception as exc:
            logger.warning("MCP tool '%s' execution error: %s", tool_name, exc)
            return _rpc_result(
                req_id,
                {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"error": str(exc), "tool": tool_name}, ensure_ascii=False),
                        }
                    ],
                    "isError": True,
                },
            )

    if method == "resources/list":
        return _rpc_result(req_id, {"resources": _list_resources(db)})

    if method == "resources/read":
        uri = str(params.get("uri") or "")
        try:
            return _rpc_result(req_id, _read_resource(uri, db))
        except FileNotFoundError as exc:
            return _rpc_error(req_id, -32002, str(exc))

    return _rpc_error(req_id, -32601, f"Method not found: {method}")


def _verify_mcp_auth(request: Request) -> None:
    """Enforce Bearer / X-Ingest-Token auth unless LAN no-auth toggle is explicitly enabled."""
    if getattr(settings, "mcp_allow_lan_no_auth", False) or getattr(settings, "dev_allow_no_auth", False):
        return

    expected = (getattr(settings, "ingest_token", "") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=401,
            detail="MCP auth required: configure INGEST_TOKEN or set MCP_ALLOW_LAN_NO_AUTH=true",
        )

    provided = ""
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        provided = auth_header[7:].strip()
    if not provided:
        provided = request.headers.get("x-ingest-token", "").strip()

    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=401, detail="Invalid or missing MCP Bearer / X-Ingest-Token")


@mcp_router.get("/mcp")
def mcp_info(request: Request):
    """Health & discovery info for Streamable HTTP MCP clients."""
    _verify_mcp_auth(request)
    return {
        "name": SERVER_INFO["name"],
        "version": SERVER_INFO["version"],
        "protocolVersion": MCP_PROTOCOL_VERSION,
        "transport": "streamable-http",
        "tools_count": len(TOOL_DEFINITIONS),
    }


@mcp_router.post("/mcp")
def mcp_endpoint(
    request: Request,
    payload: Any = Body(...),
    db: Session = Depends(get_db),
):
    """Streamable HTTP JSON-RPC 2.0 endpoint for Qoder CN & MCP clients."""
    _verify_mcp_auth(request)
    runner = getattr(request.app.state, "risk_runner", None)

    if isinstance(payload, list):
        responses = []
        for item in payload:
            res = handle_jsonrpc_request(item, db=db, runner=runner)
            if res is not None:
                responses.append(res)
        if not responses:
            return Response(status_code=202)
        return responses

    res = handle_jsonrpc_request(payload, db=db, runner=runner)
    if res is None:
        return Response(status_code=202)
    return res
