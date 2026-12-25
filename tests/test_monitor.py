from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.monitor import RiskMonitor
from storage.db import Database, Position


# ------------------------------------------------------------------ #
# Fixtures                                                            #
# ------------------------------------------------------------------ #

@pytest.fixture
def open_position(db) -> Position:
    pos = Position(
        symbol="BTC/USDT:USDT",
        direction="short_perp_long_spot",
        entry_timestamp=datetime.utcnow(),
        spot_entry_price=60000.0,
        perp_entry_price=60030.0,
        entry_basis_pct=0.05,
        quantity=0.5,
        usdt_deployed=30_000.0,
        status="open",
    )
    return db.insert_position(pos)


# maint/balance * 100 must be >= 20% to avoid any alert in monitor checks
_HEALTHY_BALANCE = {"info": {"totalMaintMargin": "3000", "totalMarginBalance": "10000"}}


def _make_monitor(db, config, perp_mock=None, spot_mock=None, executor_mock=None):
    # Only apply defaults to freshly created mocks; never overwrite caller-provided mocks.
    spot_provided = spot_mock is not None
    perp_provided = perp_mock is not None

    spot = spot_mock or MagicMock()
    perp = perp_mock or MagicMock()
    alerter = MagicMock()
    alerter.risk_event = AsyncMock()
    basis = MagicMock()
    basis.record_basis = MagicMock()
    basis.detect_basis_anomaly = MagicMock(return_value=None)
    executor = executor_mock or MagicMock()
    executor.close_delta_neutral = AsyncMock(return_value=True)

    if not spot_provided:
        spot.ping = AsyncMock(return_value=True)
        spot.fetch_ticker = AsyncMock(return_value={"last": 60000.0})
    if not perp_provided:
        perp.ping = AsyncMock(return_value=True)
        perp.fetch_ticker = AsyncMock(return_value={"last": 60030.0})
        perp.fetch_balance = AsyncMock(return_value=_HEALTHY_BALANCE)
        perp.fetch_funding_rate = AsyncMock(return_value={"fundingRate": 0.0003})

    return RiskMonitor(
        spot=spot,
        perp=perp,
        db=db,
        executor=executor,
        alerter=alerter,
        basis_analyzer=basis,
        config=config,
    )


# ------------------------------------------------------------------ #
# Funding rate exit trigger                                           #
# ------------------------------------------------------------------ #

@pytest.mark.asyncio
async def test_exit_triggered_when_funding_below_threshold(db, config, open_position):
    """When funding falls below EXIT_FUNDING_THRESHOLD_PCT, position should be closed."""
    config.EXIT_FUNDING_THRESHOLD_PCT = 5.0

    # Rate producing ~1% annual — well below 5%
    low_rate = 0.000030  # 0.003% per 8h → ~0.033% per day → ~1% annual
    perp = MagicMock()
    perp.ping = AsyncMock(return_value=True)
    perp.fetch_funding_rate = AsyncMock(return_value={"fundingRate": low_rate})
    perp.fetch_ticker = AsyncMock(return_value={"last": 60030.0})
    perp.fetch_balance = AsyncMock(return_value=_HEALTHY_BALANCE)

    spot = MagicMock()
    spot.ping = AsyncMock(return_value=True)
    spot.fetch_ticker = AsyncMock(return_value={"last": 60000.0})

    executor = MagicMock()
    executor.close_delta_neutral = AsyncMock(return_value=True)

    monitor = _make_monitor(db, config, perp_mock=perp, spot_mock=spot, executor_mock=executor)
    await monitor.run_checks()

    executor.close_delta_neutral.assert_called_once()
    call_reason = executor.close_delta_neutral.call_args[0][1]
    assert "funding_below_threshold" in call_reason


@pytest.mark.asyncio
async def test_exit_triggered_on_funding_sign_flip(db, config, open_position):
    """Negative funding when direction is short_perp_long_spot should trigger exit."""
    perp = MagicMock()
    perp.ping = AsyncMock(return_value=True)
    perp.fetch_funding_rate = AsyncMock(return_value={"fundingRate": -0.0003})
    perp.fetch_ticker = AsyncMock(return_value={"last": 60030.0})
    perp.fetch_balance = AsyncMock(return_value=_HEALTHY_BALANCE)
    spot = MagicMock()
    spot.ping = AsyncMock(return_value=True)
    spot.fetch_ticker = AsyncMock(return_value={"last": 60000.0})
    executor = MagicMock()
    executor.close_delta_neutral = AsyncMock(return_value=True)

    monitor = _make_monitor(db, config, perp_mock=perp, spot_mock=spot, executor_mock=executor)
    await monitor.run_checks()

    executor.close_delta_neutral.assert_called_once()
    call_reason = executor.close_delta_neutral.call_args[0][1]
    assert "sign_flipped" in call_reason


# ------------------------------------------------------------------ #
# Basis anomaly detection                                             #
# ------------------------------------------------------------------ #

