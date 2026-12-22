"""Pluggable ExternalFeedAdapter registry and built-in adapters (8524, FRED, PM Intel, Google Trends, Daily Macro Brief, Capital News, NQ Gamma, Intraday Sentinel, WorldMonitor, MiroFish)."""
from app.risk_company.data_providers.adapters.base import ADAPTER_REGISTRY, ExternalFeedAdapter
from app.risk_company.data_providers.adapters.capital_market_news import CapitalMarketNewsAdapter
from app.risk_company.data_providers.adapters.daily_macro_brief import DailyMacroBriefAdapter
from app.risk_company.data_providers.adapters.fred_macro import FredMacroAdapter
from app.risk_company.data_providers.adapters.google_trends import GoogleTrendsFinanceAdapter
from app.risk_company.data_providers.adapters.intraday_sentinel import IntradaySentinelAdapter
from app.risk_company.data_providers.adapters.mirofish import MiroFishAdapter
from app.risk_company.data_providers.adapters.multi_resonance import MultiResonanceAdapter
from app.risk_company.data_providers.adapters.nq_gamma_brief import NqGammaBriefAdapter
from app.risk_company.data_providers.adapters.pm_intel_feeds import PmIntelFeedsAdapter
from app.risk_company.data_providers.adapters.us_macro_calendar import UsMacroCalendarAdapter
from app.risk_company.data_providers.adapters.worldmonitor import WorldMonitorAdapter

__all__ = [
    "ADAPTER_REGISTRY",
    "ExternalFeedAdapter",
    "MultiResonanceAdapter",
    "FredMacroAdapter",
    "PmIntelFeedsAdapter",
    "GoogleTrendsFinanceAdapter",
    "DailyMacroBriefAdapter",
    "CapitalMarketNewsAdapter",
    "NqGammaBriefAdapter",
    "IntradaySentinelAdapter",
    "UsMacroCalendarAdapter",
    "WorldMonitorAdapter",
    "MiroFishAdapter",
]
