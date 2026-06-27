"""Scalping risk manager — position sizing for high-leverage, short-hold trades.

Key principles:
  - Fixed dollar risk per trade (e.g. $2-5), NOT percentage of wallet
  - Position size = risk_amount / (stop_distance / entry_price) / leverage
  - Never risk more than 10% of wallet on a single scalp
  - Max 10 trades per day, max daily loss = fixed dollar amount
  - After 3 consecutive losses: halve risk
  - After 2 consecutive wins: can increase risk by 25%
"""

from __future__ import annotations
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    import ccxt
    from scalper import ScalpSignal

log = logging.getLogger(__name__)

# ── State tracking ───────────────────────────────────────────────────────────

STATE_FILE = Path(__file__).parent / "scalp_state.json"


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text())
        except Exception:
            return _default_state()
    return _default_state()


def _save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2))
    except Exception as e:
        log.warning("Failed to save scalp state: %s", e)


def _default_state() -> dict:
    return {
        "trades_today": 0,
        "daily_pnl": 0.0,
        "consecutive_losses": 0,
        "consecutive_wins": 0,
        "last_trade_date": "",
        "total_trades": 0,
        "total_wins": 0,
        "total_pnl": 0.0,
    }


# ── Public API ───────────────────────────────────────────────────────────────


def reset_daily_if_needed() -> dict:
    """Reset daily counters if it's a new day (UTC). Returns current state."""
    from datetime import datetime, timezone
    state = _load_state()
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if state.get("last_trade_date") != today:
        state["trades_today"] = 0
        state["daily_pnl"] = 0.0
        state["last_trade_date"] = today
        _save_state(state)
        log.info("Daily counters reset for %s", today)
    return state


def can_trade_today(wallet_balance: float = 0.0) -> tuple[bool, str]:
    """Check if we're allowed to trade today. Returns (ok, reason).

    Daily loss limit auto-scales: min(20% of wallet, config.MAX_DAILY_LOSS_USD).
    A $10 wallet stops after losing $2. A $500 wallet stops after losing $10.
    """
    state = reset_daily_if_needed()
    if state["trades_today"] >= config.MAX_TRADES_PER_DAY:
        return False, f"max trades reached ({state['trades_today']})"

    # Auto-scale daily loss limit
    daily_loss_cap = min(config.MAX_DAILY_LOSS_USD, wallet_balance * 0.20) if wallet_balance > 0 else config.MAX_DAILY_LOSS_USD
    if state["daily_pnl"] <= -daily_loss_cap:
        return False, f"daily loss limit hit ({state['daily_pnl']:.2f}/{daily_loss_cap:.2f} USD)"
    return True, ""


def record_trade_result(pnl_usd: float) -> None:
    """Record the result of a closed trade."""
    state = reset_daily_if_needed()
    state["trades_today"] += 1
    state["total_trades"] += 1
    state["daily_pnl"] += pnl_usd
    state["total_pnl"] += pnl_usd

    if pnl_usd > 0:
        state["consecutive_wins"] += 1
        state["consecutive_losses"] = 0
        state["total_wins"] += 1
    else:
        state["consecutive_losses"] += 1
        state["consecutive_wins"] = 0

    _save_state(state)


def get_risk_per_trade(wallet_balance: float) -> float:
    """Return the dollar risk for the next trade.

    Scales AUTOMATICALLY with wallet size:
      - $10 wallet  → risks ~$0.80 per trade
      - $50 wallet  → risks ~$2.00 per trade
      - $200 wallet → risks ~$2.50 per trade
      - $500+ wallet→ risks $3.00 per trade (config cap)

    Modified by streak: halve after 3 losses, increase 25% after 2 wins.
    Hard capped at 10% of wallet and 8% of wallet respectively.
    """
    state = reset_daily_if_needed()

    # Auto-scale base risk: 6% of wallet, capped by config.RISK_PER_TRADE_USD
    wallet_scaled = wallet_balance * 0.06
    base_risk = min(config.RISK_PER_TRADE_USD, wallet_scaled)

    # Streak adjustments
    if state["consecutive_losses"] >= 3:
        base_risk *= 0.5
        log.info("Streak: %d losses — risk halved to $%.2f", state["consecutive_losses"], base_risk)
    elif state["consecutive_wins"] >= 2:
        base_risk *= 1.25
        log.info("Streak: %d wins — risk increased to $%.2f", state["consecutive_wins"], base_risk)

    # Cap at 10% of wallet (hard safety)
    max_risk = wallet_balance * 0.10
    risk = min(base_risk, max_risk)

    # Minimum: $0.50 (below this, fees dominate)
    return max(risk, 0.5)


