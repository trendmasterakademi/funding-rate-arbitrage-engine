from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.scanner import FundingRateScanner, _annualize_rate, OpportunityModel
from config import Config


# ------------------------------------------------------------------ #
# Annualization math                                                  #
# ------------------------------------------------------------------ #

def test_annualize_rate_positive():
    # 0.01% per 8h → 0.0001 * 3 * 365 * 100 = 10.95%
    result = _annualize_rate(0.0001)
    assert abs(result - 10.95) < 0.01


def test_annualize_rate_negative():
    # Negative rate should also annualize to a positive value (abs)
    result = _annualize_rate(-0.0001)
    assert result > 0
    assert abs(result - 10.95) < 0.01


def test_annualize_rate_zero():
    assert _annualize_rate(0.0) == 0.0


def test_annualize_rate_high():
    # 0.03% per 8h ≈ 32.85% annual
    result = _annualize_rate(0.0003)
    assert abs(result - 32.85) < 0.01


# ------------------------------------------------------------------ #
# Scanner filtering logic                                             #
# ------------------------------------------------------------------ #

@pytest.fixture
def mock_config(config):
    config.MIN_ANNUAL_FUNDING_PCT = 15.0
    config.MIN_LIQUIDITY_USDT = 1_000_000
    return config


def _make_perp_mock(
    markets: dict,
    funding_rates: list[dict],
    ticker_map: dict,
    history_map: dict,
) -> MagicMock:
    perp = MagicMock()
    perp.load_markets = AsyncMock(return_value=markets)
    perp.fetch_all_funding_rates = AsyncMock(return_value=funding_rates)
    perp.fetch_ticker = AsyncMock(side_effect=lambda s: ticker_map.get(s, {"quoteVolume": 0}))
    perp.fetch_funding_history = AsyncMock(
        side_effect=lambda s, limit=90: history_map.get(s, [])
    )
    return perp


def _make_market(symbol: str) -> dict:
    return {"type": "swap", "quote": "USDT", "active": True}


def _make_rate(symbol: str, rate: float) -> dict:
    return {"symbol": symbol, "fundingRate": rate}


def _make_history(rate: float, count: int = 30) -> list[dict]:
    return [{"fundingRate": rate, "timestamp": i * 8 * 3_600_000} for i in range(count)]


@pytest.mark.asyncio
async def test_scan_filters_below_threshold(mock_config):
    """Symbols with annual rate below MIN_ANNUAL_FUNDING_PCT should be excluded."""
    low_rate = 0.0001  # ~10.95% — below 15%
    perp = _make_perp_mock(
        markets={"BTC/USDT:USDT": _make_market("BTC/USDT:USDT")},
        funding_rates=[_make_rate("BTC/USDT:USDT", low_rate)],
        ticker_map={"BTC/USDT:USDT": {"quoteVolume": 5_000_000}},
        history_map={"BTC/USDT:USDT": _make_history(low_rate)},
    )
    scanner = FundingRateScanner(perp, mock_config)
    results = await scanner.scan_all()
    assert results == []


@pytest.mark.asyncio
async def test_scan_filters_illiquid(mock_config):
    """Symbols with volume below MIN_LIQUIDITY_USDT should be excluded."""
    high_rate = 0.0003  # ~32.85% — above 15%
    perp = _make_perp_mock(
        markets={"ETH/USDT:USDT": _make_market("ETH/USDT:USDT")},
        funding_rates=[_make_rate("ETH/USDT:USDT", high_rate)],
        ticker_map={"ETH/USDT:USDT": {"quoteVolume": 500_000}},  # below 1M threshold
        history_map={"ETH/USDT:USDT": _make_history(high_rate)},
    )
    scanner = FundingRateScanner(perp, mock_config)
    results = await scanner.scan_all()
    assert results == []


