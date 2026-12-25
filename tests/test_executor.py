from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.executor import PositionExecutor, _format_duration
from core.scanner import OpportunityModel
from config import Config
from storage.db import Database


# ------------------------------------------------------------------ #
# Fixtures                                                            #
# ------------------------------------------------------------------ #

@pytest.fixture
def opportunity():
    return OpportunityModel(
        symbol_spot="BTC/USDT",
        symbol_perp="BTC/USDT:USDT",
        current_rate_8h=0.0003,
        current_annual_pct=32.85,
        mean_annual_30d=30.0,
        std_annual_30d=5.0,
        negative_rate_pct_30d=2.0,
        consistency_score=6.0,
        direction="short_perp_long_spot",
        scan_timestamp=datetime.utcnow(),
    )


def _make_executor(db, config, paper_trade=True):
    spot = MagicMock()
    perp = MagicMock()
    alerter = MagicMock()
    alerter.position_opened = AsyncMock()
    alerter.position_closed = AsyncMock()
    alerter.risk_event = AsyncMock()
    basis = MagicMock()
    basis.calculate_basis_pct = MagicMock(return_value=0.05)
    basis.record_basis = MagicMock()

    # Spot connector
    spot.fetch_ticker = AsyncMock(return_value={"last": 60000.0})
    spot.fetch_balance = AsyncMock(
        return_value={"free": {"USDT": 100_000}, "total": {"USDT": 100_000}}
    )
    spot.create_market_order = AsyncMock(
        return_value={
            "id": "spot_order_1",
            "average": 60000.0,
            "filled": 0.5,
            "fee": {"cost": 12.0, "currency": "USDT"},
        }
    )

    # Perp connector
    perp.fetch_ticker = AsyncMock(return_value={"last": 60030.0})
    perp.fetch_funding_rate = AsyncMock(return_value={"fundingRate": 0.0003})
    perp.fetch_position = AsyncMock(return_value={"symbol": "BTC/USDT:USDT", "contracts": -0.5})
    perp.set_isolated_margin = AsyncMock()
    perp.set_leverage = AsyncMock()
    perp.create_market_order = AsyncMock(
        return_value={
            "id": "perp_order_1",
            "average": 60030.0,
            "filled": 0.5,
            "fee": {"cost": 12.0, "currency": "USDT"},
        }
    )

    executor = PositionExecutor(
        spot=spot,
        perp=perp,
        db=db,
        alerter=alerter,
        basis_analyzer=basis,
        config=config,
        paper_trade=paper_trade,
    )
    executor._spot = spot
    executor._perp = perp
    executor._alerter = alerter
    executor._basis = basis
    return executor


# ------------------------------------------------------------------ #
# Paper trade mode                                                    #
# ------------------------------------------------------------------ #

@pytest.mark.asyncio
async def test_paper_trade_no_real_orders(db, config, opportunity):
    """Paper trade must not call create_market_order on exchange connectors."""
    executor = _make_executor(db, config, paper_trade=True)
    await executor.open_delta_neutral(opportunity, usdt_amount=10_000)
    # Real order methods must NOT have been called
    executor._spot.create_market_order.assert_not_called()
    executor._perp.create_market_order.assert_not_called()


@pytest.mark.asyncio
async def test_paper_trade_records_position(db, config, opportunity):
    """Paper trade should still record position to DB."""
    executor = _make_executor(db, config, paper_trade=True)
    pos = await executor.open_delta_neutral(opportunity, usdt_amount=10_000)
    assert pos is not None
    open_positions = db.get_open_positions()
    assert len(open_positions) == 1
    assert open_positions[0].symbol == "BTC/USDT:USDT"


# ------------------------------------------------------------------ #
# Rollback logic                                                      #
# ------------------------------------------------------------------ #

@pytest.mark.asyncio
async def test_rollback_when_perp_leg_fails(db, config, opportunity):
    """When perp order fails, spot must be rolled back and no position is persisted."""
    executor = _make_executor(db, config, paper_trade=False)

    # Spot succeeds, perp fails
    executor._spot.create_market_order = AsyncMock(
        return_value={
            "id": "spot_order_1",
            "average": 60000.0,
            "filled": 0.5,
            "fee": {"cost": 12.0, "currency": "USDT"},
        }
    )
    executor._perp.create_market_order = AsyncMock(side_effect=Exception("perp_fail"))

    rollback_called = False
    original_rollback = executor._rollback_spot

    async def mock_rollback(symbol, side, qty, price):
        nonlocal rollback_called
        rollback_called = True

    executor._rollback_spot = mock_rollback

    pos = await executor.open_delta_neutral(opportunity, usdt_amount=10_000)

    assert pos is None, "Position should not be created when perp fails"
    assert rollback_called, "Rollback should have been called"
    assert db.get_open_positions() == [], "No position should be in DB"


# ------------------------------------------------------------------ #
# Position size calculation                                           #
# ------------------------------------------------------------------ #

def test_quantity_calculation_respects_step_size(config):
    executor = _make_executor(
        MagicMock(get_open_positions=MagicMock(return_value=[])),
        config,
    )
    qty = executor._calculate_quantity("BTC/USDT", usdt_amount=10_000, price=60_000)
    # 10000/60000 = 0.166666...
    # Should be floored to 6 decimal places
    assert qty == pytest.approx(0.166666, rel=1e-4)
    assert qty <= 10_000 / 60_000  # must not exceed funded amount


def test_quantity_zero_price(config):
    executor = _make_executor(
        MagicMock(get_open_positions=MagicMock(return_value=[])),
        config,
    )
    qty = executor._calculate_quantity("BTC/USDT", usdt_amount=10_000, price=0)
    assert qty == 0.0


def test_quantity_large_position(config):
    executor = _make_executor(
        MagicMock(get_open_positions=MagicMock(return_value=[])),
        config,
    )
    # $50k / $1 (low price coin) = 50,000 units
    qty = executor._calculate_quantity("DOGE/USDT", usdt_amount=50_000, price=1.0)
    assert qty == pytest.approx(50_000, rel=1e-4)


# ------------------------------------------------------------------ #
# Duplicate position guard                                            #
# ------------------------------------------------------------------ #

@pytest.mark.asyncio
async def test_no_duplicate_position(db, config, opportunity):
    """Opening a second position in the same symbol should be blocked."""
    executor = _make_executor(db, config, paper_trade=True)
    pos1 = await executor.open_delta_neutral(opportunity, 10_000)
    assert pos1 is not None
    pos2 = await executor.open_delta_neutral(opportunity, 10_000)
    assert pos2 is None
    assert len(db.get_open_positions()) == 1


# ------------------------------------------------------------------ #
# Duration formatting                                                 #
# ------------------------------------------------------------------ #

def test_format_duration_minutes():
    from datetime import timedelta
    start = datetime(2024, 1, 1, 12, 0, 0)
    end = datetime(2024, 1, 1, 12, 45, 0)
    assert _format_duration(start, end) == "45m"


def test_format_duration_hours():
    start = datetime(2024, 1, 1, 12, 0, 0)
    end = datetime(2024, 1, 1, 14, 30, 0)
    assert _format_duration(start, end) == "2h 30m"


def test_format_duration_days():
    start = datetime(2024, 1, 1, 0, 0, 0)
    end = datetime(2024, 1, 3, 6, 0, 0)
    assert _format_duration(start, end) == "2d 6h 0m"
