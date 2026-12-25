from __future__ import annotations

from datetime import datetime
from typing import Literal

import pandas as pd
from loguru import logger
from pydantic import BaseModel

from config import Config
from storage.db import BasisLog, Database


class BasisAlert(BaseModel):
    symbol: str
    current_basis_pct: float
    threshold_pct: float
    severity: Literal["warning", "critical"]
    recommended_action: str


class BasisAnalyzer:
    _WARNING_MULTIPLIER = 0.75  # warn at 75% of max threshold

    def __init__(self, db: Database, config: Config) -> None:
        self._db = db
        self._config = config

    # ------------------------------------------------------------------ #
    # Calculation helpers                                                  #
    # ------------------------------------------------------------------ #

    @staticmethod
    def calculate_basis(spot_price: float, perp_price: float) -> float:
        return perp_price - spot_price

    @staticmethod
    def calculate_basis_pct(spot_price: float, perp_price: float) -> float:
        if spot_price == 0:
            return 0.0
        return (perp_price - spot_price) / spot_price * 100

    def is_basis_acceptable(self, basis_pct: float) -> bool:
        return abs(basis_pct) <= self._config.MAX_BASIS_DEVIATION_PCT

    # ------------------------------------------------------------------ #
    # Storage                                                              #
    # ------------------------------------------------------------------ #

    def record_basis(
        self, symbol: str, spot_price: float, perp_price: float
    ) -> None:
        basis_pct = self.calculate_basis_pct(spot_price, perp_price)
        entry = BasisLog(
            symbol=symbol,
            timestamp=datetime.utcnow(),
            spot_price=spot_price,
            perp_price=perp_price,
            basis_pct=basis_pct,
        )
        self._db.insert_basis_log(entry)
        logger.debug(
            "Basis recorded {symbol}: {bp:.4f}%", symbol=symbol, bp=basis_pct
        )

    # ------------------------------------------------------------------ #
    # History & analysis                                                   #
    # ------------------------------------------------------------------ #

    def get_basis_history(self, symbol: str, window: int = 50) -> pd.DataFrame:
        rows = self._db.get_basis_logs(symbol, limit=window)
        if not rows:
            return pd.DataFrame(
                columns=["timestamp", "spot_price", "perp_price", "basis_pct"]
            )
        data = [
            {
                "timestamp": r.timestamp,
                "spot_price": r.spot_price,
                "perp_price": r.perp_price,
                "basis_pct": r.basis_pct,
            }
            for r in rows
        ]
        df = pd.DataFrame(data).sort_values("timestamp").reset_index(drop=True)
        return df

    def detect_basis_anomaly(self, symbol: str) -> BasisAlert | None:
        history = self.get_basis_history(symbol, window=1)
        if history.empty:
            return None

        latest_basis_pct = float(history["basis_pct"].iloc[-1])
        threshold = self._config.MAX_BASIS_DEVIATION_PCT
        warning_threshold = threshold * self._WARNING_MULTIPLIER

        if abs(latest_basis_pct) >= threshold:
            return BasisAlert(
                symbol=symbol,
                current_basis_pct=latest_basis_pct,
                threshold_pct=threshold,
                severity="critical",
                recommended_action="close_position",
            )

        if abs(latest_basis_pct) >= warning_threshold:
            return BasisAlert(
                symbol=symbol,
                current_basis_pct=latest_basis_pct,
                threshold_pct=threshold,
                severity="warning",
                recommended_action="monitor_closely",
            )

        return None
