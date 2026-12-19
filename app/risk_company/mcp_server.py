"""Local stdio MCP Server entrypoint (`python -m app.risk_company.mcp_server`).

Reads newline-delimited JSON-RPC 2.0 messages from stdin and writes JSON-RPC responses to stdout.
All diagnostics are sent strictly to stderr so stdout remains a clean MCP protocol stream.
"""
from __future__ import annotations

import json
import logging
import sys

from app.core.config import settings
from app.models.database import SessionLocal, create_tables
from app.risk_company.llm.router import LLMRouter
from app.risk_company.mcp.server import handle_jsonrpc_request
from app.risk_company.orchestrator.runner import RiskWorkflowRunner


def main() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.WARNING,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    create_tables()
    runner = RiskWorkflowRunner(
        session_factory=SessionLocal,
        feeds_dir=settings.user_feeds_dir,
        router=LLMRouter(provider="none"),
    )

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            err = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            sys.stdout.write(json.dumps(err, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue

        with SessionLocal() as db:
            resp = handle_jsonrpc_request(req, db=db, runner=runner)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False, default=str) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
