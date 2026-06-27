"""Optional Telegram notifications.

Set these in .env to enable (otherwise every call here is a no-op):

  TELEGRAM_BOT_TOKEN=123456:AA...   (from @BotFather on Telegram)
  TELEGRAM_CHAT_ID=987654321        (from @userinfobot on Telegram)

Messages are rate-limited by event type so a noisy loop can't spam you out of
Telegram's limits.
"""

from __future__ import annotations
import logging
import os
import time

import requests

log = logging.getLogger(__name__)

_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "").strip()

# Rate limits per event-type key (seconds between messages)
_MIN_INTERVAL = {
    "heartbeat": 3600,       # at most once per hour
    "default": 5,            # at most one ping per 5 seconds
}
_last_sent: dict[str, float] = {}


def enabled() -> bool:
    return bool(_BOT_TOKEN and _CHAT_ID)


def send(text: str, *, kind: str = "default") -> bool:
    """Send a Telegram message. Returns True on success, False otherwise.

    When Telegram is not configured this silently returns False so the bot
    keeps working without it.
    """
    if not enabled():
        return False

    now = time.time()
    interval = _MIN_INTERVAL.get(kind, _MIN_INTERVAL["default"])
    last = _last_sent.get(kind, 0)
    if now - last < interval:
        return False

    url = f"https://api.telegram.org/bot{_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": _CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        r = requests.post(url, json=payload, timeout=8)
        if r.status_code != 200:
            log.warning("Telegram send failed: %s %s", r.status_code, r.text[:200])
            return False
        _last_sent[kind] = now
        return True
    except Exception as e:
        log.warning("Telegram send error: %s", e)
        return False


# Per-signal dedupe — don't re-alert the same (symbol, direction) within this window.
_SIGNAL_DEDUPE_SECONDS = 4 * 3600
_last_signal_at: dict[str, float] = {}


def notify_actionable_signal(sig, params) -> None:
    """Send a Telegram alert for a new actionable signal in --signals-only mode.

    Deduplicates: the same symbol + direction won't re-alert for 4 hours.
    """
    if not enabled():
        return
    key = f"{sig.symbol}|{sig.direction}"
    now = time.time()
    if now - _last_signal_at.get(key, 0) < _SIGNAL_DEDUPE_SECONDS:
        log.debug("Skipping duplicate signal alert for %s", key)
        return

    arrow = "🟢 LONG" if sig.direction == "long" else "🔴 SHORT"
    notional = params.quantity * params.entry_price
    conf = getattr(sig, "confidence", "?")
    strat = getattr(sig, "strategy", "?")
    reg = getattr(sig, "regime", "?")
    conf_emoji = "🔥" if conf == "A" else "⚡" if conf == "B" else "❄️"
    msg = (
        f"<b>📊 SIGNAL</b>  (no trade placed)\n"
        f"{arrow} <b>{sig.symbol}</b>  {conf_emoji} Grade {conf}\n"
        f"Score: {sig.score:+d}  |  Strategy: {strat}\n"
        f"Regime: {reg}\n"
        f"Suggested entry: {sig.price:.4f}\n"
        f"Leverage: {params.leverage}x\n"
        f"Suggested margin: ~{(notional / max(params.leverage, 1)):.2f} USDT\n"
        f"Trailing SL: {params.trailing_callback_pct:.2f}%\n"
        f"Take-profit: {params.take_profit:.4f}"
        f"{' (scale-out)' if getattr(params, 'scale_out', False) else ''}\n\n"
        f"<i>This is informational. The bot is in --signals-only mode.</i>"
    )
    if send(msg, kind=f"signal:{key}"):
        _last_signal_at[key] = now


def notify_signal_exit(rec: dict) -> None:
    """Telegram alert when a tracked paper-trade recommendation closes."""
    if not enabled():
        return
    sym = rec.get("symbol", "?")
    direction = (rec.get("direction") or "").upper()
    arrow = "🟢 LONG" if direction == "LONG" else "🔴 SHORT"
    pnl_pct = rec.get("pnl_pct") or 0.0
    reason = rec.get("exit_reason", "?").replace("_", " ")
    emoji = "✅" if pnl_pct > 0 else ("🛑" if pnl_pct < 0 else "➖")
    msg = (
        f"<b>{emoji} EXIT — {arrow} {sym}</b>\n"
        f"Reason: {reason}\n"
        f"Entry: {rec.get('entry'):.4f} → Exit: {rec.get('exit_price'):.4f}\n"
        f"Leverage: {rec.get('leverage')}x\n"
        f"<b>Paper P&L: {pnl_pct:+.2f}%</b>\n\n"
        f"<i>Tracked from a previous SIGNAL alert. If you took this trade for "
        f"real, this is your sell cue.</i>"
    )
    send(msg, kind=f"exit:{sym}|{direction}")


def notify_trade_open(params) -> None:
    arrow = "LONG" if params.direction == "long" else "SHORT"
    notional = params.quantity * params.entry_price
    msg = (
        f"<b>TRADE OPENED</b>\n"
        f"{arrow} <b>{params.symbol}</b>\n"
        f"Leverage: {params.leverage}x\n"
        f"Quantity: {params.quantity}\n"
        f"Entry: {params.entry_price}\n"
        f"Notional: ~{notional:.2f} USDT\n"
        f"SL: {params.stop_loss}\n"
        f"TP: {params.take_profit}"
    )
    send(msg, kind="trade")


def notify_emergency_close(count: int) -> None:
    if count <= 0:
        return
    send(
        f"<b>⚠ EMERGENCY CLOSE</b>\n{count} position(s) closed — liquidation risk",
        kind="emergency",
    )


