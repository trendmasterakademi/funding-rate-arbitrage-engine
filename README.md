# Funding Rate Arbitrage Bot

A production-grade delta-neutral crypto trading bot that harvests perpetual futures funding rates on Binance. The strategy holds a long spot position paired with a short perpetual position (or vice-versa) so that directional price exposure is neutralised, leaving only funding payments as the profit driver.

---

## Architecture Overview

```
funding_arb/
├── main.py               — Async orchestrator, CLI entry-point
├── config.py             — Pydantic settings (env-driven)
├── core/
│   ├── scanner.py        — Scans all USDT-margined perps, ranks by funding consistency
│   ├── executor.py       — Opens / closes delta-neutral positions atomically
│   ├── monitor.py        — Async risk engine (funding, basis, margin, drawdown)
│   └── portfolio.py      — Capital allocation & position-count limits
├── connectors/
│   ├── base_connector.py — Abstract interface + retry decorator
│   ├── binance_spot.py   — Binance spot (ccxt defaultType=spot)
│   └── binance_perp.py   — Binance USDT-M futures (ccxt defaultType=future)
├── analytics/
│   ├── basis.py          — Basis tracking, anomaly detection
│   ├── pnl.py            — Realized / unrealized P&L engine, daily summary
│   └── history.py        — 30-day funding history analysis
├── alerts/
│   └── telegram.py       — Formatted Telegram messages for all event types
├── storage/
│   └── db.py             — SQLAlchemy / SQLite ORM (positions, trades, risk events)
└── tests/                — pytest suite (39 tests, 100 % passing)
```

### Data flow

```
scanner_loop ──► FundingRateScanner.scan_all()
                    │ OpportunityModel list (ranked by consistency)
                    ▼
              PortfolioManager.get_state()
                    │ allocation amount
                    ▼
              PositionExecutor.open_delta_neutral()
                    │ atomic: spot first, perp second, rollback on failure
                    ▼
              Database (SQLite) + TelegramAlerter

monitor_loop ──► RiskMonitor.run_checks()
                    ├─ funding rate sign / threshold
                    ├─ basis deviation
                    ├─ margin ratio
                    └─ portfolio drawdown → PositionExecutor.close_delta_neutral()
```

---

## Setup Instructions

### 1. Clone and install dependencies

```bash
git clone <repo>
cd funding_arb
pip install -r requirements.txt
```

### 2. Configure environment

```bash
cp .env.example .env
# Edit .env with your credentials
```

Required variables:

| Variable | Description |
|---|---|
| `BINANCE_API_KEY` | Binance API key (needs Spot + Futures trading permissions) |
| `BINANCE_SECRET` | Binance API secret |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather |
| `TELEGRAM_CHAT_ID` | Your Telegram chat/channel ID |

### 3. Run tests

```bash
pytest -v
```

All 39 tests should pass.

---

## Configuration Guide

All parameters live in `.env` (see `.env.example`). Key knobs:

| Parameter | Default | Description |
|---|---|---|
| `MIN_ANNUAL_FUNDING_PCT` | 15.0 | Minimum annualised rate to open a position |
| `EXIT_FUNDING_THRESHOLD_PCT` | 5.0 | Exit if rate drops below this |
| `MAX_POSITION_PCT` | 0.20 | Max 20 % of capital per position |
| `MAX_TOTAL_POSITIONS` | 5 | Concurrent position limit |
| `CAPITAL_BUFFER_PCT` | 0.35 | Reserve 35 % as margin buffer |
| `MAX_BASIS_DEVIATION_PCT` | 0.50 | Exit if perp–spot spread exceeds 0.5 % |
| `MAX_DRAWDOWN_PCT` | 10.0 | Halt bot if total unrealised loss exceeds 10 % |
| `MIN_LIQUIDITY_USDT` | 5,000,000 | Skip markets with <$5 M daily volume |
| `DEFAULT_LEVERAGE` | 1 | Never exceed 2 (enforced at validation layer) |
| `FUNDING_SCAN_INTERVAL_SECONDS` | 60 | How often to rescan for new opportunities |
| `REBALANCE_INTERVAL_MINUTES` | 30 | How often to run risk checks |

---

## Usage

### Paper trade (default — no real orders placed)

```bash
python main.py
```

Paper trade is the default. All logic executes (scans, mock fills, DB writes, Telegram alerts) but no orders are sent to the exchange.

### Live trading

```bash
python main.py --live
```

Requires `BINANCE_API_KEY` / `BINANCE_SECRET` with Spot and Futures trading enabled.

### Scan only (no execution)

```bash
python main.py --scan-only
```

Prints ranked opportunities every `FUNDING_SCAN_INTERVAL_SECONDS` with no position opening.

### View current portfolio

```bash
python main.py --status
```

### Close all positions and exit

```bash
python main.py --close-all
```

### Close all positions on shutdown

```bash
python main.py --live --close-on-exit
```

---

## Risk Warnings

> **This software is provided for educational and research purposes. Trading perpetual futures carries substantial risk of loss. Funding rates are not guaranteed and can reverse without notice.**

Key risks specific to this strategy:

1. **Funding rate reversal** — If the rate flips sign, the position pays instead of receives. The bot detects this and exits, but slippage during exit can create losses.

2. **Basis risk** — The spread between spot and perpetual prices can widen during volatile markets, creating unrealised losses. The `MAX_BASIS_DEVIATION_PCT` parameter limits exposure.

3. **Liquidation risk** — The perpetual leg uses isolated margin. A sharp price move can liquidate the perp before the spot hedge is unwound. Keep leverage at 1x (default).

4. **Exchange risk** — API downtime, rate limits, or connectivity failures. The bot pauses execution when exchanges are unreachable and sends a Telegram alert.

5. **Smart contract / exchange solvency risk** — Not hedged by this bot.

**Never deploy with capital you cannot afford to lose.**

---

## Logging

Logs write to both console and `logs/bot.log` (50 MB rotation, 7-day retention).

```
2026-05-11 12:00:00.123 UTC | INFO     | core.scanner  | Scan complete: 3 opportunities ranked
2026-05-11 12:00:01.456 UTC | INFO     | core.executor | Opening delta-neutral: BTC/USDT:USDT | $10000 | short_perp_long_spot
2026-05-11 12:00:02.789 UTC | WARNING  | core.monitor  | Funding below exit threshold for ETH/USDT:USDT: 4.1%
```