@pytest.mark.asyncio
async def test_scan_returns_valid_opportunity(mock_config):
    """Valid symbol should appear in results with correct fields."""
    rate = 0.0003  # ~32.85% annual
    symbol = "BTC/USDT:USDT"
    perp = _make_perp_mock(
        markets={symbol: _make_market(symbol)},
        funding_rates=[_make_rate(symbol, rate)],
        ticker_map={symbol: {"quoteVolume": 10_000_000}},
        history_map={symbol: _make_history(rate, count=90)},
    )
    scanner = FundingRateScanner(perp, mock_config)
    results = await scanner.scan_all()
    assert len(results) == 1
    opp = results[0]
    assert opp.symbol_perp == symbol
    assert opp.symbol_spot == "BTC/USDT"
    assert opp.direction == "short_perp_long_spot"
    assert abs(opp.current_annual_pct - 32.85) < 0.1


@pytest.mark.asyncio
async def test_scan_direction_negative_rate(mock_config):
    """Negative funding rate should produce long_perp_short_spot direction."""
    rate = -0.0003
    symbol = "SOL/USDT:USDT"
    perp = _make_perp_mock(
        markets={symbol: _make_market(symbol)},
        funding_rates=[_make_rate(symbol, rate)],
        ticker_map={symbol: {"quoteVolume": 5_000_000}},
        history_map={symbol: _make_history(rate)},
    )
    scanner = FundingRateScanner(perp, mock_config)
    results = await scanner.scan_all()
    assert len(results) == 1
    assert results[0].direction == "long_perp_short_spot"


@pytest.mark.asyncio
async def test_scan_sorted_by_consistency(mock_config):
    """Results should be sorted by consistency_score descending."""
    # Symbol A: stable high rate (high consistency)
    # Symbol B: volatile rate (low consistency)
    stable_history = _make_history(0.0003, count=90)  # constant
    volatile_history = [
        {"fundingRate": 0.0003 if i % 2 == 0 else 0.0001, "timestamp": i * 28_800_000}
        for i in range(90)
    ]
    markets = {
        "BTC/USDT:USDT": _make_market("BTC/USDT:USDT"),
        "ETH/USDT:USDT": _make_market("ETH/USDT:USDT"),
    }
    funding_rates = [
        _make_rate("BTC/USDT:USDT", 0.0003),
        _make_rate("ETH/USDT:USDT", 0.0003),
    ]
    ticker_map = {
        "BTC/USDT:USDT": {"quoteVolume": 10_000_000},
        "ETH/USDT:USDT": {"quoteVolume": 10_000_000},
    }
    history_map = {
        "BTC/USDT:USDT": stable_history,
        "ETH/USDT:USDT": volatile_history,
    }
    perp = _make_perp_mock(markets, funding_rates, ticker_map, history_map)
    scanner = FundingRateScanner(perp, mock_config)
    results = await scanner.scan_all()
    assert len(results) == 2
    # Stable should rank above volatile
    assert results[0].consistency_score >= results[1].consistency_score


# ------------------------------------------------------------------ #
# Consistency score calculation                                       #
# ------------------------------------------------------------------ #

def test_consistency_score_high_stability():
    """Consistent rates → high consistency score."""
    import numpy as np
    rates_8h = [0.0003] * 90
    annual = [abs(r) * 3 * 365 * 100 for r in rates_8h]
    arr = np.array(annual)
    score = float(np.mean(arr) / np.std(arr)) if np.std(arr) > 0 else float("inf")
    # std ≈ 0 → score should be very large or inf
    assert score == float("inf") or score > 1000


def test_consistency_score_volatile():
    """Volatile rates → lower consistency score than stable rates."""
    import numpy as np
    stable = [0.0003] * 90
    volatile = [0.0003 if i % 2 == 0 else 0.0001 for i in range(90)]

    def score(rates):
        annual = np.array([abs(r) * 3 * 365 * 100 for r in rates])
        std = np.std(annual)
        return float(np.mean(annual) / std) if std > 0 else float("inf")

    assert score(stable) > score(volatile)