def notify_daily_summary(summary: dict) -> None:
    day_pnl = summary.get("day_pnl", 0.0)
    day_pct = summary.get("day_pnl_pct", 0.0)
    total_pnl = summary.get("total_pnl", 0.0)
    total_pct = summary.get("total_pnl_pct", 0.0)
    bal = summary.get("current_balance", 0.0)
    trades_today = summary.get("today_trade_count", 0)
    msg = (
        f"<b>Daily summary</b>\n"
        f"Balance: {bal:.2f} USDT\n"
        f"Today: {day_pnl:+.2f} USDT ({day_pct:+.2f}%)\n"
        f"Total: {total_pnl:+.2f} USDT ({total_pct:+.2f}%)\n"
        f"Trades today: {trades_today}"
    )
    send(msg, kind="daily")


# ── Hybrid mode notifications ──────────────────────────────────────────────────

def notify_hybrid_buy(sig, params) -> None:
    """A BUY recommendation in hybrid mode — you place this manually on Binance."""
    arrow = "🟢 LONG" if sig.direction == "long" else "🔴 SHORT"
    notional = params.quantity * params.entry_price
    margin = notional / max(params.leverage, 1)
    conf = getattr(sig, "confidence", "?")
    strat = getattr(sig, "strategy", "?")
    reg = getattr(sig, "regime", "?")
    conf_emoji = "🔥" if conf == "A" else "⚡" if conf == "B" else "❄️"
    scale_note = " | Scale-out: 50% TP1 + 50% TP2" if getattr(params, "scale_out", False) else ""
    msg = (
        f"<b>🛒 BUY SIGNAL — place this manually</b>\n"
        f"{arrow} <b>{params.symbol}</b>  {conf_emoji} Grade {conf}\n"
        f"Score: {sig.score:+d}  |  Strategy: {strat}\n"
        f"Regime: {reg}{scale_note}\n"
        f"<b>Leverage: {params.leverage}x</b>\n"
        f"<b>Quantity: {params.quantity}</b>\n"
        f"Entry (market ~): {params.entry_price:.6f}\n"
        f"Margin needed: ~{margin:.2f} USDT\n"
        f"Trailing SL: {params.trailing_callback_pct:.2f}%\n"
        f"TP: {params.take_profit:.6f}\n\n"
        f"<i>Open this position on Binance. The bot will detect it, attach the "
        f"stop-loss / take-profit automatically, and tell you when to sell. "
        f"It will NOT send another buy until this one closes.</i>"
    )
    send(msg, kind=f"hybrid_buy:{params.symbol}|{sig.direction}")


def notify_hybrid_entry_detected(symbol: str, side: str, entry: float, qty: float) -> None:
    msg = (
        f"<b>✅ ENTRY DETECTED — {side.upper()} {symbol}</b>\n"
        f"Entry: {entry:.6f}   Qty: {qty}\n"
        f"Stop-loss & take-profit attached on the exchange.\n"
        f"<i>You're protected even if your machine goes offline. "
        f"I'll message you when it's time to sell.</i>"
    )
    send(msg, kind=f"hybrid_entry:{symbol}")


def notify_hybrid_sell(symbol: str, side: str, reason: str, grace_seconds: int) -> None:
    msg = (
        f"<b>🔔 TIME TO SELL — {side.upper()} {symbol}</b>\n"
        f"Reason: {reason.replace('_', ' ')}\n\n"
        f"<b>Close it now on Binance.</b>\n"
        f"<i>If you don't within {grace_seconds}s, the bot will close it for you "
        f"at market.</i>"
    )
    send(msg, kind=f"hybrid_sell:{symbol}")


def notify_hybrid_closed(symbol: str, side: str, reason: str, realized_usdt: float) -> None:
    emoji = "✅" if realized_usdt > 0 else ("🛑" if realized_usdt < 0 else "➖")
    msg = (
        f"<b>{emoji} POSITION CLOSED — {side.upper()} {symbol}</b>\n"
        f"How: {reason.replace('_', ' ')}\n"
        f"<b>Realized P&L: {realized_usdt:+.2f} USDT</b>\n"
        f"<i>Scanning for the next setup.</i>"
    )
    send(msg, kind=f"hybrid_closed:{symbol}")


def notify_hybrid_expired(symbol: str, side: str) -> None:
    msg = (
        f"<b>⏳ SIGNAL EXPIRED — {side.upper()} {symbol}</b>\n"
        f"<i>You didn't open it in time, so I'm standing down and looking for a "
        f"fresh setup. No harm done.</i>"
    )
    send(msg, kind=f"hybrid_expired:{symbol}")


def notify_hybrid_daily(ist_date: str, realized_usdt: float, trade_count: int,
                        wins: int, balance: float) -> None:
    emoji = "📈" if realized_usdt > 0 else ("📉" if realized_usdt < 0 else "➖")
    losses = max(trade_count - wins, 0)
    msg = (
        f"<b>{emoji} Daily P&L — {ist_date} (IST)</b>\n"
        f"Realized: {realized_usdt:+.2f} USDT\n"
        f"Trades: {trade_count}  (W {wins} / L {losses})\n"
        f"Wallet balance: {balance:.2f} USDT"
    )
    # Use a date-keyed kind so the 5s default rate limit never blocks it.
    send(msg, kind=f"hybrid_daily:{ist_date}")


def notify_error(message: str) -> None:
    send(f"<b>Bot error</b>\n{message[:500]}", kind="error")


def notify_heartbeat(balance: float, open_count: int) -> None:
    send(
        f"Heartbeat: balance={balance:.2f} USDT, open={open_count}",
        kind="heartbeat",
    )
