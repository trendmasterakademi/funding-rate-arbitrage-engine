from typing import Any

import ccxt.async_support as ccxt
from loguru import logger

from .base_connector import BaseConnector, retry_with_backoff
from config import Config


class BinancePerpConnector(BaseConnector):
    def __init__(self, config: Config) -> None:
        exchange = ccxt.binance(
            {
                "apiKey": config.BINANCE_API_KEY,
                "secret": config.BINANCE_SECRET,
                "options": {"defaultType": "future"},
                "enableRateLimit": True,
            }
        )
        super().__init__(exchange)
        self._leverage = config.DEFAULT_LEVERAGE
        logger.info("BinancePerpConnector initialised")

    @retry_with_backoff()
    async def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return await self._exchange.fetch_ticker(symbol)

    @retry_with_backoff()
    async def fetch_order_book(self, symbol: str, limit: int = 5) -> dict[str, Any]:
        return await self._exchange.fetch_order_book(symbol, limit)

    @retry_with_backoff()
    async def fetch_funding_rate(self, symbol: str) -> dict[str, Any]:
        return await self._exchange.fetch_funding_rate(symbol)

    @retry_with_backoff()
    async def fetch_funding_history(
        self, symbol: str, limit: int = 90
    ) -> list[dict[str, Any]]:
        return await self._exchange.fetch_funding_rate_history(symbol, limit=limit)

    @retry_with_backoff()
    async def fetch_all_funding_rates(self) -> list[dict[str, Any]]:
        result = await self._exchange.fetch_funding_rates()
        return list(result.values()) if isinstance(result, dict) else result

    @retry_with_backoff()
    async def load_markets(self) -> dict[str, Any]:
        return await self._exchange.load_markets()

    @retry_with_backoff()
    async def set_leverage(self, symbol: str, leverage: int) -> None:
        try:
            await self._exchange.set_leverage(leverage, symbol)
            logger.info("Leverage set to {lev}x for {symbol}", lev=leverage, symbol=symbol)
        except ccxt.ExchangeError as exc:
            logger.warning("set_leverage failed for {symbol}: {e}", symbol=symbol, e=exc)

    @retry_with_backoff()
    async def set_isolated_margin(self, symbol: str) -> None:
        try:
            await self._exchange.set_margin_mode("isolated", symbol)
            logger.info("Isolated margin set for {symbol}", symbol=symbol)
        except ccxt.ExchangeError as exc:
            # Exchange may reject if already set — not fatal
            logger.debug(
                "set_margin_mode for {symbol}: {e}", symbol=symbol, e=exc
            )

    @retry_with_backoff()
    async def create_market_order(
        self, symbol: str, side: str, amount: float
    ) -> dict[str, Any]:
        logger.info(
            "Perp market order: {symbol} {side} {amount}",
            symbol=symbol,
            side=side,
            amount=amount,
        )
        return await self._exchange.create_market_order(symbol, side, amount)

    @retry_with_backoff()
    async def create_limit_order(
        self, symbol: str, side: str, amount: float, price: float
    ) -> dict[str, Any]:
        logger.info(
            "Perp limit order: {symbol} {side} {amount} @ {price}",
            symbol=symbol,
            side=side,
            amount=amount,
            price=price,
        )
        return await self._exchange.create_limit_order(symbol, side, amount, price)

    @retry_with_backoff()
    async def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        positions = await self._exchange.fetch_positions([symbol])
        for pos in positions:
            if pos.get("symbol") == symbol and abs(float(pos.get("contracts", 0))) > 0:
                return pos
        return None

    @retry_with_backoff()
    async def fetch_balance(self) -> dict[str, Any]:
        return await self._exchange.fetch_balance()

    @retry_with_backoff()
    async def cancel_all_orders(self, symbol: str) -> list[dict[str, Any]]:
        return await self._exchange.cancel_all_orders(symbol)
