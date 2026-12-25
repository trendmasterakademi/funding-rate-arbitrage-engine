from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from datetime import datetime, timezone

from loguru import logger

from alerts.telegram import TelegramAlerter
from analytics.basis import BasisAnalyzer
from analytics.pnl import PnLEngine
from config import get_config
from connectors.binance_perp import BinancePerpConnector
from connectors.binance_spot import BinanceSpotConnector
from core.executor import PositionExecutor
from core.monitor import RiskMonitor
from core.portfolio import PortfolioManager
from core.scanner import FundingRateScanner
from storage.db import Database


def _configure_logging(log_level: str) -> None:
    logger.remove()
    logger.add(
        sys.stderr,
        level=log_level,
        format=(
            "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> UTC | "
            "<level>{level:<8}</level> | "
            "<cyan>{name}</cyan> | "
            "{message}"
        ),
        colorize=True,
    )
    logger.add(
        "logs/bot.log",
        level="DEBUG",
        rotation="50 MB",
        retention="7 days",
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} UTC | {level:<8} | {name} | {message}",
        enqueue=True,
    )


# ------------------------------------------------------------------ #
# Loops                                                               #
# ------------------------------------------------------------------ #

async def scanner_loop(
    scanner: FundingRateScanner,
    executor: PositionExecutor,
    portfolio: PortfolioManager,
    spot: BinanceSpotConnector,
    monitor: RiskMonitor,
    config,
    scan_only: bool,
) -> None:
    while True:
        try:
            if monitor.halted:
                logger.warning("Scanner paused — monitor halted")
                await asyncio.sleep(config.FUNDING_SCAN_INTERVAL_SECONDS)
                continue

            opportunities = await scanner.scan_all()
            if not opportunities:
                logger.info("No opportunities found this scan")
            else:
                logger.info("Top opportunity: {o}", o=opportunities[0].model_dump())

            if not scan_only and opportunities:
                # Determine available capital
                balance = await spot.fetch_balance()
                total_usdt = float(balance.get("total", {}).get("USDT", 0))
                state = portfolio.get_state(total_usdt)

                if state.can_open_new:
                    for opp in opportunities:
                        if portfolio.position_already_open(opp.symbol_perp):
                            continue
                        if state.max_new_position_usdt <= 0:
                            break
                        await executor.open_delta_neutral(
                            opp, state.max_new_position_usdt
                        )
                        break  # one new position per scan cycle
                else:
                    logger.info(
                        "Portfolio full or insufficient capital: positions={p} available={a:.0f}",
                        p=state.open_position_count,
                        a=state.available_usdt,
                    )

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Scanner loop error: {e}", e=exc)

        await asyncio.sleep(config.FUNDING_SCAN_INTERVAL_SECONDS)


async def monitor_loop(monitor: RiskMonitor, config) -> None:
    interval_seconds = config.REBALANCE_INTERVAL_MINUTES * 60
    while True:
        try:
            await monitor.run_checks()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("Monitor loop error: {e}", e=exc)
        await asyncio.sleep(interval_seconds)


async def daily_summary_loop(
    pnl_engine: PnLEngine, alerter: TelegramAlerter
) -> None:
    while True:
        now = datetime.now(timezone.utc)
        # Sleep until next midnight UTC
        seconds_until_midnight = (
            (24 - now.hour) * 3600 - now.minute * 60 - now.second
        )
        await asyncio.sleep(max(seconds_until_midnight, 1))
        try:
            summary = pnl_engine.daily_summary()
            await alerter.daily_summary(
                report_date=str(summary.date),
                active_positions=summary.active_positions,
                capital_deployed=summary.capital_deployed_usdt,
                funding_collected=summary.funding_collected_usdt,
                net_pnl=summary.net_pnl_usdt,
                daily_return_pct=summary.daily_return_pct,
                annual_pct=summary.annualized_pct,
            )
        except Exception as exc:
            logger.error("Daily summary error: {e}", e=exc)


# ------------------------------------------------------------------ #
# CLI commands                                                        #
# ------------------------------------------------------------------ #

async def cmd_close_all(executor: PositionExecutor, db: Database) -> None:
    open_positions = db.get_open_positions()
    if not open_positions:
        print("No open positions.")
        return
    for pos in open_positions:
        logger.info("Closing position {id} ({sym})", id=pos.id, sym=pos.symbol)
        await executor.close_delta_neutral(pos.id, "manual_close_all")
    print(f"Closed {len(open_positions)} positions.")


