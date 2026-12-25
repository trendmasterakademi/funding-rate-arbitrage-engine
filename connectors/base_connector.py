import asyncio
import functools
import time
from abc import ABC, abstractmethod
from typing import Any

import ccxt.async_support as ccxt
from loguru import logger


def retry_with_backoff(max_retries: int = 3, base_delay: float = 1.0):
    """Exponential backoff retry decorator for async exchange calls."""
    def decorator(fn):
        @functools.wraps(fn)
        async def wrapper(*args, **kwargs):
            last_exc: Exception | None = None
            for attempt in range(max_retries):
                start = time.monotonic()
                try:
                    result = await fn(*args, **kwargs)
                    elapsed = (time.monotonic() - start) * 1000
                    logger.debug(
                        "{fn} completed in {ms:.1f}ms",
                        fn=fn.__qualname__,
                        ms=elapsed,
                    )
                    return result
                except (ccxt.NetworkError, ccxt.RequestTimeout) as exc:
                    last_exc = exc
                    delay = base_delay * (2 ** attempt)
                    logger.warning(
                        "{fn} network error (attempt {a}/{m}): {e} — retrying in {d:.1f}s",
                        fn=fn.__qualname__,
                        a=attempt + 1,
                        m=max_retries,
                        e=str(exc),
                        d=delay,
                    )
                    await asyncio.sleep(delay)
                except ccxt.ExchangeError as exc:
                    logger.error(
                        "{fn} exchange error: {e}",
                        fn=fn.__qualname__,
                        e=str(exc),
                    )
                    raise
            raise last_exc  # type: ignore[misc]
        return wrapper
    return decorator


class BaseConnector(ABC):
    """Abstract interface every exchange connector must implement."""

    def __init__(self, exchange: ccxt.Exchange) -> None:
        self._exchange = exchange

    async def close(self) -> None:
        await self._exchange.close()

    @abstractmethod
    async def fetch_ticker(self, symbol: str) -> dict[str, Any]:
        ...

    @abstractmethod
    async def fetch_order_book(self, symbol: str, limit: int = 5) -> dict[str, Any]:
        ...

    @abstractmethod
    async def fetch_funding_rate(self, symbol: str) -> dict[str, Any]:
        ...

    @abstractmethod
    async def fetch_funding_history(
        self, symbol: str, limit: int = 90
    ) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    async def create_market_order(
        self, symbol: str, side: str, amount: float
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    async def create_limit_order(
        self, symbol: str, side: str, amount: float, price: float
    ) -> dict[str, Any]:
        ...

    @abstractmethod
    async def fetch_position(self, symbol: str) -> dict[str, Any] | None:
        ...

    @abstractmethod
    async def fetch_balance(self) -> dict[str, Any]:
        ...

    @abstractmethod
    async def cancel_all_orders(self, symbol: str) -> list[dict[str, Any]]:
        ...

    async def ping(self) -> bool:
        """Health check — returns True if exchange is reachable."""
        try:
            await self._exchange.fetch_time()
            return True
        except Exception as exc:
            logger.warning("Ping failed for {cls}: {e}", cls=type(self).__name__, e=exc)
            return False
