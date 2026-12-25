from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Literal

import numpy as np
from loguru import logger
from pydantic import BaseModel

from config import Config
from connectors.binance_perp import BinancePerpConnector


class OpportunityModel(BaseModel):
    symbol_spot: str
    symbol_perp: str
    current_rate_8h: float
    current_annual_pct: float
    mean_annual_30d: float
    std_annual_30d: float
    negative_rate_pct_30d: float
    consistency_score: float
    direction: Literal["short_perp_long_spot", "long_perp_short_spot"]
    scan_timestamp: datetime


def _annualize_rate(rate_8h: float) -> float:
    """Convert an 8-hour funding rate fraction to annualised percent."""
    return abs(rate_8h) * 3 * 365 * 100


class FundingRateScanner:
    def __init__(self, perp: BinancePerpConnector, config: Config) -> None:
        self._perp = perp
        self._config = config

    async def scan_all(self) -> list[OpportunityModel]:
        logger.info("Starting funding rate scan")
        markets = await self._perp.load_markets()

        usdt_perp_symbols = [
            s
            for s, m in markets.items()
            if m.get("type") == "swap"
            and m.get("quote") == "USDT"
            and m.get("active", True)
        ]
        logger.info("Found {n} USDT perpetual markets", n=len(usdt_perp_symbols))

        # Fetch all funding rates in one call where possible
        try:
            all_rates = await self._perp.fetch_all_funding_rates()
            rate_map = {r["symbol"]: r for r in all_rates if "symbol" in r}
        except Exception as exc:
            logger.warning("Bulk funding rate fetch failed: {e} — falling back", e=exc)
            rate_map = {}

        candidates: list[tuple[str, float, float]] = []  # (symbol, rate_8h, annual)
        for symbol in usdt_perp_symbols:
            rate_data = rate_map.get(symbol)
            if not rate_data:
                continue
            rate_8h = float(rate_data.get("fundingRate", 0) or 0)
            annual = _annualize_rate(rate_8h)
            if annual < self._config.MIN_ANNUAL_FUNDING_PCT:
                continue
            candidates.append((symbol, rate_8h, annual))

        logger.info(
            "{n} symbols above {t}% annual threshold",
            n=len(candidates),
            t=self._config.MIN_ANNUAL_FUNDING_PCT,
        )

        # Filter by liquidity — fetch tickers for candidates only
        liquid: list[tuple[str, float, float]] = []
        ticker_tasks = {
            s: asyncio.create_task(self._perp.fetch_ticker(s))
            for s, _, _ in candidates
        }
        for symbol, rate_8h, annual in candidates:
            try:
                ticker = await ticker_tasks[symbol]
                volume_usdt = float(ticker.get("quoteVolume", 0) or 0)
                if volume_usdt >= self._config.MIN_LIQUIDITY_USDT:
                    liquid.append((symbol, rate_8h, annual))
                else:
                    logger.debug(
                        "Skipping {s}: volume {v:.0f} < {t:.0f}",
                        s=symbol,
                        v=volume_usdt,
                        t=self._config.MIN_LIQUIDITY_USDT,
                    )
            except Exception as exc:
                logger.warning("Ticker fetch failed for {s}: {e}", s=symbol, e=exc)

        logger.info("{n} symbols pass liquidity filter", n=len(liquid))

        # Fetch 30-day history and build opportunities
        history_tasks = {
            s: asyncio.create_task(self._perp.fetch_funding_history(s, limit=90))
            for s, _, _ in liquid
        }
        opportunities: list[OpportunityModel] = []
        for symbol, rate_8h, current_annual in liquid:
            try:
                history = await history_tasks[symbol]
                opp = self._build_opportunity(symbol, rate_8h, current_annual, history)
                if opp:
                    opportunities.append(opp)
            except Exception as exc:
                logger.warning("History fetch failed for {s}: {e}", s=symbol, e=exc)

        opportunities.sort(key=lambda o: o.consistency_score, reverse=True)
        logger.info(
            "Scan complete: {n} opportunities ranked",
            n=len(opportunities),
        )
        return opportunities

    # ------------------------------------------------------------------ #

    def _build_opportunity(
        self,
        symbol: str,
        rate_8h: float,
        current_annual: float,
        history: list[dict],
    ) -> OpportunityModel | None:
        if not history:
            return None

        rates = [float(r.get("fundingRate", 0) or 0) for r in history]
        annual_rates = [_annualize_rate(r) for r in rates]

        arr = np.array(annual_rates)
        mean_30d = float(np.mean(arr))
        std_30d = float(np.std(arr)) if len(arr) > 1 else 0.0
        negative_pct = float(np.sum(np.array(rates) < 0) / len(rates) * 100)
        consistency = mean_30d / std_30d if std_30d > 0 else float("inf")

        direction: Literal["short_perp_long_spot", "long_perp_short_spot"] = (
            "short_perp_long_spot" if rate_8h >= 0 else "long_perp_short_spot"
        )

        # Derive spot symbol (e.g. BTC/USDT:USDT → BTC/USDT)
        base = symbol.split("/")[0]
        symbol_spot = f"{base}/USDT"

        return OpportunityModel(
            symbol_spot=symbol_spot,
            symbol_perp=symbol,
            current_rate_8h=rate_8h,
            current_annual_pct=current_annual,
            mean_annual_30d=mean_30d,
            std_annual_30d=std_30d,
            negative_rate_pct_30d=negative_pct,
            consistency_score=consistency,
            direction=direction,
            scan_timestamp=datetime.utcnow(),
        )
