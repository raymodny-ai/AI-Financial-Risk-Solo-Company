"""Tests for UserFeedDataProvider, XNYS freshness checks, HTTP feed ingest, and seed data."""
from datetime import date

from app.risk_company.data_providers.schemas import AssetClass, IngestFeedRequest
from app.risk_company.data_providers.provider import UserFeedDataProvider, check_freshness
from app.risk_company.data_providers.seed_data import ensure_seed_samples


def test_seed_samples_and_load_bundle(tmp_path):
    seeded = ensure_seed_samples(tmp_path)
    assert {"GLD", "SLV", "UGL", "SPY", "AAPL", "REDFLAG", "HPREM"}.issubset(set(seeded))

    provider = UserFeedDataProvider(tmp_path)
    gld = provider.load_bundle("GLD", AssetClass.PM_ETF, as_of_date=date(2026, 12, 2))
    assert len(gld.bars) >= 250
    assert gld.metadata.structure_type == "PHYSICAL"
    assert len(gld.events) >= 1
    assert "DFII10" in gld.reference_series
    assert gld.factors is not None and len(gld.factors) >= 250


def test_freshness_check_xnys_calendar():
    # 2026-12-02 is a Wednesday XNYS trading day
    is_stale, expected = check_freshness(last_bar_date=date(2026, 11, 20), as_of_date=date(2026, 12, 2))
    assert expected == date(2026, 12, 2)
    assert is_stale is True

    is_fresh, expected2 = check_freshness(last_bar_date=date(2026, 12, 2), as_of_date=date(2026, 12, 2))
    assert expected2 == date(2026, 12, 2)
    assert is_fresh is False

    # Weekend check: Sunday 2026-11-29 -> latest completed session is Friday 2026-11-27
    is_stale_wknd, expected_wknd = check_freshness(last_bar_date=date(2026, 11, 27), as_of_date=date(2026, 11, 29))
    assert expected_wknd == date(2026, 11, 27)
    assert is_stale_wknd is False


def test_http_ingest_writes_atomic_files_and_loads_back(tmp_path):
    provider = UserFeedDataProvider(tmp_path)
    req = IngestFeedRequest(
        symbol="NVDA",
        asset_class=AssetClass.STOCK,
        bars=[
            {
                "date": "2026-12-01",
                "open": 130.0,
                "high": 135.0,
                "low": 129.0,
                "close": 134.0,
                "adj_close": 134.0,
                "volume": 50000000,
            }
        ],
        metadata={"name": "NVIDIA Corp", "sector": "Semiconductors"},
        events=[
            {
                "doc_id": "DOC-NVDA-1",
                "date": "2026-12-01",
                "title": "Guidance update",
                "summary": "Strong data center demand",
                "source": "UserFeed",
            }
        ],
    )
    provider.save_ingested_feed(req)
    assert (tmp_path / "bars" / "NVDA.csv").exists()
    assert (tmp_path / "metadata" / "NVDA.json").exists()
    assert (tmp_path / "events" / "NVDA.json").exists()

    loaded = provider.load_bundle("NVDA", AssetClass.STOCK, as_of_date=date(2026, 12, 2))
    assert loaded.metadata.name == "NVIDIA Corp"
    assert len(loaded.bars) == 1
    assert loaded.is_stale is True
    assert loaded.events[0].doc_id == "DOC-NVDA-1"


def test_path_traversal_blocked_in_provider_and_schemas(tmp_path):
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        IngestFeedRequest(symbol="../../etc/passwd", asset_class=AssetClass.STOCK)

    provider = UserFeedDataProvider(tmp_path)
    with pytest.raises(ValueError):
        provider.load_bundle("../outside", AssetClass.STOCK)
