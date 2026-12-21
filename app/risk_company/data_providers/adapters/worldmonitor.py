"""ExternalFeedAdapter for self-hosted WorldMonitor (:3010) geopolitical, chokepoint & commodity intelligence."""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter

logger = logging.getLogger(__name__)

# Curated verified-live local WorldMonitor MCP tools (avoids exposing cloud-only Pro stubs)
WORLDMONITOR_FOCUS_TOOLS: Dict[str, Tuple[Tuple[str, Dict[str, Any]], ...]] = {
    "geopolitics": (
        ("get_chokepoint_status", {}),
        ("get_military_posture", {}),
        ("get_alert_digest", {}),
    ),
    "commodities": (
        ("get_market_data", {}),
        ("get_chokepoint_status", {}),
    ),
    "macro": (
        ("get_world_brief", {}),
        ("get_chokepoint_status", {}),
        ("get_alert_digest", {}),
    ),
    "all": (
        ("get_chokepoint_status", {}),
        ("get_military_posture", {}),
        ("get_alert_digest", {}),
        ("get_market_data", {}),
    ),
}

_WM_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}


def clear_worldmonitor_cache() -> None:
    """Reset in-memory TTL cache (used in tests and manual force-refresh)."""
    _WM_CACHE.clear()


def _truncate_text(raw: str, limit: int = 1200) -> str:
    s = (raw or "").strip()
    if len(s) <= limit:
        return s
    return s[: limit - 1] + "…"


class WorldMonitorAdapter(ExternalFeedAdapter):
    """Read-only adapter querying local WorldMonitor (/api/mcp with X-WorldMonitor-Key) with TTL cache & graceful fallback."""

    adapter_id = "worldmonitor_intel"
    display_name = "WorldMonitor 全球地缘与大宗情报 (:3010)"
    description = (
        "对接本地自托管 WorldMonitor 原生 MCP 接口，按需抓取咽喉航运风险、战区军力态势、"
        "全球大宗期货（金/银/铜/油）与实时告警摘要，带 5 分钟缓存与离线优雅降级。"
    )
    category = "geopolitics"

    def __init__(self) -> None:
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def base_url(self) -> str:
        return str(getattr(settings, "worldmonitor_base_url", "http://127.0.0.1:3010") or "http://127.0.0.1:3010").rstrip("/")

    @property
    def api_key(self) -> str:
        return str(getattr(settings, "worldmonitor_api_key", "") or "").strip()

    @property
    def timeout_seconds(self) -> float:
        return float(getattr(settings, "worldmonitor_timeout_seconds", 4.0) or 4.0)

    @property
    def cache_ttl_seconds(self) -> int:
        return int(getattr(settings, "worldmonitor_cache_ttl_seconds", 300) or 300)

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_worldmonitor_adapter", False))

    def _headers(self) -> Dict[str, str]:
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.api_key:
            hdrs["X-WorldMonitor-Key"] = self.api_key
        return hdrs

    def _call_mcp_tool(self, client: httpx.Client, tool_name: str, arguments: Dict[str, Any]) -> Tuple[bool, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        resp = client.post(f"{self.base_url}/api/mcp", json=payload, headers=self._headers())
        if resp.status_code != 200:
            return False, f"HTTP {resp.status_code}: {_truncate_text(resp.text, 160)}"
        try:
            body = resp.json()
        except Exception:
            # Handle Streamable-HTTP SSE responses (`data: {...}`) gracefully
            body = None
            for line in (resp.text or "").splitlines():
                if line.startswith("data:"):
                    try:
                        body = json.loads(line[5:].strip())
                        break
                    except Exception:
                        continue
            if body is None:
                return False, f"non-JSON response: {_truncate_text(resp.text, 160)}"
        if isinstance(body, dict) and body.get("error"):
            err = body["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            return False, str(msg)
        result = body.get("result") if isinstance(body, dict) else body
        if isinstance(result, dict) and isinstance(result.get("content"), list):
            texts = [c.get("text", "") for c in result["content"] if isinstance(c, dict) and c.get("text")]
            joined = "\n".join(texts).strip()
            try:
                parsed = json.loads(joined)
                return True, parsed
            except Exception:
                return True, _truncate_text(joined, 1200)
        return True, result

    def fetch_brief(self, focus: str = "all", force: bool = False) -> Dict[str, Any]:
        """Fetch compact, role-scoped WorldMonitor digest with TTL cache and graceful offline degradation."""
        clean_focus = str(focus or "all").strip().lower()
        if clean_focus not in WORLDMONITOR_FOCUS_TOOLS:
            raise ValueError(f"Unsupported WorldMonitor focus '{clean_focus}'. Choose from {list(WORLDMONITOR_FOCUS_TOOLS.keys())}")

        if not self.is_enabled():
            return {
                "ok": False,
                "enabled": False,
                "status": "disabled",
                "focus": clean_focus,
                "message": "WorldMonitor 适配器当前未启用（可通过 ENABLE_WORLDMONITOR_ADAPTER=true 开启）。",
            }

        now_mono = time.monotonic()
        cache_key = f"{self.base_url}|{clean_focus}"
        if not force and cache_key in _WM_CACHE:
            ts_cached, cached_val = _WM_CACHE[cache_key]
            if now_mono - ts_cached <= self.cache_ttl_seconds:
                return dict(cached_val, cached=True)

        tool_specs = WORLDMONITOR_FOCUS_TOOLS[clean_focus]
        sections: Dict[str, Any] = {}
        errors: Dict[str, str] = {}

        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                for tool_name, tool_args in tool_specs:
                    try:
                        ok, data = self._call_mcp_tool(client, tool_name, tool_args)
                        if ok:
                            if isinstance(data, (dict, list)):
                                dumped = json.dumps(data, ensure_ascii=False)
                                sections[tool_name] = data if len(dumped) <= 1400 else _truncate_text(dumped, 1400)
                            else:
                                sections[tool_name] = _truncate_text(str(data), 1400)
                        else:
                            errors[tool_name] = str(data)
                    except Exception as exc:
                        errors[tool_name] = str(exc)
        except Exception as exc:
            self._last_sync_ok = False
            self._last_sync_ts = datetime.now(timezone.utc).isoformat()
            self._last_error = str(exc)
            return {
                "ok": False,
                "enabled": True,
                "status": "offline",
                "focus": clean_focus,
                "error": f"WorldMonitor 不可达: {exc}",
            }

        ok_any = len(sections) > 0
        self._last_sync_ok = ok_any
        self._last_sync_ts = datetime.now(timezone.utc).isoformat()
        self._last_error = "; ".join(f"{k}:{v}" for k, v in errors.items())

        result: Dict[str, Any] = {
            "ok": ok_any,
            "enabled": True,
            "status": "online" if ok_any else "degraded",
            "focus": clean_focus,
            "fetched_at": self._last_sync_ts,
            "cached": False,
            "sections": sections,
            "errors": errors,
        }
        if ok_any:
            _WM_CACHE[cache_key] = (now_mono, result)
        return result

    def sync_now(self) -> Dict[str, Any]:
        return self.fetch_brief(focus="all", force=True)

    def status_summary(self) -> Dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "endpoint": f"{self.base_url}/api/mcp",
            "has_api_key": bool(self.api_key),
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


WORLDMONITOR_ADAPTER = ADAPTER_REGISTRY.register(WorldMonitorAdapter())
