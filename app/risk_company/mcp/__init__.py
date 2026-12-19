"""Dual-mode Model Context Protocol (MCP) server for Solo AI Risk Desk v6.0.

Supports both:
1. Streamable HTTP JSON-RPC 2.0 mounted at POST /mcp on the existing FastAPI server (port 8080).
2. Local stdio transport via `python -m app.risk_company.mcp_server`.
"""
from app.risk_company.mcp.server import handle_jsonrpc_request, mcp_router

__all__ = ["handle_jsonrpc_request", "mcp_router"]
