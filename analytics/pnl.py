from __future__ import annotations

import csv
from datetime import datetime, date
from pathlib import Path

import pandas as pd
from loguru import logger
from pydantic import BaseModel

from storage.db import Database, Position


class PnLReport(BaseModel):
    position_id: int
    symbol: str
    funding_collected_usdt: float
    entry_fees_usdt: float
    unrealized_basis_pnl: float
    total_net_pnl: float
    duration_hours: float | None
    annualized_return_pct: float | None


class DailySummary(BaseModel):
    date: date
    active_positions: int
    capital_deployed_usdt: float
    funding_collected_usdt: float
    total_fees_usdt: float
    net_pnl_usdt: float
    daily_return_pct: float
    annualized_pct: float
    best_symbol: str | None
    worst_symbol: str | None


class PnLEngine:
    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------ #
    # Per-position P&L                                                     #
    # ------------------------------------------------------------------ #

    def calculate_position_pnl(
        self,
        position_id: int,
        current_spot_price: float | None = None,
        current_perp_price: float | None = None,
    ) -> PnLReport:
        pos = self._db.get_position(position_id)
        if pos is None:
            raise ValueError(f"Position {position_id} not found")

        funding_logs = self._db.get_funding_logs(position_id)
        funding_collected = sum(f.payment_usdt for f in funding_logs)

        trades = self._db.get_trade_logs(pos.symbol)
        entry_fees = sum(t.fee_usdt for t in trades)

        unrealized_basis_pnl = 0.0
        if current_spot_price and current_perp_price:
            current_basis_pct = (
                (current_perp_price - current_spot_price) / current_spot_price * 100
            )
            basis_change = current_basis_pct - pos.entry_basis_pct
            # Long spot / short perp: basis widening hurts (pay more to close perp)
            # Negative basis_change means perp converged toward spot → gain for short perp
            unrealized_basis_pnl = -basis_change / 100 * pos.usdt_deployed

        total_net = funding_collected - entry_fees + unrealized_basis_pnl

        duration_hours: float | None = None
        annualized_return: float | None = None
        open_since = pos.entry_timestamp
        if open_since:
            now = pos.exit_timestamp or datetime.utcnow()
            duration_hours = max((now - open_since).total_seconds() / 3600, 1e-6)
            if pos.usdt_deployed > 0:
                annualized_return = (
                    total_net / pos.usdt_deployed / duration_hours * 8760 * 100
                )

        return PnLReport(
            position_id=position_id,
            symbol=pos.symbol,
            funding_collected_usdt=funding_collected,
            entry_fees_usdt=entry_fees,
            unrealized_basis_pnl=unrealized_basis_pnl,
            total_net_pnl=total_net,
            duration_hours=duration_hours,
            annualized_return_pct=annualized_return,
        )

    # ------------------------------------------------------------------ #
    # Daily summary                                                        #
    # ------------------------------------------------------------------ #

    def daily_summary(self) -> DailySummary:
        today = date.today()
        open_positions = self._db.get_open_positions()

        capital_deployed = sum(p.usdt_deployed for p in open_positions)
        active_count = len(open_positions)

        position_pnls: dict[str, float] = {}
        total_funding = 0.0
        total_fees = 0.0

        for pos in open_positions:
            report = self.calculate_position_pnl(pos.id)  # type: ignore[arg-type]
            position_pnls[pos.symbol] = report.total_net_pnl
            total_funding += report.funding_collected_usdt
            total_fees += report.entry_fees_usdt

        net_pnl = total_funding - total_fees
        daily_return_pct = (
            net_pnl / capital_deployed * 100 if capital_deployed > 0 else 0.0
        )
        annualized_pct = daily_return_pct * 365

        best = max(position_pnls, key=position_pnls.get, default=None)  # type: ignore[arg-type]
        worst = min(position_pnls, key=position_pnls.get, default=None)  # type: ignore[arg-type]

        return DailySummary(
            date=today,
            active_positions=active_count,
            capital_deployed_usdt=capital_deployed,
            funding_collected_usdt=total_funding,
            total_fees_usdt=total_fees,
            net_pnl_usdt=net_pnl,
            daily_return_pct=daily_return_pct,
            annualized_pct=annualized_pct,
            best_symbol=best,
            worst_symbol=worst,
        )

    # ------------------------------------------------------------------ #
    # Export                                                               #
    # ------------------------------------------------------------------ #

    def export_to_csv(self, filepath: str | Path) -> None:
        filepath = Path(filepath)
        positions = self._db.get_open_positions()
        rows = []
        for pos in positions:
            report = self.calculate_position_pnl(pos.id)  # type: ignore[arg-type]
            rows.append(
                {
                    "position_id": report.position_id,
                    "symbol": report.symbol,
                    "funding_collected_usdt": report.funding_collected_usdt,
                    "entry_fees_usdt": report.entry_fees_usdt,
                    "unrealized_basis_pnl": report.unrealized_basis_pnl,
                    "total_net_pnl": report.total_net_pnl,
                    "duration_hours": report.duration_hours,
                    "annualized_return_pct": report.annualized_return_pct,
                }
            )
        if not rows:
            logger.info("No positions to export")
            return
        df = pd.DataFrame(rows)
        df.to_csv(filepath, index=False)
        logger.info("P&L exported to {path}", path=filepath)
