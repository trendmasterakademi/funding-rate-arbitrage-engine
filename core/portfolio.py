from __future__ import annotations

from dataclasses import dataclass

from loguru import logger

from config import Config
from storage.db import Database


@dataclass
class PortfolioState:
    total_capital_usdt: float
    deployed_usdt: float
    available_usdt: float
    buffer_usdt: float
    open_position_count: int
    can_open_new: bool
    max_new_position_usdt: float


class PortfolioManager:
    def __init__(self, db: Database, config: Config) -> None:
        self._db = db
        self._config = config

    def get_state(self, total_balance_usdt: float) -> PortfolioState:
        open_positions = self._db.get_open_positions()
        deployed = sum(p.usdt_deployed for p in open_positions)
        buffer = total_balance_usdt * self._config.CAPITAL_BUFFER_PCT
        available = max(total_balance_usdt - deployed - buffer, 0.0)

        at_max_positions = len(open_positions) >= self._config.MAX_TOTAL_POSITIONS
        max_per_position = total_balance_usdt * self._config.MAX_POSITION_PCT
        new_position_usdt = min(available, max_per_position)
        can_open = not at_max_positions and new_position_usdt > 0

        logger.debug(
            "Portfolio: total={t:.0f} deployed={d:.0f} buffer={b:.0f} available={a:.0f} positions={p}",
            t=total_balance_usdt,
            d=deployed,
            b=buffer,
            a=available,
            p=len(open_positions),
        )

        return PortfolioState(
            total_capital_usdt=total_balance_usdt,
            deployed_usdt=deployed,
            available_usdt=available,
            buffer_usdt=buffer,
            open_position_count=len(open_positions),
            can_open_new=can_open,
            max_new_position_usdt=new_position_usdt,
        )

    def position_already_open(self, symbol_perp: str) -> bool:
        open_positions = self._db.get_open_positions()
        return any(p.symbol == symbol_perp for p in open_positions)