async def cmd_status(db: Database, pnl_engine: PnLEngine) -> None:
    open_positions = db.get_open_positions()
    if not open_positions:
        print("No open positions.")
        return
    print(f"\n{'='*60}")
    print(f"  OPEN POSITIONS ({len(open_positions)})")
    print(f"{'='*60}")
    for pos in open_positions:
        report = pnl_engine.calculate_position_pnl(pos.id)
        print(
            f"  {pos.symbol:20s} | deployed: ${pos.usdt_deployed:>10,.0f} | "
            f"funding: ${report.funding_collected_usdt:>8.2f} | "
            f"net pnl: ${report.total_net_pnl:>8.2f}"
        )
    print(f"{'='*60}\n")


# ------------------------------------------------------------------ #
# Main                                                                #
# ------------------------------------------------------------------ #

async def main(args: argparse.Namespace) -> None:
    config = get_config()
    _configure_logging(config.LOG_LEVEL)

    paper_trade = not args.live  # paper trade is the default
    if args.live:
        logger.warning("LIVE TRADING MODE ENABLED — real orders will be placed")
    else:
        logger.info("Paper trade mode (default) — no real orders")

    # ---- Initialise components ----
    db = Database(config.DATABASE_URL)
    spot = BinanceSpotConnector(config)
    perp = BinancePerpConnector(config)
    alerter = TelegramAlerter(config)
    basis_analyzer = BasisAnalyzer(db, config)
    pnl_engine = PnLEngine(db)
    portfolio = PortfolioManager(db, config)
    scanner = FundingRateScanner(perp, config)
    executor = PositionExecutor(
        spot, perp, db, alerter, basis_analyzer, config, paper_trade=paper_trade
    )
    monitor = RiskMonitor(
        spot, perp, db, executor, alerter, basis_analyzer, config
    )

    # ---- Connectivity test ----
    logger.info("Testing exchange connectivity...")
    spot_ok = await spot.ping()
    perp_ok = await perp.ping()
    if not spot_ok or not perp_ok:
        logger.error("Exchange connectivity test failed — aborting")
        await spot.close()
        await perp.close()
        sys.exit(1)
    logger.info("Exchange connectivity OK")

    # ---- CLI sub-commands ----
    if args.close_all:
        await cmd_close_all(executor, db)
        await spot.close()
        await perp.close()
        return

    if args.status:
        await cmd_status(db, pnl_engine)
        await spot.close()
        await perp.close()
        return

    # ---- Startup alert ----
    await alerter.startup(paper_trade)

    # ---- Graceful shutdown ----
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()

    def _on_signal():
        logger.info("Shutdown signal received")
        shutdown_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _on_signal)
        except (NotImplementedError, AttributeError):
            # Windows does not support add_signal_handler for SIGTERM
            signal.signal(sig, lambda *_: shutdown_event.set())

    # ---- Launch async tasks ----
    tasks = [
        asyncio.create_task(
            scanner_loop(
                scanner, executor, portfolio, spot, monitor, config, args.scan_only
            ),
            name="scanner_loop",
        ),
        asyncio.create_task(
            monitor_loop(monitor, config), name="monitor_loop"
        ),
        asyncio.create_task(
            daily_summary_loop(pnl_engine, alerter), name="daily_summary_loop"
        ),
    ]

    logger.info("All loops started — bot is running")
    await shutdown_event.wait()

    logger.info("Shutting down gracefully...")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)

    # Optional: close all positions on shutdown
    if args.close_on_exit:
        logger.info("Closing all positions before exit (--close-on-exit)")
        await cmd_close_all(executor, db)

    # Final P&L report
    try:
        summary = pnl_engine.daily_summary()
        await alerter.shutdown(
            f"Graceful shutdown | Net PnL today: ${summary.net_pnl_usdt:.2f}"
        )
    except Exception as exc:
        logger.warning("Final summary failed: {e}", e=exc)
        await alerter.shutdown("Graceful shutdown")

    await spot.close()
    await perp.close()
    logger.info("Bot stopped")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Funding Rate Arbitrage Bot",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "PAPER TRADE is the default. Pass --live to trade with real money.\n\n"
            "Examples:\n"
            "  python main.py                     # paper trade (default)\n"
            "  python main.py --live              # live trading\n"
            "  python main.py --scan-only         # scan and print, no execution\n"
            "  python main.py --close-all         # close all positions and exit\n"
            "  python main.py --status            # print portfolio status and exit\n"
        ),
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Enable live trading (default: paper trade)",
    )
    parser.add_argument(
        "--scan-only",
        action="store_true",
        help="Scan for opportunities but do not execute",
    )
    parser.add_argument(
        "--close-all",
        action="store_true",
        help="Close all open positions and exit",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Print current portfolio status and exit",
    )
    parser.add_argument(
        "--close-on-exit",
        action="store_true",
        help="Close all positions before shutting down",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    asyncio.run(main(args))
