"""Wallet manager — tracks balances, handles profit-to-spot transfers, drawdown checks."""

from __future__ import annotations
import datetime as _dt
import json
import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)

STATE_FILE = Path(__file__).parent / "state.json"


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return {}
    return {}


def _save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def get_futures_balance(exchange: "ccxt.binanceusdm") -> float:
    """Return total USDT balance in the futures wallet."""
    try:
        balance = exchange.fetch_balance({"type": "future"})
        usdt = balance.get("USDT", {})
        total = float(usdt.get("total", 0) or 0)
        return total
    except Exception as e:
        log.error("Failed to fetch futures balance: %s", e)
        return 0.0


def get_free_balance(exchange: "ccxt.binanceusdm") -> float:
    """Return available (free) USDT in the futures wallet."""
    try:
        balance = exchange.fetch_balance({"type": "future"})
        usdt = balance.get("USDT", {})
        return float(usdt.get("free", 0) or 0)
    except Exception as e:
        log.error("Failed to fetch free balance: %s", e)
        return 0.0


def record_initial_balance(balance: float) -> None:
    """Persist the starting balance so we can compute P&L later.

    Only records once, and only when the wallet has actually been funded
    (balance > 0). Prevents recording a 0 as the initial when the user
    hasn't funded the account yet.
    """
    if balance <= 0:
        return
    state = _load_state()
    if "initial_balance" not in state:
        state["initial_balance"] = balance
        _save_state(state)
        log.info("Recorded initial balance: %.2f USDT", balance)


def get_initial_balance() -> float:
    state = _load_state()
    return state.get("initial_balance", 0.0)


def check_daily_loss(current_balance: float) -> bool:
    """Return True if today's loss exceeds the daily limit.

    Today is defined as UTC midnight → next UTC midnight. The "day start"
    balance is recorded the first time this runs each UTC day.
    """
    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    state = _load_state()

    if state.get("daily_date") != today:
        state["daily_date"] = today
        state["daily_start_balance"] = current_balance
        _save_state(state)
        return False

    start = state.get("daily_start_balance", current_balance)
    if start <= 0:
        return False
    loss_pct = (start - current_balance) / start
    if loss_pct >= config.DAILY_LOSS_LIMIT:
        log.warning(
            "Daily loss %.1f%% exceeds limit (%.1f%%) — halting until UTC midnight",
            loss_pct * 100, config.DAILY_LOSS_LIMIT * 100,
        )
        return True
    return False


def check_drawdown(current_balance: float) -> bool:
    """Return True if the drawdown from peak exceeds the safety threshold."""
    state = _load_state()
    peak = state.get("peak_balance", current_balance)
    if current_balance > peak:
        state["peak_balance"] = current_balance
        _save_state(state)
        peak = current_balance
    drawdown = (peak - current_balance) / peak if peak > 0 else 0
    if drawdown >= config.MAX_DRAWDOWN_PERCENT:
        log.warning(
            "Drawdown %.1f%% exceeds limit (%.1f%%) — pausing trading",
            drawdown * 100, config.MAX_DRAWDOWN_PERCENT * 100,
        )
        return True
    return False


def maybe_transfer_profit(exchange: "ccxt.binanceusdm", current_balance: float) -> None:
    """If profit exceeds the threshold, move a portion to spot wallet for safety."""
    initial = get_initial_balance()
    if initial <= 0:
        return

    profit = current_balance - initial
    profit_pct = profit / initial

    if profit_pct < config.PROFIT_TRANSFER_THRESHOLD:
        return

    transfer_amount = profit * config.PROFIT_TRANSFER_PERCENT
    transfer_amount = round(transfer_amount, 2)

    if transfer_amount < 1.0:
        return

    try:
        exchange.transfer("USDT", transfer_amount, "future", "spot")
        log.info(
            "Transferred %.2f USDT profit to spot wallet (profit was %.1f%%)",
            transfer_amount, profit_pct * 100,
        )
        state = _load_state()
        state["initial_balance"] = current_balance - transfer_amount
        state["peak_balance"] = current_balance - transfer_amount
        _save_state(state)
    except Exception as e:
        log.warning("Profit transfer failed (may not be supported on testnet): %s", e)
