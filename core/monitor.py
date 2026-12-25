from __future__ import annotations

import asyncio
from datetime import datetime

from loguru import logger

from alerts.telegram import TelegramAlerter
from analytics.basis import BasisAnalyzer
from config import Config
from connectors.binance_perp import BinancePerpConnector
from connectors.binance_spot import BinanceSpotConnector
from core.executor import PositionExecutor
from storage.db import Database, RiskEvent


class RiskMonitor:
    # Margin ratios that trigger alerts/emergency action (in %)
    _MARGIN_WARNING_PCT = 20.0
    _MARGIN_EMERGENCY_PCT = 10.0

    def __init__(
        self,
        spot: BinanceSpotConnector,
        perp: BinancePerpConnector,
        db: Database,
        executor: PositionExecutor,
        alerter: TelegramAlerter,
        basis_analyzer: BasisAnalyzer,
        config: Config,
    ) -> None:
        self._spot = spot
        self._perp = perp
        self._db = db
        self._executor = executor
        self._alerter = alerter
        self._basis = basis_analyzer
        self._config = config
        self._halted = False

    @property
    def halted(self) -> bool:
        return self._halted

    async def run_checks(self) -> None:
        if self._halted:
            logger.warning("Monitor halted — skipping checks")
            return

        logger.info("Running risk monitor checks")

        if not await self._exchange_health_check():
            return

        await self._portfolio_drawdown_check()
        if self._halted:
            return

        open_positions = self._db.get_open_positions()
        for pos in open_positions:
            await self._check_position(pos)

    # ------------------------------------------------------------------ #
    # Per-position checks                                                  #
    # ------------------------------------------------------------------ #

    async def _check_position(self, pos) -> None:
        symbol = pos.symbol
        base = symbol.split("/")[0]
        symbol_spot = f"{base}/USDT"

        # 1. Funding rate check
        try:
            fr_data = await self._perp.fetch_funding_rate(symbol)
            rate_8h = float(fr_data.get("fundingRate", 0) or 0)
            annual_pct = abs(rate_8h) * 3 * 365 * 100

            # Sign flip: if we opened short_perp_long_spot expecting positive rate,
            # but rate is now negative — we're paying instead of receiving
            sign_flipped = (
                pos.direction == "short_perp_long_spot" and rate_8h < 0
            ) or (pos.direction == "long_perp_short_spot" and rate_8h > 0)

            if sign_flipped:
                reason = "funding_sign_flipped"
                logger.warning(
                    "Funding sign flipped for {s} — urgent exit", s=symbol
                )
                await self._trigger_exit(pos, reason, "urgent_exit_funding_sign_flip")

            elif annual_pct < self._config.EXIT_FUNDING_THRESHOLD_PCT:
                reason = f"funding_below_threshold ({annual_pct:.1f}% < {self._config.EXIT_FUNDING_THRESHOLD_PCT}%)"
                logger.info(
                    "Funding below exit threshold for {s}: {r:.1f}%", s=symbol, r=annual_pct
                )
                await self._trigger_exit(pos, reason, "exit_low_funding")

        except Exception as exc:
            logger.error("Funding check failed for {s}: {e}", s=symbol, e=exc)

        # 2. Basis check
        try:
            spot_ticker = await self._spot.fetch_ticker(symbol_spot)
            perp_ticker = await self._perp.fetch_ticker(symbol)
            spot_price = float(spot_ticker["last"])
            perp_price = float(perp_ticker["last"])

            self._basis.record_basis(symbol, spot_price, perp_price)
            alert = self._basis.detect_basis_anomaly(symbol)

            if alert and alert.severity == "critical":
                logger.warning(
                    "Critical basis anomaly for {s}: {b:.3f}%", s=symbol, b=alert.current_basis_pct
                )
                await self._trigger_exit(
                    pos,
                    f"basis_deviation ({alert.current_basis_pct:.3f}%)",
                    "exit_basis_anomaly",
                )
            elif alert and alert.severity == "warning":
                logger.warning(
                    "Basis warning for {s}: {b:.3f}%", s=symbol, b=alert.current_basis_pct
                )
                await self._alerter.risk_event(
                    event_type="basis_warning",
                    symbol=symbol,
                    description=f"Basis at {alert.current_basis_pct:.3f}% (threshold: {alert.threshold_pct}%)",
                    action_taken="monitoring",
                )

        except Exception as exc:
            logger.error("Basis check failed for {s}: {e}", s=symbol, e=exc)

        # 3. Margin check
        try:
            balance = await self._perp.fetch_balance()
            margin_info = balance.get("info", {})
            # Binance returns totalMaintMargin and totalMarginBalance
            maint = float(margin_info.get("totalMaintMargin", 0) or 0)
            total_margin = float(margin_info.get("totalMarginBalance", 1) or 1)
            margin_ratio = (maint / total_margin * 100) if total_margin > 0 else 100.0

            if margin_ratio < self._MARGIN_EMERGENCY_PCT:
                logger.critical(
                    "MARGIN EMERGENCY for {s}: ratio {r:.1f}% — emergency exit all",
                    s=symbol,
                    r=margin_ratio,
                )
                await self._emergency_exit_all("margin_emergency")
            elif margin_ratio < self._MARGIN_WARNING_PCT:
                logger.warning(
                    "Margin warning for {s}: ratio {r:.1f}%", s=symbol, r=margin_ratio
                )
                self._record_risk_event(
                    "margin_warning",
                    symbol,
                    f"Margin ratio {margin_ratio:.1f}% < {self._MARGIN_WARNING_PCT}%",
                    "alert_sent",
                )
                await self._alerter.risk_event(
                    event_type="margin_warning",
                    symbol=symbol,
                    description=f"Margin ratio: {margin_ratio:.1f}%",
                    action_taken="monitoring_closely",
                )

        except Exception as exc:
            logger.error("Margin check failed for {s}: {e}", s=symbol, e=exc)

    # ------------------------------------------------------------------ #
    # Portfolio-level checks                                               #
    # ------------------------------------------------------------------ #

    async def _portfolio_drawdown_check(self) -> None:
        try:
            from analytics.pnl import PnLEngine
            pnl_engine = PnLEngine(self._db)
            summary = pnl_engine.daily_summary()
            deployed = summary.capital_deployed_usdt
            if deployed <= 0:
                return

            # Drawdown: net loss as percent of deployed capital
            if summary.net_pnl_usdt < 0:
                drawdown_pct = abs(summary.net_pnl_usdt) / deployed * 100
                if drawdown_pct >= self._config.MAX_DRAWDOWN_PCT:
                    logger.critical(
                        "MAX DRAWDOWN BREACHED: {d:.1f}% — halting all operations",
                        d=drawdown_pct,
                    )
                    self._halted = True
                    self._record_risk_event(
                        "max_drawdown_breached",
                        None,
                        f"Drawdown {drawdown_pct:.1f}% exceeds limit {self._config.MAX_DRAWDOWN_PCT}%",
                        "bot_halted",
                    )
                    await self._alerter.risk_event(
                        event_type="MAX_DRAWDOWN_BREACHED",
                        symbol=None,
                        description=f"Total drawdown {drawdown_pct:.1f}% breached {self._config.MAX_DRAWDOWN_PCT}% limit",
                        action_taken="All operations halted",
                    )
        except Exception as exc:
            logger.error("Drawdown check failed: {e}", e=exc)

    async def _exchange_health_check(self) -> bool:
        spot_ok = await self._spot.ping()
        perp_ok = await self._perp.ping()

        if not spot_ok or not perp_ok:
            failed = []
            if not spot_ok:
                failed.append("spot")
            if not perp_ok:
                failed.append("perp")
            description = f"Exchange unreachable: {', '.join(failed)}"
            logger.error("{desc}", desc=description)
            self._record_risk_event(
                "exchange_health_failure", None, description, "execution_paused"
            )
            await self._alerter.risk_event(
                event_type="exchange_health_failure",
                symbol=None,
                description=description,
                action_taken="execution_paused",
            )
            return False
        return True

    # ------------------------------------------------------------------ #
    # Actions                                                              #
    # ------------------------------------------------------------------ #

    async def _trigger_exit(self, pos, reason: str, event_type: str) -> None:
        self._record_risk_event(event_type, pos.symbol, reason, "closing_position")
        await self._alerter.risk_event(
            event_type=event_type,
            symbol=pos.symbol,
            description=reason,
            action_taken="closing_position",
        )
        await self._executor.close_delta_neutral(pos.id, reason)

    async def _emergency_exit_all(self, reason: str) -> None:
        open_positions = self._db.get_open_positions()
        logger.critical(
            "Emergency exit: closing {n} positions", n=len(open_positions)
        )
        tasks = [
            self._executor.close_delta_neutral(pos.id, reason)
            for pos in open_positions
        ]
        await asyncio.gather(*tasks, return_exceptions=True)

    def _record_risk_event(
        self,
        event_type: str,
        symbol: str | None,
        description: str,
        action_taken: str,
    ) -> None:
        event = RiskEvent(
            timestamp=datetime.utcnow(),
            event_type=event_type,
            symbol=symbol,
            description=description,
            action_taken=action_taken,
        )
        self._db.insert_risk_event(event)
