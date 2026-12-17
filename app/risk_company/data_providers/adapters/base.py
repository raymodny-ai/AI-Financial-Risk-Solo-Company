"""Base class and global registry for pluggable external market/macro data source adapters."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Dict, List, Optional


class ExternalFeedAdapter(ABC):
    """Standard plugin interface for external HTTP/API/file data sources."""

    adapter_id: str = ""
    display_name: str = ""
    description: str = ""
    category: str = "external"  # microstructure | macro | fundamentals | news

    @abstractmethod
    def is_enabled(self) -> bool:
        """Return whether this adapter is currently enabled."""

    @abstractmethod
    def status_summary(self) -> Dict[str, Any]:
        """Return lightweight metadata, endpoint, and last sync/health status."""

    @abstractmethod
    def sync_now(self) -> Dict[str, Any]:
        """Force an immediate refresh/sync from the external source."""


class AdapterRegistry:
    """In-memory registry for ExternalFeedAdapter instances."""

    def __init__(self) -> None:
        self._adapters: Dict[str, ExternalFeedAdapter] = {}

    def register(self, adapter: ExternalFeedAdapter) -> ExternalFeedAdapter:
        if not adapter.adapter_id:
            raise ValueError("ExternalFeedAdapter 缺少 adapter_id")
        self._adapters[adapter.adapter_id] = adapter
        return adapter

    def get(self, adapter_id: str) -> Optional[ExternalFeedAdapter]:
        return self._adapters.get(adapter_id)

    def list_adapters(self) -> List[ExternalFeedAdapter]:
        return list(self._adapters.values())


ADAPTER_REGISTRY = AdapterRegistry()
