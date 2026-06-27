"""Risk manager — decides leverage, position size, stop-loss, and take-profit."""

from __future__ import annotations
import logging
import math
from dataclasses import dataclass

import config
from signals import Signal

log = logging.getLogger(__name__)


@dataclass
class TradeParams:
    symbol: str
    direction: str       # "long" | "short"
    leverage: int
    quantity: float      # in base asset
    entry_price: float
    stop_loss: float     # static SL price (used when SL_MODE == "atr")
    take_profit: float   # TP price
    trailing_callback_pct: float | None = None  # populated when SL_MODE == "trailing"


def calculate_leverage_atr(atr_pct: float) -> int:
    """ATR-based leverage: higher volatility → lower leverage."""
    if atr_pct <= 0:
        return config.MIN_LEVERAGE
    raw = 1.0 / (atr_pct * config.SL_ATR_MULTIPLIER * 10)
    return max(config.MIN_LEVERAGE, min(config.MAX_LEVERAGE, int(round(raw))))


def calculate_leverage_tiered(total_balance: float) -> int:
    """Tiered leverage by wallet size. Hard-capped by MAX_LEVERAGE."""
    for threshold, lev in config.LEVERAGE_TIERS:
        if total_balance < threshold:
            return min(lev, config.MAX_LEVERAGE)
    return config.MIN_LEVERAGE


def calculate_leverage(atr_pct: float, total_balance: float) -> int:
    if config.LEVERAGE_MODE == "tiered":
        return calculate_leverage_tiered(total_balance)
    return calculate_leverage_atr(atr_pct)


def _exit_prices(direction: str, entry: float, atr: float) -> tuple[float, float]:
    """Compute (stop_loss, take_profit) prices based on configured modes.

    For trailing-stop mode the returned SL is an advisory "reference" price the
    caller can log; the actual SL is attached by Binance as a TRAILING_STOP_MARKET.
    """
    # Take-profit
    if config.TP_MODE == "fixed":
        tp_dist = entry * config.TP_FIXED_PCT
    else:
        tp_dist = atr * config.TP_ATR_MULTIPLIER

    # Stop-loss reference distance (for logging / ATR mode)
    if config.SL_MODE == "trailing":
        sl_dist = entry * (config.TSL_CALLBACK_PCT / 100.0)
    else:
        sl_dist = atr * config.SL_ATR_MULTIPLIER

    if direction == "long":
        return max(entry - sl_dist, 0.0), max(entry + tp_dist, 0.0)
    return max(entry + sl_dist, 0.0), max(entry - tp_dist, 0.0)


def _risk_sized_notional(
    total_balance: float, atr: float, price: float
) -> float:
    """Position notional sized so a stop-loss hit = RISK_PER_TRADE of wallet."""
    risk_usdt = total_balance * config.RISK_PER_TRADE
    if config.SL_MODE == "trailing":
        sl_distance = price * (config.TSL_CALLBACK_PCT / 100.0)
    else:
        sl_distance = atr * config.SL_ATR_MULTIPLIER
    if sl_distance <= 0:
        return 0.0
    return risk_usdt / (sl_distance / price)


def _margin_pct_notional(total_balance: float, leverage: int) -> float:
    """Position notional as POSITION_MARGIN_PCT of wallet × leverage."""
    return total_balance * config.POSITION_MARGIN_PCT * leverage


def build_trade(
    signal: Signal,
    total_balance: float,
    free_balance: float,
    exchange,
) -> TradeParams | None:
    """Turn a Signal into concrete TradeParams ready for order placement.

    Returns None if the trade is too small or risk checks fail.
    """
    if abs(signal.score) < config.MIN_SCORE_THRESHOLD:
        return None
    if signal.direction == "neutral":
        return None
    if total_balance < config.MIN_TRADING_BALANCE_USDT:
        log.warning("Balance %.2f USDT is below minimum — skipping", total_balance)
        return None
    if free_balance <= 0:
        log.info("No free margin available — skipping %s", signal.symbol)
        return None

    leverage = calculate_leverage(signal.atr_pct, total_balance)

    # Use the smaller of (risk-sized notional, margin-% notional) so whichever
    # rule is stricter wins. This keeps risk per trade bounded AND prevents
    # the position from growing unreasonably large when volatility is very low.
    risk_notional = _risk_sized_notional(total_balance, signal.atr, signal.price)
    margin_notional = _margin_pct_notional(total_balance, leverage)
    position_usdt = min(risk_notional, margin_notional) if risk_notional > 0 else margin_notional

    # Cap by available free margin
    margin_cap = free_balance * leverage * 0.9
    if position_usdt > margin_cap:
        log.debug(
            "Position capped by free margin for %s: wanted %.2f, cap %.2f",
            signal.symbol, position_usdt, margin_cap,
        )
        position_usdt = margin_cap

    if position_usdt <= 0:
        log.info("SKIP %s: computed position size is zero", signal.symbol)
        return None

    quantity = position_usdt / signal.price

    market = exchange.market(signal.symbol)
    precision = market.get("precision", {}).get("amount")
    min_qty = market.get("limits", {}).get("amount", {}).get("min", 0)
    min_cost = market.get("limits", {}).get("cost", {}).get("min", 0)

    if precision is not None:
        step = 10 ** (-precision) if isinstance(precision, int) else precision
        quantity = math.floor(quantity / step) * step
        quantity = round(quantity, precision if isinstance(precision, int) else 8)

    notional = quantity * signal.price
    if quantity <= 0 or quantity < (min_qty or 0):
        log.info(
            "SKIP %s: quantity %.8f below exchange min %.8f "
            "(wallet too small for this pair's lot size)",
            signal.symbol, quantity, (min_qty or 0),
        )
        return None
    if notional < (min_cost or 0):
        log.info(
            "SKIP %s: notional %.2f USDT below exchange min %.2f "
            "(need a larger wallet or higher-leverage pair)",
            signal.symbol, notional, (min_cost or 0),
        )
        return None

    stop_loss, take_profit = _exit_prices(signal.direction, signal.price, signal.atr)
    trailing_cb = config.TSL_CALLBACK_PCT if config.SL_MODE == "trailing" else None

    log.info(
        "Trade plan: %s %s | lev=%dx | qty=%.6f | notional~%.2f USDT | "
        "entry~%.4f | SL=%.4f (%s) | TP=%.4f (%s)",
        signal.direction.upper(), signal.symbol, leverage, quantity, notional,
        signal.price,
        stop_loss, ("TRAIL " + str(config.TSL_CALLBACK_PCT) + "%") if trailing_cb else "ATR",
        take_profit, "FIXED " + str(config.TP_FIXED_PCT * 100) + "%" if config.TP_MODE == "fixed" else "ATR",
    )
    return TradeParams(
        symbol=signal.symbol,
        direction=signal.direction,
        leverage=leverage,
        quantity=quantity,
        entry_price=signal.price,
        stop_loss=stop_loss,
        take_profit=take_profit,
        trailing_callback_pct=trailing_cb,
    )