@pytest.mark.asyncio
async def test_exit_triggered_on_critical_basis(db, config, open_position):
    """Critical basis anomaly should trigger position close."""
    from analytics.basis import BasisAlert

    critical_alert = BasisAlert(
        symbol="BTC/USDT:USDT",
        current_basis_pct=0.8,
        threshold_pct=0.5,
        severity="critical",
        recommended_action="close_position",
    )

    basis = MagicMock()
    basis.record_basis = MagicMock()
    basis.detect_basis_anomaly = MagicMock(return_value=critical_alert)

    spot = MagicMock()
    spot.ping = AsyncMock(return_value=True)
    spot.fetch_ticker = AsyncMock(return_value={"last": 60000.0})
    perp = MagicMock()
    perp.ping = AsyncMock(return_value=True)
    perp.fetch_funding_rate = AsyncMock(return_value={"fundingRate": 0.0003})
    perp.fetch_ticker = AsyncMock(return_value={"last": 60030.0})
    perp.fetch_balance = AsyncMock(return_value=_HEALTHY_BALANCE)
    executor = MagicMock()
    executor.close_delta_neutral = AsyncMock(return_value=True)
    alerter = MagicMock()
    alerter.risk_event = AsyncMock()

    monitor = RiskMonitor(
        spot=spot,
        perp=perp,
        db=db,
        executor=executor,
        alerter=alerter,
        basis_analyzer=basis,
        config=config,
    )
    await monitor.run_checks()

    executor.close_delta_neutral.assert_called_once()
    call_reason = executor.close_delta_neutral.call_args[0][1]
    assert "basis_deviation" in call_reason


# ------------------------------------------------------------------ #
# Margin call detection                                               #
# ------------------------------------------------------------------ #

@pytest.mark.asyncio
async def test_emergency_exit_on_low_margin(db, config, open_position):
    """Margin ratio below 10% should trigger emergency exit of all positions."""
    # 5% margin ratio → emergency
    perp = MagicMock()
    perp.ping = AsyncMock(return_value=True)
    perp.fetch_funding_rate = AsyncMock(return_value={"fundingRate": 0.0003})
    perp.fetch_ticker = AsyncMock(return_value={"last": 60030.0})
    perp.fetch_balance = AsyncMock(
        return_value={"info": {"totalMaintMargin": "500", "totalMarginBalance": "10000"}}
        # ratio = 500/10000 = 5% < 10% → emergency
    )
    spot = MagicMock()
    spot.ping = AsyncMock(return_value=True)
    spot.fetch_ticker = AsyncMock(return_value={"last": 60000.0})
    executor = MagicMock()
    executor.close_delta_neutral = AsyncMock(return_value=True)

    monitor = _make_monitor(db, config, perp_mock=perp, spot_mock=spot, executor_mock=executor)
    await monitor.run_checks()

    executor.close_delta_neutral.assert_called_once_with(
        open_position.id, "margin_emergency"
    )


@pytest.mark.asyncio
async def test_margin_warning_no_exit(db, config, open_position):
    """Margin ratio between 10-20% should alert but not close position."""
    perp = MagicMock()
    perp.ping = AsyncMock(return_value=True)
    perp.fetch_funding_rate = AsyncMock(return_value={"fundingRate": 0.0003})
    perp.fetch_ticker = AsyncMock(return_value={"last": 60030.0})
    perp.fetch_balance = AsyncMock(
        return_value={"info": {"totalMaintMargin": "1500", "totalMarginBalance": "10000"}}
        # ratio = 1500/10000 = 15% → warning (between 10-20%)
    )
    spot = MagicMock()
    spot.ping = AsyncMock(return_value=True)
    spot.fetch_ticker = AsyncMock(return_value={"last": 60000.0})
    executor = MagicMock()
    executor.close_delta_neutral = AsyncMock(return_value=True)

    monitor = _make_monitor(db, config, perp_mock=perp, spot_mock=spot, executor_mock=executor)
    await monitor.run_checks()

    # Position should NOT be closed — only a warning alert
    executor.close_delta_neutral.assert_not_called()


# ------------------------------------------------------------------ #
# Exchange health check                                               #
# ------------------------------------------------------------------ #

@pytest.mark.asyncio
async def test_halts_checks_on_exchange_failure(db, config, open_position):
    """If spot connector is unreachable, per-position checks should not run."""
    spot = MagicMock()
    spot.ping = AsyncMock(return_value=False)  # spot down
    perp = MagicMock()
    perp.ping = AsyncMock(return_value=True)
    executor = MagicMock()
    executor.close_delta_neutral = AsyncMock()

    monitor = _make_monitor(db, config, spot_mock=spot, perp_mock=perp, executor_mock=executor)
    await monitor.run_checks()

    # No positions should be touched when exchange is down
    executor.close_delta_neutral.assert_not_called()
