from __future__ import annotations

from datetime import datetime

import pytest

from analytics.basis import BasisAnalyzer, BasisAlert
from storage.db import BasisLog


# ------------------------------------------------------------------ #
# Calculation accuracy                                                #
# ------------------------------------------------------------------ #

def test_calculate_basis():
    assert BasisAnalyzer.calculate_basis(100.0, 100.5) == pytest.approx(0.5)
    assert BasisAnalyzer.calculate_basis(100.0, 99.5) == pytest.approx(-0.5)


def test_calculate_basis_pct():
    pct = BasisAnalyzer.calculate_basis_pct(100.0, 100.5)
    assert pct == pytest.approx(0.5)


def test_calculate_basis_pct_negative():
    pct = BasisAnalyzer.calculate_basis_pct(100.0, 99.8)
    assert pct == pytest.approx(-0.2)


def test_calculate_basis_pct_zero_spot():
    pct = BasisAnalyzer.calculate_basis_pct(0.0, 100.0)
    assert pct == 0.0


def test_basis_pct_large_values():
    # 60,000 spot, 60,300 perp → 0.5%
    pct = BasisAnalyzer.calculate_basis_pct(60_000, 60_300)
    assert pct == pytest.approx(0.5)


# ------------------------------------------------------------------ #
# Threshold checks                                                    #
# ------------------------------------------------------------------ #

def test_is_basis_acceptable_within_threshold(db, config):
    config.MAX_BASIS_DEVIATION_PCT = 0.5
    analyzer = BasisAnalyzer(db, config)
    assert analyzer.is_basis_acceptable(0.3) is True
    assert analyzer.is_basis_acceptable(-0.3) is True
    assert analyzer.is_basis_acceptable(0.5) is True


def test_is_basis_acceptable_exceeds_threshold(db, config):
    config.MAX_BASIS_DEVIATION_PCT = 0.5
    analyzer = BasisAnalyzer(db, config)
    assert analyzer.is_basis_acceptable(0.51) is False
    assert analyzer.is_basis_acceptable(-0.51) is False


# ------------------------------------------------------------------ #
# Anomaly detection                                                   #
# ------------------------------------------------------------------ #

def test_detect_no_anomaly_when_within_threshold(db, config):
    config.MAX_BASIS_DEVIATION_PCT = 0.5
    analyzer = BasisAnalyzer(db, config)
    # Insert a reading within threshold
    entry = BasisLog(
        symbol="BTC/USDT:USDT",
        timestamp=datetime.utcnow(),
        spot_price=60_000.0,
        perp_price=60_150.0,  # 0.25% basis — within 0.5% threshold
        basis_pct=0.25,
    )
    with db.session() as s:
        s.add(entry)
        s.commit()

    alert = analyzer.detect_basis_anomaly("BTC/USDT:USDT")
    assert alert is None


def test_detect_warning_anomaly(db, config):
    config.MAX_BASIS_DEVIATION_PCT = 0.5
    analyzer = BasisAnalyzer(db, config)
    # 78% of threshold → above 75% warning level
    entry = BasisLog(
        symbol="ETH/USDT:USDT",
        timestamp=datetime.utcnow(),
        spot_price=3_000.0,
        perp_price=3_011.7,  # ~0.39% → above 0.375 (75% of 0.5)
        basis_pct=0.39,
    )
    with db.session() as s:
        s.add(entry)
        s.commit()

    alert = analyzer.detect_basis_anomaly("ETH/USDT:USDT")
    assert alert is not None
    assert alert.severity == "warning"
    assert alert.recommended_action == "monitor_closely"


def test_detect_critical_anomaly(db, config):
    config.MAX_BASIS_DEVIATION_PCT = 0.5
    analyzer = BasisAnalyzer(db, config)
    # Basis exceeds threshold
    entry = BasisLog(
        symbol="SOL/USDT:USDT",
        timestamp=datetime.utcnow(),
        spot_price=150.0,
        perp_price=150.9,  # 0.6% — above 0.5% threshold
        basis_pct=0.6,
    )
    with db.session() as s:
        s.add(entry)
        s.commit()

    alert = analyzer.detect_basis_anomaly("SOL/USDT:USDT")
    assert alert is not None
    assert alert.severity == "critical"
    assert alert.recommended_action == "close_position"
    assert alert.current_basis_pct == pytest.approx(0.6)


def test_detect_negative_critical_anomaly(db, config):
    config.MAX_BASIS_DEVIATION_PCT = 0.5
    analyzer = BasisAnalyzer(db, config)
    entry = BasisLog(
        symbol="BNB/USDT:USDT",
        timestamp=datetime.utcnow(),
        spot_price=300.0,
        perp_price=298.2,  # -0.6%
        basis_pct=-0.6,
    )
    with db.session() as s:
        s.add(entry)
        s.commit()

    alert = analyzer.detect_basis_anomaly("BNB/USDT:USDT")
    assert alert is not None
    assert alert.severity == "critical"


def test_no_anomaly_when_no_history(db, config):
    config.MAX_BASIS_DEVIATION_PCT = 0.5
    analyzer = BasisAnalyzer(db, config)
    alert = analyzer.detect_basis_anomaly("NONEXISTENT/USDT:USDT")
    assert alert is None
