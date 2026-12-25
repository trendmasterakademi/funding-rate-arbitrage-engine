from typing import Literal
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Config(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Exchange credentials
    BINANCE_API_KEY: str = Field(default="", description="Binance API key")
    BINANCE_SECRET: str = Field(default="", description="Binance API secret")

    # Exchange settings
    DEFAULT_LEVERAGE: int = Field(default=1, ge=1, le=2)
    ORDER_TYPE: Literal["market", "limit"] = "market"
    SLIPPAGE_TOLERANCE_PCT: float = Field(default=0.05, ge=0.0, le=1.0)

    # Strategy parameters
    MIN_ANNUAL_FUNDING_PCT: float = Field(default=15.0, gt=0)
    EXIT_FUNDING_THRESHOLD_PCT: float = Field(default=5.0, gt=0)
    MAX_POSITION_PCT: float = Field(default=0.20, gt=0, le=1.0)
    MAX_TOTAL_POSITIONS: int = Field(default=5, ge=1, le=20)
    CAPITAL_BUFFER_PCT: float = Field(default=0.35, ge=0.1, le=0.9)
    REBALANCE_INTERVAL_MINUTES: int = Field(default=30, ge=1)
    FUNDING_SCAN_INTERVAL_SECONDS: int = Field(default=60, ge=10)

    # Risk parameters
    MAX_BASIS_DEVIATION_PCT: float = Field(default=0.50, gt=0)
    MAX_DRAWDOWN_PCT: float = Field(default=10.0, gt=0, le=100.0)
    MIN_LIQUIDITY_USDT: float = Field(default=5_000_000, gt=0)

    # Alert settings
    TELEGRAM_BOT_TOKEN: str = Field(default="")
    TELEGRAM_CHAT_ID: str = Field(default="")
    ALERT_ON_ENTRY: bool = True
    ALERT_ON_EXIT: bool = True
    ALERT_ON_RISK_EVENT: bool = True

    # Storage
    DATABASE_URL: str = "sqlite:///funding_arb.db"

    # Logging
    LOG_LEVEL: str = "INFO"

    @field_validator("DEFAULT_LEVERAGE")
    @classmethod
    def leverage_must_not_exceed_2(cls, v: int) -> int:
        if v > 2:
            raise ValueError("DEFAULT_LEVERAGE must never exceed 2")
        return v

    @field_validator("EXIT_FUNDING_THRESHOLD_PCT")
    @classmethod
    def exit_below_entry(cls, v: float, info) -> float:
        min_entry = info.data.get("MIN_ANNUAL_FUNDING_PCT", 15.0)
        if v >= min_entry:
            raise ValueError(
                "EXIT_FUNDING_THRESHOLD_PCT must be less than MIN_ANNUAL_FUNDING_PCT"
            )
        return v


_config: Config | None = None


def get_config() -> Config:
    global _config
    if _config is None:
        _config = Config()
    return _config
