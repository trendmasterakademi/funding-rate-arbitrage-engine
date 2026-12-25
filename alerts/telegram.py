from __future__ import annotations

from datetime import datetime

from loguru import logger

from config import Config


class TelegramAlerter:
    def __init__(self, config: Config) -> None:
        self._config = config
        self._bot = None
        self._chat_id = config.TELEGRAM_CHAT_ID

        if config.TELEGRAM_BOT_TOKEN and config.TELEGRAM_CHAT_ID:
            try:
                from telegram import Bot
                self._bot = Bot(token=config.TELEGRAM_BOT_TOKEN)
                logger.info("Telegram alerter initialised")
            except Exception as exc:
                logger.warning("Telegram init failed: {e}", e=exc)
        else:
            logger.warning("Telegram credentials not set — alerts disabled")

    async def _send(self, text: str) -> None:
        if not self._bot:
            logger.debug("Telegram alert (no bot): {text}", text=text)
            return
        try:
            await self._bot.send_message(
                chat_id=self._chat_id,
                text=text,
                parse_mode="HTML",
            )
        except Exception as exc:
            logger.error("Telegram send failed: {e}", e=exc)

    # ------------------------------------------------------------------ #
    # Alert formatters                                                     #
    # ------------------------------------------------------------------ #

    async def position_opened(
        self,
        symbol: str,
        direction: str,
        usdt_amount: float,
        annual_pct: float,
        basis_pct: float,
        timestamp: datetime | None = None,
    ) -> None:
        if not self._config.ALERT_ON_ENTRY:
            return
        ts = (timestamp or datetime.utcnow()).strftime("%Y-%m-%d %H:%M UTC")
        text = (
            "🟢 <b>NEW POSITION OPENED</b>\n"
            f"Symbol: <code>{symbol}</code>\n"
            f"Direction: {direction}\n"
            f"Deployed: ${usdt_amount:,.0f}\n"
            f"Entry Funding (Annual): {annual_pct:.1f}%\n"
            f"Entry Basis: {basis_pct:.3f}%\n"
            f"Timestamp: {ts}"
        )
        await self._send(text)

    async def position_closed(
        self,
        symbol: str,
        reason: str,
        duration: str,
        funding_collected: float,
        fees_paid: float,
        basis_pnl: float,
        net_pnl: float,
    ) -> None:
        if not self._config.ALERT_ON_EXIT:
            return
        text = (
            "🔴 <b>POSITION CLOSED</b>\n"
            f"Symbol: <code>{symbol}</code>\n"
            f"Reason: {reason}\n"
            f"Duration: {duration}\n"
            f"Funding Collected: ${funding_collected:.2f}\n"
            f"Fees Paid: ${fees_paid:.2f}\n"
            f"Basis PnL: ${basis_pnl:.2f}\n"
            f"<b>NET PNL: ${net_pnl:.2f}</b>"
        )
        await self._send(text)

    async def risk_event(
        self,
        event_type: str,
        symbol: str | None,
        description: str,
        action_taken: str,
    ) -> None:
        if not self._config.ALERT_ON_RISK_EVENT:
            return
        sym_str = f"<code>{symbol}</code>" if symbol else "—"
        text = (
            "⚠️ <b>RISK EVENT</b>\n"
            f"Type: {event_type}\n"
            f"Symbol: {sym_str}\n"
            f"Detail: {description}\n"
            f"Action: {action_taken}"
        )
        await self._send(text)

    async def daily_summary(
        self,
        report_date: str,
        active_positions: int,
        capital_deployed: float,
        funding_collected: float,
        net_pnl: float,
        daily_return_pct: float,
        annual_pct: float,
    ) -> None:
        text = (
            f"📊 <b>DAILY SUMMARY — {report_date}</b>\n"
            f"Active Positions: {active_positions}\n"
            f"Capital Deployed: ${capital_deployed:,.0f}\n"
            f"Funding Collected: ${funding_collected:.2f}\n"
            f"Net PnL: ${net_pnl:.2f}\n"
            f"Daily Return: {daily_return_pct:.3f}%\n"
            f"Annualized: {annual_pct:.1f}%"
        )
        await self._send(text)

    async def startup(self, paper_trade: bool) -> None:
        mode = "PAPER TRADE" if paper_trade else "🚨 LIVE TRADING"
        text = (
            f"🤖 <b>Funding Arb Bot Started</b>\n"
            f"Mode: {mode}\n"
            f"Time: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}"
        )
        await self._send(text)

    async def shutdown(self, reason: str) -> None:
        text = (
            f"🛑 <b>Funding Arb Bot Stopped</b>\n"
            f"Reason: {reason}\n"
            f"Time: {datetime.utcnow().strftime('%Y-%m-%d %H:%M UTC')}"
        )
        await self._send(text)
