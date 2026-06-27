"""Order execution — places market entries with SL/TP, manages open positions."""

from __future__ import annotations
import logging
import time
from typing import TYPE_CHECKING

import config
import notifier
import tracking
from risk import TradeParams

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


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


def set_leverage(exchange: "ccxt.binanceusdm", symbol: str, leverage: int) -> None:
    """Set leverage for the given symbol. Silently ignores errors (already set, etc.)."""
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


def execute_trade(exchange: "ccxt.binanceusdm", params: TradeParams) -> bool:
    """Place a market order with stop-loss and take-profit.

    Returns True if the entry order succeeded.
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

    _place_stop_loss(exchange, params)
    _place_take_profit(exchange, params)

    tracking.log_trade_open(params)
    notifier.notify_trade_open(params)
    return True


def _place_stop_loss(exchange: "ccxt.binanceusdm", params: TradeParams) -> None:
    """Attach a stop-loss to the open position.

    If SL_MODE == "trailing" we use Binance's native TRAILING_STOP_MARKET with
    a callback rate. Otherwise we place a static STOP_MARKET at params.stop_loss.
    """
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
            "SL order FAILED for %s: %s — position has no stop-loss, "
            "consider closing manually",
            params.symbol, e,
        )


def _place_take_profit(exchange: "ccxt.binanceusdm", params: TradeParams) -> None:
    """Attach a take-profit to the open position."""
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
        log.warning("TP order failed for %s: %s — manual TP recommended", params.symbol, e)


def attach_exits(exchange: "ccxt.binanceusdm", params: TradeParams) -> None:
    """Attach stop-loss + take-profit to an already-open position.

    Used by hybrid mode after detecting a manually-placed entry. Reuses the
    same SL/TP placement logic as execute_trade so exchange-side exits behave
    identically whether the bot or the user opened the position.
    """
    set_leverage(exchange, params.symbol, params.leverage)
    _place_stop_loss(exchange, params)
    _place_take_profit(exchange, params)


def market_close_symbol(exchange: "ccxt.binanceusdm", symbol: str) -> bool:
    """Close the open position on `symbol` at market and cancel its resting orders.

    Returns True if a position was found and a close order was sent.
    """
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

    # Clean up any resting SL/TP so they don't linger as orphaned reduceOnly orders.
    try:
        exchange.cancel_all_orders(symbol)
    except Exception as e:
        log.debug("cancel_all_orders note for %s: %s", symbol, e)
    return True


def check_liquidation_danger(
    exchange: "ccxt.binanceusdm",
) -> list[dict]:
    """Return any open positions whose liquidation price is within the danger band.

    Uses `LIQUIDATION_DANGER_PCT` from config (default 5%). The caller can
    decide whether to flatten these positions immediately.
    """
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


def emergency_close_if_near_liquidation(exchange: "ccxt.binanceusdm") -> int:
    """Close any positions dangerously close to liquidation. Returns the count closed."""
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