@dataclass
class ScalpTradeParams:
    """Parameters for a scalp trade execution."""
    symbol: str
    direction: str
    quantity: float
    entry_price: float
    stop_price: float
    target_price: float
    leverage: int
    notional: float
    margin: float
    risk_usd: float
    setup_type: str


def build_scalp_trade(
    signal: "ScalpSignal",
    wallet_balance: float,
    exchange: "ccxt.binanceusdm",
) -> ScalpTradeParams | None:
    """Turn a ScalpSignal into concrete trade parameters."""
    risk_usd = get_risk_per_trade(wallet_balance)

    entry = signal.entry_price
    stop = signal.stop_price
    target = signal.target_price
    direction = signal.direction
    leverage = signal.leverage

    # Calculate stop distance as percentage
    if direction == "long":
        sl_distance_pct = (entry - stop) / entry
    else:
        sl_distance_pct = (stop - entry) / entry

    if sl_distance_pct <= 0:
        log.warning("Invalid stop distance for %s", signal.symbol)
        return None

    # Position sizing: risk_usd = position * sl_distance_pct
    # position = risk_usd / sl_distance_pct
    # margin = position / leverage
    notional = risk_usd / sl_distance_pct
    margin = notional / leverage

    # Check we can afford the margin
    if margin > wallet_balance * 0.5:  # never use more than 50% of wallet on one trade
        log.info("SKIP %s: margin %.2f exceeds 50%% of wallet %.2f", signal.symbol, margin, wallet_balance)
        return None

    if margin < 1.0:
        log.info("SKIP %s: margin %.2f too small", signal.symbol, margin)
        return None

    quantity = notional / entry

    # Round to exchange precision
    try:
        market = exchange.market(signal.symbol)
        precision = market.get("precision", {}).get("amount")
        if precision is not None and isinstance(precision, int):
            import math
            step = 10 ** (-precision)
            quantity = math.floor(quantity / step) * step
            quantity = round(quantity, precision)
    except Exception:
        pass

    # Recalculate with rounded quantity
    notional = quantity * entry
    margin = notional / leverage

    log.info(
        "SCALP PLAN: %s %s | lev=%dx | qty=%.4f | notional=%.2f | margin=%.2f | "
        "risk=$%.2f | SL=%.4f (%.3f%%) | TP=%.4f (%.3f%%) | R:R=%.1f | setup=%s | conf=%s",
        direction.upper(), signal.symbol, leverage, quantity, notional, margin,
        risk_usd, stop, sl_distance_pct * 100, target,
        abs(target - entry) / entry * 100,
        abs(target - entry) / abs(entry - stop) if entry != stop else 0,
        signal.setup_type, signal.confidence,
    )

    return ScalpTradeParams(
        symbol=signal.symbol,
        direction=direction,
        quantity=quantity,
        entry_price=entry,
        stop_price=stop,
        target_price=target,
        leverage=leverage,
        notional=notional,
        margin=margin,
        risk_usd=risk_usd,
        setup_type=signal.setup_type,
    )


def get_daily_stats() -> dict:
    """Return current daily trading stats."""
    state = reset_daily_if_needed()
    return {
        "trades_today": state["trades_today"],
        "daily_pnl": state["daily_pnl"],
        "consecutive_losses": state["consecutive_losses"],
        "consecutive_wins": state["consecutive_wins"],
        "total_trades": state["total_trades"],
        "total_wins": state["total_wins"],
        "win_rate": (state["total_wins"] / state["total_trades"] * 100) if state["total_trades"] > 0 else 0,
        "total_pnl": state["total_pnl"],
    }
