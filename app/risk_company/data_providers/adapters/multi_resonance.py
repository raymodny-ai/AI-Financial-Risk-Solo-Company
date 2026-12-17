"""ExternalFeedAdapter for local Multi-Resonance Monitor (http://192.168.1.190:8524/)."""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter

logger = logging.getLogger(__name__)

_CACHE_LOCK = threading.Lock()
_SCORES_CACHE: Dict[str, tuple[Dict[str, Any], float]] = {}
_GEX_CACHE: Dict[str, tuple[Dict[str, Any], float]] = {}


def clear_resonance_cache() -> None:
    """Clear in-memory Multi-Resonance TTL cache."""
    with _CACHE_LOCK:
        _SCORES_CACHE.clear()
        _GEX_CACHE.clear()


class MultiResonanceAdapter(ExternalFeedAdapter):
    """Connects to the local Multi-Resonance Monitor (8524) for GEX walls, VIX term structure, DIX darkpool & resonance scores."""

    adapter_id = "multi_resonance_8524"
    display_name = "多源共振监控系统 (8524)"
    description = "局域网实时接入做市商 GEX 期权墙/Flip Zone、VIX 期限结构、暗盘 DIX、Crypto 杠杆清洗与跨资产多源共振总分。"
    category = "microstructure"

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        cache_ttl_seconds: Optional[int] = None,
    ):
        self._override_base_url = base_url
        self._override_timeout = timeout_seconds
        self._override_ttl = cache_ttl_seconds
        self._last_sync_ok: Optional[bool] = None
        self._last_sync_ts: Optional[str] = None
        self._last_error: str = ""

    @property
    def base_url(self) -> str:
        raw = self._override_base_url if self._override_base_url is not None else settings.multi_resonance_base_url
        return str(raw or "").rstrip("/")

    @property
    def timeout_seconds(self) -> float:
        return float(
            self._override_timeout
            if self._override_timeout is not None
            else getattr(settings, "multi_resonance_timeout_seconds", 4.0)
        )

    @property
    def cache_ttl_seconds(self) -> int:
        return int(
            self._override_ttl
            if self._override_ttl is not None
            else getattr(settings, "multi_resonance_cache_ttl_seconds", 60)
        )

    def is_enabled(self) -> bool:
        return bool(getattr(settings, "enable_multi_resonance_adapter", False) and self.base_url)

    def fetch_scores(self, force: bool = False) -> Dict[str, Any]:
        """Fetch /api/dashboard/scores with TTL cache and graceful degradation."""
        url = f"{self.base_url}/api/dashboard/scores"
        now = time.monotonic()
        if not force:
            with _CACHE_LOCK:
                cached = _SCORES_CACHE.get(url)
                if cached and cached[1] > now:
                    return dict(cached[0])
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.get(url)
            if resp.status_code != 200:
                self._last_sync_ok = False
                self._last_error = f"HTTP {resp.status_code}"
                return {"ok": False, "error": self._last_error, "source": self.adapter_id}
            data = resp.json()
            result = {
                "ok": True,
                "source": self.adapter_id,
                "timestamp": data.get("timestamp"),
                "resonance": data.get("resonance") or {},
                "dimensions": data.get("dimensions") or {},
            }
            self._last_sync_ok = True
            self._last_sync_ts = str(data.get("timestamp") or "")
            self._last_error = ""
            with _CACHE_LOCK:
                _SCORES_CACHE[url] = (result, now + max(5, self.cache_ttl_seconds))
            return dict(result)
        except Exception as exc:
            self._last_sync_ok = False
            self._last_error = str(exc)
            logger.warning("Multi-Resonance 8524 fetch_scores failed (%s): %s", url, exc)
            return {"ok": False, "error": str(exc), "source": self.adapter_id}

    def fetch_symbol_gex(self, symbol: str, force: bool = False) -> Dict[str, Any]:
        """Fetch per-symbol GEX snapshot (/api/gex/{symbol}/latest) if tracked by 8524."""
        sym = str(symbol or "").strip().upper()
        if not sym or not self.base_url:
            return {"ok": False, "symbol": sym}
        url = f"{self.base_url}/api/gex/{sym}/latest"
        now = time.monotonic()
        if not force:
            with _CACHE_LOCK:
                cached = _GEX_CACHE.get(url)
                if cached and cached[1] > now:
                    return dict(cached[0])
        try:
            with httpx.Client(timeout=self.timeout_seconds) as client:
                resp = client.get(url)
            if resp.status_code != 200:
                res = {"ok": False, "symbol": sym, "status_code": resp.status_code}
            else:
                res = {"ok": True, "symbol": sym, "data": resp.json()}
            with _CACHE_LOCK:
                _GEX_CACHE[url] = (res, now + max(5, self.cache_ttl_seconds))
            return dict(res)
        except Exception as exc:
            logger.debug("Multi-Resonance 8524 symbol GEX unavailable for %s: %s", sym, exc)
            return {"ok": False, "symbol": sym, "error": str(exc)}

    def sync_now(self) -> Dict[str, Any]:
        return self.fetch_scores(force=True)

    def status_summary(self) -> Dict[str, Any]:
        return {
            "adapter_id": self.adapter_id,
            "display_name": self.display_name,
            "description": self.description,
            "category": self.category,
            "enabled": self.is_enabled(),
            "endpoint": self.base_url,
            "last_sync_ok": self._last_sync_ok,
            "last_sync_ts": self._last_sync_ts,
            "last_error": self._last_error,
        }


MULTI_RESONANCE_ADAPTER = ADAPTER_REGISTRY.register(MultiResonanceAdapter())
