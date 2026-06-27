"""Risk manager — decides leverage, position size, stop-loss, and take-profit.

Enhanced with:
  - Regime-aware leverage caps
  - Kelly-inspired position sizing with safety fraction
  - Consecutive-loss streak protection
  - Dynamic trailing stops (volatility + regime adjusted)
  - Confidence-based margin allocation (A vs B signals)
"""

from __future__ import annotations
import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    import ccxt
    from signals import Signal

log = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════════
#  Data classes
# ═══════════════════════════════════════════════════════════════════════════════


@dataclass
class TradeParams:
    """Concrete order parameters ready for execution."""

    symbol: str
    direction: str                # "long" | "short"
    leverage: int
    quantity: float               # in base asset
    entry_price: float
    stop_loss: float              # static SL price (used when SL_MODE == "atr")
    take_profit: float            # TP price
    trailing_callback_pct: float | None = None
    # New fields for enhanced risk system
    confidence: str = "B"         # "A" | "B" | "C"
    regime: str = "weak_trend"
    scale_out: bool = False       # whether to use partial TP
    tp_first_pct: float = 0.0
    tp_second_pct: float = 0.0
    partial_size_1: float = 0.0
    partial_size_2: float = 0.0


# ═══════════════════════════════════════════════════════════════════════════════
#  Leverage
# ═══════════════════════════════════════════════════════════════════════════════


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
    """Dispatch to the configured leverage mode."""
    if config.LEVERAGE_MODE == "tiered":
        return calculate_leverage_tiered(total_balance)
    return calculate_leverage_atr(atr_pct)


def calculate_regime_leverage(regime: str, atr_pct: float) -> int:
    """Get leverage cap based on market regime, further refined by ATR."""
    base_cap = config.LEVERAGE_BY_REGIME.get(regime, config.MAX_LEVERAGE)
    # Reduce leverage when volatility is very high
    if atr_pct > 0.05:  # > 5% ATR
        base_cap = max(config.MIN_LEVERAGE, base_cap - 1)
    return min(base_cap, config.MAX_LEVERAGE)


# ═══════════════════════════════════════════════════════════════════════════════
#  Kelly position sizing
# ═══════════════════════════════════════════════════════════════════════════════


def kelly_position_size(
    win_rate: float = config.DEFAULT_WIN_RATE,
    avg_win_pct: float = config.DEFAULT_AVG_WIN_PCT,
    avg_loss_pct: float = config.DEFAULT_AVG_LOSS_PCT,
    confidence: str = "B",
    kelly_fraction: float = config.KELLY_FRACTION,
) -> float:
    """Compute position size as fraction of allocated capital using quarter-Kelly.

    Kelly = W - (1-W)/R  where  R = avg_win / avg_loss
    Returns a value clamped to [0.05, 0.50].
    """
    if avg_loss_pct <= 0:
        return 0.5
    R = avg_win_pct / avg_loss_pct
    if R <= 0:
        return 0.05
    kelly = win_rate - ((1 - win_rate) / R)
    kelly = max(0.05, min(kelly, 0.5))
    conf_mult = 1.0 if confidence == "A" else 0.6
    return kelly * kelly_fraction * conf_mult


# ═══════════════════════════════════════════════════════════════════════════════
#  Streak protection
# ═══════════════════════════════════════════════════════════════════════════════


def get_consecutive_losses() -> int:
    """Read trade history and count consecutive losses at the tail."""
    try:
        import tracking
        trades = tracking.read_trades()
        if not trades:
            return 0
        losses = 0
        for t in reversed(trades):
            pnl = float(t.get("realized_pnl", 0) or t.get("pnl_usdt", 0) or 0)
            if pnl <= 0:
                losses += 1
            else:
                break
        return losses
    except Exception:
        return 0


