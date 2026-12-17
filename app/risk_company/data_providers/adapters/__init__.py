"""Pluggable ExternalFeedAdapter registry and built-in adapters (Multi-Resonance 8524 & FRED Macro)."""
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.adapters.fred_macro import FredMacroAdapter
from app.risk_company.data_providers.adapters.multi_resonance import MultiResonanceAdapter

__all__ = [
    "ADAPTER_REGISTRY",
    "ExternalFeedAdapter",
    "MultiResonanceAdapter",
    "FredMacroAdapter",
]
