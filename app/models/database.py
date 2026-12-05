"""
Database configuration and session management.
"""
from pathlib import Path
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from typing import Generator

from app.core.config import settings

# Create database engine with SQLite optimizations
connect_args = {}
if settings.database_url.startswith("sqlite"):
    # Ensure parent folder exists when a file path is provided
    raw_path = settings.database_url.replace("sqlite:///", "", 1)
    if raw_path and raw_path != ":memory:":
        Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    connect_args = {
        "check_same_thread": False,
        "timeout": 20
    }

engine = create_engine(
    settings.database_url,
    connect_args=connect_args,
    pool_pre_ping=True,
    pool_recycle=300,
    echo=False
)

if settings.database_url.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

# Create SessionLocal class
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create Base class for models
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    """Dependency to get database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _ensure_sqlite_schema_columns() -> None:
    """Idempotently add newly introduced columns on existing SQLite tables (NAS safe hot-migration)."""
    if not settings.database_url.startswith("sqlite"):
        return
    migrations = {
        "watchlist_items": {
            "is_holding": "BOOLEAN NOT NULL DEFAULT 0",
            "target_weight": "FLOAT",
        },
        "review_audits": {
            "override_reason_code": "VARCHAR(64)",
            "invalidation_plan": "TEXT",
            "position_size_pct": "FLOAT",
        },
        "weekly_backtests": {
            "yellow_realized_rate": "FLOAT",
            "override_stats_by_reason": "TEXT",
        },
    }
    with engine.begin() as conn:
        for table_name, cols in migrations.items():
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()}
            if not existing:
                continue
            for col_name, col_def in cols.items():
                if col_name not in existing:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}"))


def create_tables():
    """Create all database tables (legacy + Solo AI Risk Desk) and apply incremental SQLite columns."""
    import app.models.models  # noqa: F401
    import app.risk_company.models  # noqa: F401
    Base.metadata.create_all(bind=engine)
    _ensure_sqlite_schema_columns()


def drop_tables():
    """Drop all database tables."""
    Base.metadata.drop_all(bind=engine)
