"""Order execution — places market entries with SL/TP, manages open positions.

Enhanced with:
  - Partial take-profits (scale out at TP1 and TP2)
  - Momentum exhaustion early exit detection
  - Time-based exits for non-performing positions
  - Dynamic trailing stops
"""

from __future__ import annotations
import logging
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING

import config
import notifier
import tracking
from risk import TradeParams

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


# ── Position queries ─────────────────────────────────────────────────────────


def get_open_positions(exchange: "ccxt.binanceusdm") -> list[dict]:
    """Return all currently open futures positions (non-zero size)."""
    try:
        positions = exchange.fetch_positions()
        return [
            p for p in positions
            if abs(float(p.get("contracts", 0) or 0)) > 0
        ]
    except Exception as e:
        log.error("Failed to fetch positions: %s", e)
        return []


def get_open_symbols(exchange: "ccxt.binanceusdm") -> set[str]:
    """Return the set of symbols that already have an open position."""
    return {p["symbol"] for p in get_open_positions(exchange)}


# ── Leverage & margin ────────────────────────────────────────────────────────


def set_leverage(exchange: "ccxt.binanceusdm", symbol: str, leverage: int) -> None:
    """Set leverage for the given symbol. Silently ignores errors."""
    try:
        exchange.set_leverage(leverage, symbol)
        log.debug("Leverage set to %dx for %s", leverage, symbol)
    except Exception as e:
        log.debug("set_leverage note for %s: %s", symbol, e)


def set_margin_mode(exchange: "ccxt.binanceusdm", symbol: str, mode: str = "isolated") -> None:
    """Set margin mode. Isolated is safer — losses don't bleed across positions."""
    try:
        exchange.set_margin_mode(mode, symbol)
        log.debug("Margin mode set to %s for %s", mode, symbol)
    except Exception as e:
        log.debug("set_margin_mode note for %s: %s", symbol, e)


# ═══════════════════════════════════════════════════════════════════════════════
#  Trade execution
# ═══════════════════════════════════════════════════════════════════════════════


def execute_trade(exchange: "ccxt.binanceusdm", params: TradeParams) -> bool:
    """Place a market order with stop-loss and take-profit.

    Backward-compatible — calls execute_trade_with_exits internally.
    """
    return execute_trade_with_exits(exchange, params)


def execute_trade_with_exits(exchange: "ccxt.binanceusdm", params: TradeParams) -> bool:
    """Enhanced entry with dynamic exits including partial TP for A-grade signals.

    If params.scale_out is True:
      - TP1: TAKE_PROFIT_MARKET for partial_size_1 at tp_first_pct
      - TP2: TAKE_PROFIT_MARKET for partial_size_2 at tp_second_pct
    Otherwise:
      - Single TP as before
    """
    side = "buy" if params.direction == "long" else "sell"

    set_margin_mode(exchange, params.symbol, "isolated")
    set_leverage(exchange, params.symbol, params.leverage)

    try:
        order = exchange.create_order(
            symbol=params.symbol,
            type="market",
            side=side,
            amount=params.quantity,
        )
        log.info(
            "ENTRY %s %s | qty=%.6f | orderId=%s",
            side.upper(), params.symbol, params.quantity, order.get("id"),
        )
    except Exception as e:
        log.error("Entry order FAILED for %s: %s", params.symbol, e)
        return False

    time.sleep(0.5)

    # Place stop-loss
    _place_stop_loss(exchange, params)

    # Place take-profit(s)
    if params.scale_out and params.partial_size_1 > 0:
        _place_partial_take_profits(exchange, params)
    else:
        _place_take_profit(exchange, params)

    tracking.log_trade_open(params)
    notifier.notify_trade_open(params)
    return True


# ── Stop-loss placement ──────────────────────────────────────────────────────


def _place_stop_loss(exchange: "ccxt.binanceusdm", params: TradeParams) -> None:
    """Attach a stop-loss to the open position."""
    close_side = "sell" if params.direction == "long" else "buy"

    if params.trailing_callback_pct is not None:
        try:
            exchange.create_order(
                symbol=params.symbol,
                type="TRAILING_STOP_MARKET",
                side=close_side,
                amount=params.quantity,
                params={
                    "callbackRate": params.trailing_callback_pct,
                    "reduceOnly": True,
                },
            )
            log.info(
                "Trailing SL placed for %s (callback %.2f%%)",
                params.symbol, params.trailing_callback_pct,
            )
        except Exception as e:
            log.warning(
                "Trailing SL failed for %s: %s — falling back to static SL",
                params.symbol, e,
            )
            _place_static_stop(exchange, params, close_side)
    else:
        _place_static_stop(exchange, params, close_side)


