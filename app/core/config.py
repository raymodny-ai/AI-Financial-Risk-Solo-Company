"""
Application configuration settings.
"""
import os
from typing import List, Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # Database
    database_url: str = "sqlite:///./risk_desk.db"
    redis_url: str = "redis://localhost:6379"  # Optional, legacy only

    # Solo AI Risk Desk paths & NAS persistence
    user_feeds_dir: str = "./data/user_feeds"
    backups_dir: str = "./data/backups"
    logs_dir: str = "./data/logs"

    # Online market data auto-fetch (Yahoo Finance v8 primary + Stooq fallback)
    # Disabled by default in code so offline unit tests stay isolated; enable via .env on NAS/prod.
    enable_auto_market_fetch: bool = False
    market_fetch_timeout_seconds: float = 12.0
    market_fetch_range: str = "2y"
    market_fetch_cooldown_seconds: int = 900

    # External Data Source Adapters (Multi-Resonance 8524 + FRED Public Macro + WorldMonitor + MiroFish)
    enable_multi_resonance_adapter: bool = False
    multi_resonance_base_url: str = "http://192.168.1.190:8524"
    multi_resonance_timeout_seconds: float = 4.0
    multi_resonance_cache_ttl_seconds: int = 60
    enable_fred_macro_adapter: bool = True
    fred_extra_series: str = ""

    enable_worldmonitor_adapter: bool = False
    worldmonitor_base_url: str = "http://127.0.0.1:3010"
    worldmonitor_api_key: str = ""
    worldmonitor_timeout_seconds: float = 4.0
    worldmonitor_cache_ttl_seconds: int = 300

    enable_mirofish_adapter: bool = False
    mirofish_base_url: str = "http://127.0.0.1:5001"
    mirofish_timeout_seconds: float = 15.0

    # v6.0 Dual-Mode MCP Server & Markdown/Obsidian Risk Card Archive
    mcp_allow_lan_no_auth: bool = False
    obsidian_cards_dir: str = ""

    # Founder Secretary IM Push Webhooks (WeCom / DingTalk / Feishu)
    wecom_webhook_url: str = ""
    dingtalk_webhook_url: str = ""
    dingtalk_webhook_secret: str = ""
    feishu_app_id: str = ""
    feishu_app_secret: str = ""
    feishu_receive_id: str = ""
    feishu_receive_id_type: str = "chat_id"

    # Single-user security (for 24h NAS deployment)
    desk_password: str = ""
    ingest_token: str = ""
    dev_allow_no_auth: bool = False
    allowed_origins: str = "http://localhost:8080,http://127.0.0.1:8080,http://localhost:5173"
    allowed_hosts: str = "localhost,127.0.0.1,testserver"
    secure_cookies: bool = False
    enable_legacy_routes: bool = False

    # LLM tiered routing (open-ai compatible / gemini / none for offline fallback)
    llm_provider: str = "none"
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    gemini_api_key: str = ""
    fast_model: str = "gpt-4o-mini"
    reasoning_model: str = "gpt-4o"
    max_concurrent_deep_dives: int = 2
    llm_timeout_seconds: float = 35.0

    # Scheduler & runtime (US Eastern / XNYS)
    scheduler_timezone: str = "America/New_York"
    enable_scheduler: bool = True
    radar_cron_hour: int = 18
    radar_cron_minute: int = 0
    weekly_deep_cron_hour: int = 9
    weekly_backtest_cron_hour: int = 18
    backup_cron_hour: int = 3

    # API Keys (legacy optional)
    newsapi_key: str = ""
    finnhub_api_key: str = ""
    yahoo_finance_api_key: str = ""

    # Application
    secret_key: str = "solo-risk-desk-change-me-in-production"
    debug: bool = False
    log_level: str = "INFO"

    # Celery (optional - legacy)
    celery_broker_url: str = "redis://localhost:6379/0"
    celery_result_backend: str = "redis://localhost:6379/0"

    # Models (legacy)
    finbert_model_name: str = "ProsusAI/finbert"
    max_sequence_length: int = 512
    batch_size: int = 16

    # Sentiment Analysis (legacy)
    vader_weight: float = 0.3
    textblob_weight: float = 0.2
    finbert_weight: float = 0.5

    # Time Parameters (legacy)
    short_term_days: int = 7
    medium_term_days: int = 30
    long_term_days: int = 90
    decay_factor: float = 0.95

    # API
    api_host: str = "0.0.0.0"
    api_port: int = 8080
    api_version: str = "v1"

    # Dashboard (legacy)
    dashboard_host: str = "0.0.0.0"
    dashboard_port: int = 8501

    # Rate Limiting
    rate_limit_per_minute: int = 100

    # Data Collection (legacy)
    news_collection_interval_minutes: int = 60
    max_news_per_collection: int = 1000

    # News Categories
    news_categories: List[str] = [
        "macro_policy",
        "geopolitical",
        "economic_data",
        "market_sentiment",
        "central_bank"
    ]

    # Time Horizons
    time_horizons: List[str] = ["short", "medium", "long"]

    # Model Types
    model_types: List[str] = ["lstm", "xgboost", "ensemble"]

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=False,
        extra="ignore",
    )

    @property
    def allowed_origins_list(self) -> List[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    @property
    def allowed_hosts_list(self) -> List[str]:
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]


# Global settings instance
settings = Settings()