def apply_streak_adjustment(base_size: float) -> float:
    """Reduce position size after consecutive losses."""
    losses = get_consecutive_losses()
    if losses >= config.MAX_CONSECUTIVE_LOSSES:
        reduction = config.SIZE_REDUCTION_AFTER_STREAK ** (losses // config.MAX_CONSECUTIVE_LOSSES)
        return base_size * reduction
    return base_size


# ═══════════════════════════════════════════════════════════════════════════════
#  Confidence & regime helpers
# ═══════════════════════════════════════════════════════════════════════════════


def calculate_confidence_margin_pct(confidence: str) -> float:
    """Return the position-margin percentage based on signal confidence."""
    if confidence == "A":
        return config.POSITION_MARGIN_PCT_A
    elif confidence == "B":
        return config.POSITION_MARGIN_PCT_B
    return config.POSITION_MARGIN_PCT


def calculate_dynamic_trailing_stop(
    atr_pct: float,
    regime: str,
    confidence: str,
) -> float:
    """Compute trailing stop callback percentage.

    Formula: ATR% × TSL_ATR_MULTIPLIER × 100 × regime_mult × confidence_mult
    Clamped to [TSL_MIN_PCT, TSL_MAX_PCT].
    """
    base = atr_pct * config.TSL_ATR_MULTIPLIER * 100
    regime_mult = config.TSL_REGIME_MULT.get(regime, 1.0)
    conf_mult = 1.1 if confidence == "A" else 1.0
    return max(config.TSL_MIN_PCT, min(config.TSL_MAX_PCT, base * regime_mult * conf_mult))


# ═══════════════════════════════════════════════════════════════════════════════
#  Exit price helpers
# ═══════════════════════════════════════════════════════════════════════════════


def _exit_prices(direction: str, entry: float, atr: float) -> tuple[float, float]:
    """Compute (stop_loss, take_profit) prices based on configured modes."""
    if config.TP_MODE == "fixed":
        tp_dist = entry * config.TP_FIXED_PCT
    else:
        tp_dist = atr * config.TP_ATR_MULTIPLIER

    if config.SL_MODE == "trailing":
        sl_dist = entry * (config.TSL_CALLBACK_PCT / 100.0)
    else:
        sl_dist = atr * config.SL_ATR_MULTIPLIER

    if direction == "long":
        return max(entry - sl_dist, 0.0), max(entry + tp_dist, 0.0)
    return max(entry + sl_dist, 0.0), max(entry - tp_dist, 0.0)


# ═══════════════════════════════════════════════════════════════════════════════
#  Position sizing helpers
# ═══════════════════════════════════════════════════════════════════════════════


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


def _margin_pct_notional(total_balance: float, leverage: int, margin_pct: float | None = None) -> float:
    """Position notional as margin_pct of wallet × leverage."""
    pct = margin_pct if margin_pct is not None else config.POSITION_MARGIN_PCT
    return total_balance * pct * leverage


# ═══════════════════════════════════════════════════════════════════════════════
#  Main entry — build_trade
# ═══════════════════════════════════════════════════════════════════════════════


def build_trade(
    signal: "Signal",
    total_balance: float,
    free_balance: float,
    exchange: "ccxt.binanceusdm",
    win_rate: float = config.DEFAULT_WIN_RATE,
    avg_win_pct: float = config.DEFAULT_AVG_WIN_PCT,
    avg_loss_pct: float = config.DEFAULT_AVG_LOSS_PCT,
) -> TradeParams | None:
    """Turn a Signal into concrete TradeParams ready for order placement.

    Returns None if the trade is too small or risk checks fail.
    Uses regime-aware leverage, Kelly-inspired sizing, confidence-based margins,
    and streak protection.
    """
    confidence = getattr(signal, "confidence", "B")
    regime_name = getattr(signal, "regime", "weak_trend")

    if abs(signal.score) < config.MIN_SCORE_THRESHOLD:
        return None
    if signal.direction == "neutral":
        return None
    if confidence == "C":
        log.info("SKIP %s: C-grade confidence — too weak", signal.symbol)
        return None
    if total_balance < config.MIN_TRADING_BALANCE_USDT:
        log.warning("Balance %.2f USDT is below minimum — skipping", total_balance)
        return None
    if free_balance <= 0:
        log.info("No free margin available — skipping %s", signal.symbol)
        return None

    # ── Leverage ─────────────────────────────────────────────────────────────
    leverage = calculate_regime_leverage(regime_name, signal.atr_pct)

    # ── Position sizing: three-bar min ──────────────────────────────────────
    # 1. Risk-sized
    risk_notional = _risk_sized_notional(total_balance, signal.atr, signal.price)
    # 2. Margin-sized (confidence-based)
    margin_pct = calculate_confidence_margin_pct(confidence)
    margin_notional = _margin_pct_notional(total_balance, leverage, margin_pct)
    # 3. Kelly-sized
    kelly_fraction = kelly_position_size(win_rate, avg_win_pct, avg_loss_pct, confidence)
    kelly_notional = total_balance * kelly_fraction

    # Take the MINIMUM of all three (most restrictive wins)
    position_usdt = min(risk_notional, margin_notional, kelly_notional)

    # Apply streak adjustment
    position_usdt = apply_streak_adjustment(position_usdt)

    log.debug(
        "Sizing %s: risk=%.2f margin=%.2f kelly=%.2f → chosen=%.2f",
        signal.symbol, risk_notional, margin_notional, kelly_notional, position_usdt,
    )

    # ── Cap by available free margin ─────────────────────────────────────────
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

    # ── Exchange precision & minimums ────────────────────────────────────────
    try:
        market = exchange.market(signal.symbol)
    except Exception:
        log.warning("Could not fetch market info for %s", signal.symbol)
        return None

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
            "SKIP %s: quantity %.8f below exchange min %.8f",
            signal.symbol, quantity, (min_qty or 0),
        )
        return None
    if notional < (min_cost or 0):
        log.info(
            "SKIP %s: notional %.2f USDT below exchange min %.2f",
            signal.symbol, notional, (min_cost or 0),
        )
        return None

    # ── Exit prices ──────────────────────────────────────────────────────────
    stop_loss, take_profit = _exit_prices(signal.direction, signal.price, signal.atr)

    # Dynamic trailing stop
    trailing_cb = calculate_dynamic_trailing_stop(signal.atr_pct, regime_name, confidence)

    # Partial TP setup for A-grade signals
    scale_out = False
    tp_first = 0.0
    tp_second = 0.0
    partial_1 = 0.0
    partial_2 = 0.0
    if confidence == "A" and config.TP_SCALE_OUT:
        scale_out = True
        tp_first = config.TP_FIRST_PCT
        tp_second = config.TP_SECOND_PCT
        half = quantity / 2
        if precision is not None:
            partial_1 = math.floor(half / step) * step if 'step' in dir() else half
            partial_1 = round(partial_1, precision if isinstance(precision, int) else 8)
        else:
            partial_1 = half
        partial_2 = round(quantity - partial_1, precision if isinstance(precision, int) else 8)

    log.info(
        "Trade plan: %s %s | lev=%dx | qty=%.6f | notional~%.2f USDT | "
        "entry~%.4f | SL=%.4f (trail %.2f%%) | TP=%.4f | conf=%s | strat=%s | regime=%s",
        signal.direction.upper(), signal.symbol, leverage, quantity, notional,
        signal.price, stop_loss, trailing_cb, take_profit,
        confidence, getattr(signal, "strategy", "?"), regime_name,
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
        confidence=confidence,
        regime=regime_name,
        scale_out=scale_out,
        tp_first_pct=tp_first,
        tp_second_pct=tp_second,
        partial_size_1=partial_1,
        partial_size_2=partial_2,
    )