def _place_static_stop(
    exchange: "ccxt.binanceusdm", params: TradeParams, close_side: str
) -> None:
    try:
        exchange.create_order(
            symbol=params.symbol,
            type="STOP_MARKET",
            side=close_side,
            amount=params.quantity,
            params={
                "stopPrice": params.stop_loss,
                "reduceOnly": True,
            },
        )
        log.info("Static SL placed for %s at %.4f", params.symbol, params.stop_loss)
    except Exception as e:
        log.warning(
            "SL order FAILED for %s: %s — position has no stop-loss",
            params.symbol, e,
        )


# ── Take-profit placement ────────────────────────────────────────────────────


def _place_take_profit(exchange: "ccxt.binanceusdm", params: TradeParams) -> None:
    """Place a single take-profit order."""
    close_side = "sell" if params.direction == "long" else "buy"
    try:
        exchange.create_order(
            symbol=params.symbol,
            type="TAKE_PROFIT_MARKET",
            side=close_side,
            amount=params.quantity,
            params={
                "stopPrice": params.take_profit,
                "reduceOnly": True,
            },
        )
        log.info("TP placed for %s at %.4f", params.symbol, params.take_profit)
    except Exception as e:
        log.warning("TP order failed for %s: %s", params.symbol, e)


def _place_partial_take_profits(exchange: "ccxt.binanceusdm", params: TradeParams) -> None:
    """Place two scaled-out take-profit orders for A-grade signals."""
    close_side = "sell" if params.direction == "long" else "buy"

    # TP1 at first target (50% of position)
    tp1_price = params.entry_price * (1 + params.tp_first_pct) if params.direction == "long" \
        else params.entry_price * (1 - params.tp_first_pct)
    try:
        exchange.create_order(
            symbol=params.symbol,
            type="TAKE_PROFIT_MARKET",
            side=close_side,
            amount=params.partial_size_1,
            params={
                "stopPrice": round(tp1_price, 8),
                "reduceOnly": True,
            },
        )
        log.info("TP1 placed for %s: %.6f @ %.4f", params.symbol, params.partial_size_1, tp1_price)
    except Exception as e:
        log.warning("TP1 order failed for %s: %s", params.symbol, e)

    # TP2 at second target (remaining 50%)
    tp2_price = params.entry_price * (1 + params.tp_second_pct) if params.direction == "long" \
        else params.entry_price * (1 - params.tp_second_pct)
    try:
        exchange.create_order(
            symbol=params.symbol,
            type="TAKE_PROFIT_MARKET",
            side=close_side,
            amount=params.partial_size_2,
            params={
                "stopPrice": round(tp2_price, 8),
                "reduceOnly": True,
            },
        )
        log.info("TP2 placed for %s: %.6f @ %.4f", params.symbol, params.partial_size_2, tp2_price)
    except Exception as e:
        log.warning("TP2 order failed for %s: %s", params.symbol, e)


# ── Attach exits to existing position (hybrid mode) ──────────────────────────


def attach_exits(exchange: "ccxt.binanceusdm", params: TradeParams) -> None:
    """Attach stop-loss + take-profit to an already-open position."""
    set_leverage(exchange, params.symbol, params.leverage)
    _place_stop_loss(exchange, params)
    if params.scale_out and params.partial_size_1 > 0:
        _place_partial_take_profits(exchange, params)
    else:
        _place_take_profit(exchange, params)


# ═══════════════════════════════════════════════════════════════════════════════
#  Position management — enhanced exits
# ═══════════════════════════════════════════════════════════════════════════════


def check_momentum_exhaustion(df_1h: pd.DataFrame, position_side: str) -> dict:
    """Check if momentum is exhausted for early exit.

    Only returns exhausted=True if the position is profitable
    (don't cut losers short).

    Returns {"exhausted": bool, "confidence": float, "direction": str}
    """
    try:
        import indicators
        result = indicators.exhaustion_signal(df_1h)
        if not result["exhausted"]:
            return result

        # Only act on exhaustion in our favor (our position direction is exhausted)
        if position_side == "long" and result["direction"] == "long":
            return result
        if position_side == "short" and result["direction"] == "short":
            return result

        return {"exhausted": False, "confidence": 0.0, "direction": "none"}
    except Exception as e:
        log.debug("exhaustion check failed: %s", e)
        return {"exhausted": False, "confidence": 0.0, "direction": "none"}


