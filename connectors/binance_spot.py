from typing import Any

import ccxt.async_support as ccxt
from loguru import logger

from .base_connector import BaseConnector, retry_with_backoff
from config import Config


class BinanceSpotConnector(BaseConnector):
    def __init__(self, config: Config) -> None:
        exchange = ccxt.binance(
            {
                "apiKey": config.BINANCE_API_KEY,
                "secret": config.BINANCE_SECRET,
                "options": {"defaultType": "spot"},
                "enableRateLimit": True,
            }
        )
        super().__init__(exchange)
        logger.info("BinanceSpotConnector initialised")

    @retry_with_backoff()
    async def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        return await self._exchange.fetch_ticker(symbol)

    @retry_with_backoff()
    async def fetch_order_book(self, symbol: str, limit: int = 5) -> dict[str, Any]:
        return await self._exchange.fetch_order_book(symbol, limit)

    async def fetch_funding_rate(self, symbol: str) -> dict[str, Any]:
        # Spot markets have no funding rate
        return {}

    async def fetch_funding_history(
        self, symbol: str, limit: int = 90
    ) -> list[dict[str, Any]]:
        return []

    @retry_with_backoff()
    async def create_market_order(
        self, symbol: str, side: str, amount: float
    ) -> dict[str, Any]:
        logger.info(
            "Spot market order: {symbol} {side} {amount}",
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
            "Spot limit order: {symbol} {side} {amount} @ {price}",
            symbol=symbol,
            side=side,
            amount=amount,
            price=price,
        )
        return await self._exchange.create_limit_order(symbol, side, amount, price)

    async def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        # For spot, "position" is the balance of the base asset
        balance = await self.fetch_balance()
        base = symbol.split("/")[0]
        asset = balance.get("free", {}).get(base, 0)
        return {"symbol": symbol, "base_free": asset} if asset else None

    @retry_with_backoff()
    async def fetch_balance(self) -> dict[str, Any]:
        return await self._exchange.fetch_balance()

    @retry_with_backoff()
    async def cancel_all_orders(self, symbol: str) -> list[dict[str, Any]]:
        return await self._exchange.cancel_all_orders(symbol)
