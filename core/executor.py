from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from loguru import logger

from analytics.basis import BasisAnalyzer
from alerts.telegram import TelegramAlerter
from config import Config
from connectors.binance_perp import BinancePerpConnector
from connectors.binance_spot import BinanceSpotConnector
from core.scanner import OpportunityModel
from storage.db import Database, Position, TradeLog


class PositionExecutor:
    def __init__(
        self,
        spot: BinanceSpotConnector,
        perp: BinancePerpConnector,
        db: Database,
        alerter: TelegramAlerter,
        basis_analyzer: BasisAnalyzer,
        config: Config,
        paper_trade: bool = True,
    ) -> None:
        self._spot = spot
        self._perp = perp
        self._db = db
        self._alerter = alerter
        self._basis = basis_analyzer
        self._config = config
        self._paper_trade = paper_trade

        if paper_trade:
            logger.warning("PositionExecutor running in PAPER TRADE mode — no real orders")

    # ------------------------------------------------------------------ #
    # Open                                                                 #
    # ------------------------------------------------------------------ #

    async def open_delta_neutral(
        self, opportunity: OpportunityModel, usdt_amount: float
    ) -> Position | None:
        symbol_spot = opportunity.symbol_spot
        symbol_perp = opportunity.symbol_perp

        logger.info(
            "Opening delta-neutral: {perp} | ${amt:.0f} | {dir}",
            perp=symbol_perp,
            amt=usdt_amount,
            dir=opportunity.direction,
        )

        # --- Pre-flight checks ---
        if not await self._preflight(opportunity, usdt_amount):
            return None

        # --- Fetch current prices ---
        spot_ticker = await self._spot.fetch_ticker(symbol_spot)
        perp_ticker = await self._perp.fetch_ticker(symbol_perp)
        spot_price = float(spot_ticker["last"])
        perp_price = float(perp_ticker["last"])

        # --- Calculate quantity respecting lot size ---
        quantity = self._calculate_quantity(symbol_spot, usdt_amount, spot_price)
        if quantity <= 0:
            logger.error("Quantity calculation failed for {s}", s=symbol_spot)
            return None

        # --- Set isolated margin and leverage on perp ---
        if not self._paper_trade:
            await self._perp.set_isolated_margin(symbol_perp)
            await self._perp.set_leverage(symbol_perp, self._config.DEFAULT_LEVERAGE)

        # --- Determine sides ---
        if opportunity.direction == "short_perp_long_spot":
            spot_side = "buy"
            perp_side = "sell"
        else:
            spot_side = "sell"
            perp_side = "buy"

        # --- Execute SPOT leg first ---
        spot_order = await self._execute_order(
            connector=self._spot,
            exchange_type="spot",
            symbol=symbol_spot,
            side=spot_side,
            quantity=quantity,
            price=spot_price,
        )
        if spot_order is None:
            logger.error("Spot leg failed for {s} — no position opened", s=symbol_spot)
            return None

        # --- Execute PERP leg immediately ---
        perp_order = await self._execute_order(
            connector=self._perp,
            exchange_type="perp",
            symbol=symbol_perp,
            side=perp_side,
            quantity=quantity,
            price=perp_price,
        )
        if perp_order is None:
            logger.error(
                "Perp leg failed for {s} — rolling back spot leg", s=symbol_perp
            )
            await self._rollback_spot(symbol_spot, spot_side, quantity, spot_price)
            return None

        # --- Derive fill prices ---
        actual_spot_price = float(spot_order.get("average") or spot_price)
        actual_perp_price = float(perp_order.get("average") or perp_price)
        entry_basis_pct = self._basis.calculate_basis_pct(
            actual_spot_price, actual_perp_price
        )

        # --- Persist position ---
        position = Position(
            symbol=symbol_perp,
            direction=opportunity.direction,
            entry_timestamp=datetime.utcnow(),
            spot_entry_price=actual_spot_price,
            perp_entry_price=actual_perp_price,
            entry_basis_pct=entry_basis_pct,
            quantity=quantity,
            usdt_deployed=usdt_amount,
            status="open",
        )
        position = self._db.insert_position(position)

        self._log_trade(spot_order, symbol_spot, spot_side, "spot", quantity)
        self._log_trade(perp_order, symbol_perp, perp_side, "perp", quantity)

        await self._alerter.position_opened(
            symbol=symbol_perp,
            direction=opportunity.direction,
            usdt_amount=usdt_amount,
            annual_pct=opportunity.current_annual_pct,
            basis_pct=entry_basis_pct,
        )
        return position

    # ------------------------------------------------------------------ #
    # Close                                                                #
    # ------------------------------------------------------------------ #

    async def close_delta_neutral(self, position_id: int, reason: str) -> bool:
        # Always re-fetch from DB — never rely on in-memory state
        pos = self._db.get_position(position_id)
        if pos is None:
            logger.error("Position {id} not found in DB", id=position_id)
            return False
        if pos.status != "open":
            logger.warning("Position {id} already closed", id=position_id)
            return False

        symbol_perp = pos.symbol
        base = symbol_perp.split("/")[0]
        symbol_spot = f"{base}/USDT"

        # Always re-fetch live position from exchange
        live_perp = await self._perp.fetch_position(symbol_perp)
        live_spot = await self._spot.fetch_position(symbol_spot)

        if live_perp is None and live_spot is None:
            logger.warning(
                "No live positions found for {s} — marking DB closed", s=symbol_perp
            )
            self._db.close_position(position_id, reason, 0.0)
            return True

        perp_qty = abs(float((live_perp or {}).get("contracts", pos.quantity)))
        spot_qty = abs(float((live_spot or {}).get("base_free", pos.quantity)))

        # Fetch current prices for P&L calculation
        perp_ticker = await self._perp.fetch_ticker(symbol_perp)
        spot_ticker = await self._spot.fetch_ticker(symbol_spot)
        current_perp_price = float(perp_ticker["last"])
        current_spot_price = float(spot_ticker["last"])

        # Reverse sides
        if pos.direction == "short_perp_long_spot":
            perp_close_side = "buy"   # close short
            spot_close_side = "sell"  # close long
        else:
            perp_close_side = "sell"  # close long
            spot_close_side = "buy"   # close short

        # Close PERP first (faster execution, more liquid)
        perp_close = await self._execute_order(
            connector=self._perp,
            exchange_type="perp",
            symbol=symbol_perp,
            side=perp_close_side,
            quantity=perp_qty,
            price=current_perp_price,
        )

        spot_close = await self._execute_order(
            connector=self._spot,
            exchange_type="spot",
            symbol=symbol_spot,
            side=spot_close_side,
            quantity=spot_qty,
            price=current_spot_price,
        )

        if perp_close:
            self._log_trade(perp_close, symbol_perp, perp_close_side, "perp", perp_qty)
        if spot_close:
            self._log_trade(spot_close, symbol_spot, spot_close_side, "spot", spot_qty)

        # --- Realized P&L ---
        from analytics.pnl import PnLEngine
        pnl_engine = PnLEngine(self._db)
        report = pnl_engine.calculate_position_pnl(
            position_id, current_spot_price, current_perp_price
        )

        self._db.close_position(position_id, reason, report.total_net_pnl)

        entry_dt = pos.entry_timestamp
        exit_dt = datetime.utcnow()
        duration_str = _format_duration(entry_dt, exit_dt)

        await self._alerter.position_closed(
            symbol=symbol_perp,
            reason=reason,
            duration=duration_str,
            funding_collected=report.funding_collected_usdt,
            fees_paid=report.entry_fees_usdt,
            basis_pnl=report.unrealized_basis_pnl,
            net_pnl=report.total_net_pnl,
        )
        return True

    # ------------------------------------------------------------------ #
    # Internal helpers                                                     #
    # ------------------------------------------------------------------ #

    async def _preflight(
        self, opportunity: OpportunityModel, usdt_amount: float
    ) -> bool:
        # Check for existing position
        open_positions = self._db.get_open_positions()
        existing = [p for p in open_positions if p.symbol == opportunity.symbol_perp]
        if existing:
            logger.info(
                "Already have position in {s} — skipping", s=opportunity.symbol_perp
            )
            return False

        # Re-fetch funding rate to confirm still above threshold
        try:
            fr_data = await self._perp.fetch_funding_rate(opportunity.symbol_perp)
            live_rate = float(fr_data.get("fundingRate", 0) or 0)
            live_annual = abs(live_rate) * 3 * 365 * 100
            if live_annual < self._config.MIN_ANNUAL_FUNDING_PCT:
                logger.info(
                    "Funding for {s} dropped to {r:.1f}% annual — skipping",
                    s=opportunity.symbol_perp,
                    r=live_annual,
                )
                return False
        except Exception as exc:
            logger.warning("Funding re-fetch failed: {e}", e=exc)
            return False

        # Balance check
        try:
            spot_bal = await self._spot.fetch_balance()
            usdt_free = float(spot_bal.get("free", {}).get("USDT", 0))
            if usdt_free < usdt_amount:
                logger.warning(
                    "Insufficient spot balance: {b:.0f} < {n:.0f}", b=usdt_free, n=usdt_amount
                )
                return False
        except Exception as exc:
            logger.warning("Balance check failed: {e}", e=exc)
            return False

        return True

    def _calculate_quantity(
        self, symbol: str, usdt_amount: float, price: float
    ) -> float:
        if price <= 0:
            return 0.0
        raw_qty = usdt_amount / price
        # Use precision of 6 decimal places as a safe default
        step_size = 1e-6
        quantity = math.floor(raw_qty / step_size) * step_size
        return round(quantity, 6)

    async def _execute_order(
        self,
        connector: Any,
        exchange_type: str,
        symbol: str,
        side: str,
        quantity: float,
        price: float,
    ) -> dict | None:
        if self._paper_trade:
            logger.info(
                "[PAPER] {etype} {side} {qty} {symbol} @ ~{price:.4f}",
                etype=exchange_type,
                side=side,
                qty=quantity,
                symbol=symbol,
                price=price,
            )
            return {
                "id": f"paper_{exchange_type}_{symbol}_{side}",
                "average": price,
                "filled": quantity,
                "fee": {"cost": quantity * price * 0.0004, "currency": "USDT"},
            }

        try:
            if self._config.ORDER_TYPE == "market":
                return await connector.create_market_order(symbol, side, quantity)
            else:
                limit_price = (
                    price * (1 + self._config.SLIPPAGE_TOLERANCE_PCT / 100)
                    if side == "buy"
                    else price * (1 - self._config.SLIPPAGE_TOLERANCE_PCT / 100)
                )
                return await connector.create_limit_order(
                    symbol, side, quantity, limit_price
                )
        except Exception as exc:
            logger.error(
                "{etype} order failed {symbol} {side}: {e}",
                etype=exchange_type,
                symbol=symbol,
                side=side,
                e=exc,
            )
            return None

    async def _rollback_spot(
        self, symbol: str, entry_side: str, quantity: float, price: float
    ) -> None:
        rollback_side = "sell" if entry_side == "buy" else "buy"
        logger.warning(
            "Rolling back spot: {side} {qty} {symbol}", side=rollback_side, qty=quantity, symbol=symbol
        )
        try:
            await self._execute_order(
                connector=self._spot,
                exchange_type="spot",
                symbol=symbol,
                side=rollback_side,
                quantity=quantity,
                price=price,
            )
        except Exception as exc:
            logger.critical(
                "ROLLBACK FAILED for {symbol}: {e} — MANUAL INTERVENTION REQUIRED",
                symbol=symbol,
                e=exc,
            )

    def _log_trade(
        self,
        order: dict,
        symbol: str,
        side: str,
        exchange_type: str,
        quantity: float,
    ) -> None:
        fee = order.get("fee") or {}
        fee_usdt = float(fee.get("cost", 0) or 0)
        fill_price = float(order.get("average") or order.get("price") or 0)
        trade = TradeLog(
            timestamp=datetime.utcnow(),
            symbol=symbol,
            side=side,
            exchange_type=exchange_type,
            quantity=quantity,
            price=fill_price,
            fee_usdt=fee_usdt,
            order_id=str(order.get("id", "")),
        )
        self._db.insert_trade_log(trade)


def _format_duration(start: datetime, end: datetime) -> str:
    delta = end - start
    total_minutes = int(delta.total_seconds() / 60)
    hours, minutes = divmod(total_minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"
