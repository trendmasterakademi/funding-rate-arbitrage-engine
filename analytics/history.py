from __future__ import annotations

import pandas as pd
import numpy as np
from loguru import logger

from connectors.binance_perp import BinancePerpConnector


class FundingHistoryAnalyzer:
    def __init__(self, perp: BinancePerpConnector) -> None:
        self._perp = perp

    async def fetch_history_df(self, symbol: str, limit: int = 90) -> pd.DataFrame:
        history = await self._perp.fetch_funding_history(symbol, limit=limit)
        if not history:
            return pd.DataFrame()
        rows = []
        for r in history:
            rate = float(r.get("fundingRate", 0) or 0)
            ts = r.get("timestamp")
            rows.append(
                {
                    "timestamp": pd.to_datetime(ts, unit="ms", utc=True)
                    if ts
                    else None,
                    "rate_8h": rate,
                    "annual_pct": abs(rate) * 3 * 365 * 100,
                }
            )
        df = pd.DataFrame(rows).dropna(subset=["timestamp"])
        df = df.sort_values("timestamp").reset_index(drop=True)
        return df

    async def summarize(self, symbol: str) -> dict:
        df = await self.fetch_history_df(symbol)
        if df.empty:
            logger.warning("No history for {s}", s=symbol)
            return {}
        arr = df["annual_pct"].to_numpy()
        raw_rates = df["rate_8h"].to_numpy()
        return {
            "symbol": symbol,
            "periods": len(df),
            "mean_annual_pct": float(np.mean(arr)),
            "std_annual_pct": float(np.std(arr)),
            "min_annual_pct": float(np.min(arr)),
            "max_annual_pct": float(np.max(arr)),
            "negative_rate_pct": float(np.sum(raw_rates < 0) / len(raw_rates) * 100),
            "consistency_score": float(np.mean(arr) / np.std(arr))
            if np.std(arr) > 0
            else float("inf"),
        }