def check_time_exit(entry_time: datetime, current_time: datetime, pnl_pct: float) -> bool:
    """Check if position held too long without meaningful profit.

    Exits if held > MAX_HOLD_BARS and P&L < TIME_EXIT_MIN_PROFIT.
    """
    if entry_time is None or current_time is None:
        return False
    hours_held = (current_time - entry_time).total_seconds() / 3600
    if hours_held >= config.MAX_HOLD_BARS and pnl_pct < config.TIME_EXIT_MIN_PROFIT * 100:
        log.info(
            "TIME EXIT: held %.1fh, P&L %.2f%% < %.2f%% threshold",
            hours_held, pnl_pct, config.TIME_EXIT_MIN_PROFIT * 100,
        )
        return True
    return False


# ═══════════════════════════════════════════════════════════════════════════════
#  Position closing
# ═══════════════════════════════════════════════════════════════════════════════


def market_close_symbol(exchange: "ccxt.binanceusdm", symbol: str) -> bool:
    """Close the open position on `symbol` at market and cancel resting orders."""
    target = None
    for pos in get_open_positions(exchange):
        if pos.get("symbol") == symbol:
            target = pos
            break
    if target is None:
        return False

    size = abs(float(target.get("contracts", 0) or 0))
    side_str = target.get("side", "")
    close_side = "sell" if side_str == "long" else "buy"
    try:
        exchange.create_order(
            symbol=symbol,
            type="market",
            side=close_side,
            amount=size,
            params={"reduceOnly": True},
        )
        log.info("CLOSE %s %s size=%.6f", close_side, symbol, size)
    except Exception as e:
        log.error("market_close_symbol failed for %s: %s", symbol, e)
        return False

    try:
        exchange.cancel_all_orders(symbol)
    except Exception as e:
        log.debug("cancel_all_orders note for %s: %s", symbol, e)
    return True


def close_all_positions(exchange: "ccxt.binanceusdm") -> None:
    """Emergency: flatten every open position at market."""
    positions = get_open_positions(exchange)
    for pos in positions:
        symbol = pos["symbol"]
        size = abs(float(pos.get("contracts", 0) or 0))
        side_str = pos.get("side", "")
        close_side = "sell" if side_str == "long" else "buy"
        try:
            exchange.create_order(
                symbol=symbol,
                type="market",
                side=close_side,
                amount=size,
                params={"reduceOnly": True},
            )
            log.info("Closed position %s %s (size=%.6f)", close_side, symbol, size)
        except Exception as e:
            log.error("Failed to close %s: %s", symbol, e)


# ═══════════════════════════════════════════════════════════════════════════════
#  Liquidation safety
# ═══════════════════════════════════════════════════════════════════════════════


def check_liquidation_danger(exchange: "ccxt.binanceusdm") -> list[dict]:
    """Return any open positions whose liquidation price is within the danger band."""
    danger: list[dict] = []
    for pos in get_open_positions(exchange):
        try:
            liq = pos.get("liquidationPrice")
            mark = pos.get("markPrice") or pos.get("entryPrice")
            if liq is None or mark is None:
                continue
            liq = float(liq)
            mark = float(mark)
            if liq <= 0 or mark <= 0:
                continue
            distance = abs(mark - liq) / mark
            if distance <= config.LIQUIDATION_DANGER_PCT:
                log.warning(
                    "DANGER %s: liquidation %.4f is %.2f%% from mark %.4f",
                    pos.get("symbol"), liq, distance * 100, mark,
                )
                danger.append(pos)
        except Exception as e:
            log.debug("liquidation check failed for %s: %s", pos.get("symbol"), e)
    return danger


def emergency_close_if_near_liquidation(exchange: "ccxt.binanceusdm") -> int:
    """Close any positions dangerously close to liquidation. Returns count closed."""
    danger = check_liquidation_danger(exchange)
    if not danger:
        return 0
    log.warning("EMERGENCY: closing %d position(s) near liquidation", len(danger))
    notifier.notify_emergency_close(len(danger))
    for pos in danger:
        symbol = pos["symbol"]
        size = abs(float(pos.get("contracts", 0) or 0))
        side_str = pos.get("side", "")
        close_side = "sell" if side_str == "long" else "buy"
        try:
            exchange.create_order(
                symbol=symbol,
                type="market",
                side=close_side,
                amount=size,
                params={"reduceOnly": True},
            )
            log.warning("EMERGENCY-CLOSE %s %s size=%.6f", close_side, symbol, size)
        except Exception as e:
            log.error("EMERGENCY-CLOSE FAILED for %s: %s", symbol, e)
    return len(danger)
