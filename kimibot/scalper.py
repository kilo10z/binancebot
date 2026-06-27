"""Scalping engine — detects quick momentum bursts on 1m/5m timeframes.

Designed for high-leverage scalping: 50-100x, tight stops (0.1-0.3%),
quick targets (0.3-1.0%), hold times of 30s-5min.

Entry triggers:
  1. 1m candle breakout — close above prior N-bar high with volume surge
  2. Momentum burst — 3+ consecutive 1m candles same direction + volume
  3. EMA9 bounce — price pulls back to EMA9 on 1m then resumes
  4. Volume spike breakout — 3x avg volume + directional close

Exit triggers:
  - Stop loss: 0.15-0.3% from entry (fixed)
  - Take profit: 0.5-1.0% from entry (fixed)
  - Time exit: 5 minutes max hold
  - Reversal: next 1m candle against position + volume
"""

from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
import ta

import config
import indicators

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


@dataclass
class ScalpSignal:
    """A scalping opportunity detected on short timeframes."""

    symbol: str
    direction: str           # "long" | "short"
    entry_price: float       # trigger price
    stop_price: float        # hard stop
    target_price: float      # take profit
    leverage: int            # 50-100x
    confidence: str          # "A" | "B" | "C"
    setup_type: str          # "breakout" | "momentum_burst" | "ema_bounce" | "volume_spike"
    bars_hold: int           # max 1m bars to hold
    details: dict            # breakdown


# ── Data fetching ────────────────────────────────────────────────────────────


def fetch_1m_candles(exchange: "ccxt.binanceusdm", symbol: str, limit: int = 60) -> pd.DataFrame:
    """Fetch 1-minute candles. Returns empty DataFrame on failure."""
    try:
        raw = exchange.fetch_ohlcv(symbol, "1m", limit=limit)
        if not raw or len(raw) < 20:
            return pd.DataFrame()
        df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
        return df
    except Exception as e:
        log.debug("1m fetch failed %s: %s", symbol, e)
        return pd.DataFrame()


def fetch_5m_candles(exchange: "ccxt.binanceusdm", symbol: str, limit: int = 30) -> pd.DataFrame:
    """Fetch 5-minute candles for trend context."""
    try:
        raw = exchange.fetch_ohlcv(symbol, "5m", limit=limit)
        if not raw or len(raw) < 10:
            return pd.DataFrame()
        df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
        df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
        return df
    except Exception as e:
        log.debug("5m fetch failed %s: %s", symbol, e)
        return pd.DataFrame()


# ── Indicator computation (1m-focused) ──────────────────────────────────────


def compute_scalp_indicators(df: pd.DataFrame) -> pd.DataFrame:
    """Add 1m-specific indicators to a candle DataFrame."""
    if df.empty or len(df) < 20:
        return df

    c = df["close"]
    h = df["high"]
    l = df["low"]
    v = df["volume"]

    df["ema9"] = ta.trend.ema_indicator(c, window=9)
    df["ema21"] = ta.trend.ema_indicator(c, window=21)
    df["rsi"] = ta.momentum.rsi(c, window=7)
    df["atr"] = ta.volatility.average_true_range(h, l, c, window=7)
    df["atr_pct"] = df["atr"] / c
    df["vol_sma10"] = ta.trend.sma_indicator(v, window=10)
    df["vol_ratio"] = v / df["vol_sma10"].replace(0, np.nan)
    df["bb_upper"] = ta.volatility.bollinger_hband(c, window=10, window_dev=1.5)
    df["bb_lower"] = ta.volatility.bollinger_lband(c, window=10, window_dev=1.5)

    # Consecutive bar direction
    df["bar_dir"] = np.where(c >= df["open"], 1, -1)
    df["consecutive"] = _consecutive_count(df["bar_dir"])

    # Body strength
    df["body"] = (c - df["open"]).abs()
    df["range"] = h - l
    df["body_pct"] = (df["body"] / df["range"].replace(0, np.nan)).fillna(0)

    return df


def _consecutive_count(series: pd.Series) -> pd.Series:
    """Count consecutive values in the same direction."""
    result = pd.Series(0, index=series.index, dtype=int)
    count = 0
    for i, val in enumerate(series):
        if i == 0 or pd.isna(val):
            count = 0 if pd.isna(val) else int(val)
        elif val == series.iloc[i - 1]:
            count += int(val)
        else:
            count = int(val)
        result.iloc[i] = count
    return result


# ── Signal detection ────────────────────────────────────────────────────────


def _detect_breakout(df: pd.DataFrame) -> dict:
    """Detect if price just broke above/below recent N-bar range with volume.
    Returns {"signal": "long"|"short"|"none", "strength": float, "level": float}
    """
    result = {"signal": "none", "strength": 0.0, "level": 0.0}
    if len(df) < 15:
        return result

    latest = df.iloc[-1]
    prev = df.iloc[-2]
    lookback = df.iloc[-10:-1]  # prior 9 bars

    close = float(latest["close"])
    prior_high = float(lookback["high"].max())
    prior_low = float(lookback["low"].min())
    vol_ratio = float(latest["vol_ratio"]) if not pd.isna(latest["vol_ratio"]) else 1.0

    # Long breakout: close above prior 9-bar high, volume > 2x
    if close > prior_high and float(prev["close"]) <= prior_high and vol_ratio >= 2.0:
        strength = min(vol_ratio / 4.0, 1.0)
        result = {"signal": "long", "strength": strength, "level": prior_high}
    # Short breakout
    elif close < prior_low and float(prev["close"]) >= prior_low and vol_ratio >= 2.0:
        strength = min(vol_ratio / 4.0, 1.0)
        result = {"signal": "short", "strength": strength, "level": prior_low}

    return result


def _detect_momentum_burst(df: pd.DataFrame) -> dict:
    """Detect 3+ consecutive candles in same direction with accelerating volume.
    Returns {"signal": "long"|"short"|"none", "strength": float}
    """
    result = {"signal": "none", "strength": 0.0}
    if len(df) < 10:
        return result

    latest = df.iloc[-1]
    consecutive = int(latest["consecutive"]) if not pd.isna(latest["consecutive"]) else 0
    vol_ratio = float(latest["vol_ratio"]) if not pd.isna(latest["vol_ratio"]) else 1.0
    body_pct = float(latest["body_pct"]) if not pd.isna(latest["body_pct"]) else 0.0

    # Need 3+ consecutive + volume surge + strong body
    if abs(consecutive) >= 3 and vol_ratio >= 2.5 and body_pct > 0.6:
        direction = "long" if consecutive > 0 else "short"
        strength = min((abs(consecutive) / 5.0) * (vol_ratio / 3.0), 1.0)
        result = {"signal": direction, "strength": strength}

    return result


def _detect_ema_bounce(df: pd.DataFrame) -> dict:
    """Detect price bouncing off EMA9 after a pullback.
    Returns {"signal": "long"|"short"|"none", "strength": float}
    """
    result = {"signal": "none", "strength": 0.0}
    if len(df) < 20:
        return result

    latest = df.iloc[-1]
    prev = df.iloc[-2]
    ema9 = latest["ema9"]
    close = float(latest["close"])
    prev_close = float(prev["close"])

    if pd.isna(ema9):
        return result

    # Long bounce: price touched/below EMA9, now closing above with bullish candle
    if close > float(ema9) and prev_close <= float(prev["ema9"]) and close > float(latest["open"]):
        result = {"signal": "long", "strength": 0.7}
    # Short bounce
    elif close < float(ema9) and prev_close >= float(prev["ema9"]) and close < float(latest["open"]):
        result = {"signal": "short", "strength": 0.7}

    return result


def _detect_volume_spike(df: pd.DataFrame) -> dict:
    """Detect massive volume spike (>4x avg) with directional close.
    Returns {"signal": "long"|"short"|"none", "strength": float}
    """
    result = {"signal": "none", "strength": 0.0}
    if len(df) < 15:
        return result

    latest = df.iloc[-1]
    vol_ratio = float(latest["vol_ratio"]) if not pd.isna(latest["vol_ratio"]) else 1.0
    body_pct = float(latest["body_pct"]) if not pd.isna(latest["body_pct"]) else 0.0

    if vol_ratio >= 4.0 and body_pct > 0.7:
        direction = "long" if float(latest["close"]) > float(latest["open"]) else "short"
        strength = min(vol_ratio / 6.0, 1.0)
        result = {"signal": direction, "strength": strength}

    return result


# ── 5m trend filter ──────────────────────────────────────────────────────────


def _trend_filter_5m(df_5m: pd.DataFrame) -> str:
    """Return 'up' | 'down' | 'neutral' based on 5m trend."""
    if df_5m.empty or len(df_5m) < 5:
        return "neutral"
    latest = df_5m.iloc[-1]
    ema9_5m = latest.get("ema9")
    if pd.isna(ema9_5m):
        return "neutral"
    close = float(latest["close"])
    if close > float(ema9_5m) * 1.002:
        return "up"
    if close < float(ema9_5m) * 0.998:
        return "down"
    return "neutral"


# ── Main entry: scan one symbol ──────────────────────────────────────────────


def scan_symbol(exchange: "ccxt.binanceusdm", symbol: str) -> ScalpSignal | None:
    """Scan a single symbol for scalping opportunities.

    Returns a ScalpSignal if a setup is detected, None otherwise.
    Only trades in direction of 5m trend (no fighting the higher timeframe).
    """
    df_1m = fetch_1m_candles(exchange, symbol)
    if df_1m.empty or len(df_1m) < 30:
        return None

    df_1m = compute_scalp_indicators(df_1m)
    latest = df_1m.iloc[-1]

    # Skip if ATR is too high (unstable) or too low (no movement)
    atr_pct = float(latest["atr_pct"]) if not pd.isna(latest["atr_pct"]) else 0.001
    if atr_pct > 0.008:  # > 0.8% ATR per 1m = too volatile
        log.debug("SKIP %s: ATR too high %.4f%%", symbol, atr_pct * 100)
        return None
    if atr_pct < 0.0002:  # < 0.02% ATR = dead
        log.debug("SKIP %s: ATR too low %.4f%%", symbol, atr_pct * 100)
        return None

    # 5m trend filter
    df_5m = fetch_5m_candles(exchange, symbol)
    trend_5m = _trend_filter_5m(df_5m)

    # Run all detection methods
    candidates: list[tuple[str, float, str]] = []  # direction, strength, setup_type

    breakout = _detect_breakout(df_1m)
    if breakout["signal"] != "none":
        candidates.append((breakout["signal"], breakout["strength"], "breakout"))

    momentum = _detect_momentum_burst(df_1m)
    if momentum["signal"] != "none":
        candidates.append((momentum["signal"], momentum["strength"], "momentum_burst"))

    bounce = _detect_ema_bounce(df_1m)
    if bounce["signal"] != "none":
        candidates.append((bounce["signal"], bounce["strength"], "ema_bounce"))

    vol_spike = _detect_volume_spike(df_1m)
    if vol_spike["signal"] != "none":
        candidates.append((vol_spike["signal"], vol_spike["strength"], "volume_spike"))

    if not candidates:
        return None

    # Pick the strongest signal
    best = max(candidates, key=lambda x: x[1])
    direction, strength, setup_type = best

    # Trend alignment: only trade WITH the 5m trend
    if trend_5m == "up" and direction == "short":
        log.debug("VETO %s short: 5m trend is up", symbol)
        return None
    if trend_5m == "down" and direction == "long":
        log.debug("VETO %s long: 5m trend is down", symbol)
        return None

    # Confidence grading
    if strength >= 0.8 and setup_type in ("breakout", "momentum_burst"):
        confidence = "A"
    elif strength >= 0.5:
        confidence = "B"
    elif strength >= 0.3:
        confidence = "C"
    else:
        return None

    # Calculate entry, stop, target
    entry = float(latest["close"])

    # Stop: 1.5x ATR or minimum 0.12%, maximum 0.35%
    sl_distance = max(atr_pct * 1.5 * entry, entry * 0.0012)
    sl_distance = min(sl_distance, entry * 0.0035)

    # Target: 3x stop distance (3:1 R:R at minimum) or 0.5-1.0%
    tp_distance = sl_distance * 3.0
    tp_distance = max(tp_distance, entry * 0.003)
    tp_distance = min(tp_distance, entry * 0.01)

    if direction == "long":
        stop = entry - sl_distance
        target = entry + tp_distance
    else:
        stop = entry + sl_distance
        target = entry - tp_distance

    # Leverage: 100x for BTC/ETH, 50x for others
    if "BTC" in symbol or "ETH" in symbol:
        leverage = min(100, config.MAX_LEVERAGE_SCALP)
    else:
        leverage = min(50, config.MAX_LEVERAGE_SCALP)

    # R:R check
    rr = tp_distance / sl_distance if sl_distance > 0 else 0
    if rr < 2.0:
        log.debug("SKIP %s: R:R too low %.1f", symbol, rr)
        return None

    return ScalpSignal(
        symbol=symbol,
        direction=direction,
        entry_price=entry,
        stop_price=round(stop, 8),
        target_price=round(target, 8),
        leverage=leverage,
        confidence=confidence,
        setup_type=setup_type,
        bars_hold=5,  # max 5 minutes
        details={
            "strength": round(strength, 2),
            "atr_pct": round(atr_pct * 100, 4),
            "vol_ratio": round(float(latest["vol_ratio"]), 1) if not pd.isna(latest["vol_ratio"]) else 0,
            "consecutive": int(latest["consecutive"]) if not pd.isna(latest["consecutive"]) else 0,
            "trend_5m": trend_5m,
            "rr": round(rr, 1),
            "sl_pct": round(sl_distance / entry * 100, 3),
            "tp_pct": round(tp_distance / entry * 100, 3),
        },
    )


# ── Multi-symbol scan ────────────────────────────────────────────────────────


def scan_all(exchange: "ccxt.binanceusdm", symbols: list[str]) -> list[ScalpSignal]:
    """Scan multiple symbols and return all detected scalp signals.
    Sorted by confidence (A first), then by strength.
    """
    signals: list[ScalpSignal] = []
    for sym in symbols:
        try:
            sig = scan_symbol(exchange, sym)
            if sig is not None:
                signals.append(sig)
        except Exception as e:
            log.debug("Scan error %s: %s", sym, e)

    # Sort: A first, then by strength
    signals.sort(key=lambda s: (0 if s.confidence == "A" else 1 if s.confidence == "B" else 2, -s.details.get("strength", 0)))
    return signals


def scan_all_optimized(exchange: "ccxt.binanceusdm", symbols: list[str]) -> list[ScalpSignal]:
    """Optimized scan: 1m data for all symbols, 5m trend only for top 5 candidates.

    This cuts API usage by ~40% compared to scan_all() which fetches 5m for all symbols.
    """
    import bot_scalp as _bot_mod

    # Phase 1: Fetch 1m data and detect signals for ALL symbols
    raw_signals: list[ScalpSignal] = []
    for sym in symbols:
        try:
            sig = scan_symbol_light(exchange, sym)
            if sig is not None:
                raw_signals.append(sig)
        except Exception as e:
            log.debug("Light scan error %s: %s", sym, e)

    if not raw_signals:
        return []

    # Phase 2: Only fetch 5m trend data for top 5 candidates
    # Sort by strength first
    raw_signals.sort(key=lambda s: -s.details.get("strength", 0))

    filtered: list[ScalpSignal] = []
    for sig in raw_signals[:5]:  # only check 5m trend for top 5
        try:
            df_5m = fetch_5m_candles(exchange, sig.symbol)
            trend_5m = _trend_filter_5m(df_5m)

            # Only keep if aligned with 5m trend
            if trend_5m == "up" and sig.direction == "short":
                log.debug("VETO %s short: 5m trend is up", sig.symbol)
                continue
            if trend_5m == "down" and sig.direction == "long":
                log.debug("VETO %s long: 5m trend is down", sig.symbol)
                continue

            sig.details["trend_5m"] = trend_5m
            filtered.append(sig)
        except Exception as e:
            log.debug("5m filter error %s: %s", sig.symbol, e)

    # Add remaining signals (that we didn't check 5m for) only if strong
    for sig in raw_signals[5:]:
        if sig.confidence == "A" and sig.details.get("strength", 0) > 0.8:
            sig.details["trend_5m"] = "unchecked"
            filtered.append(sig)

    # Final sort: A first, then by strength
    filtered.sort(key=lambda s: (0 if s.confidence == "A" else 1 if s.confidence == "B" else 2, -s.details.get("strength", 0)))
    return filtered


def scan_symbol_light(exchange: "ccxt.binanceusdm", symbol: str) -> ScalpSignal | None:
    """Lightweight scan: only 1m data, NO 5m trend filter.

    Used by scan_all_optimized for the first pass. The 5m trend filter
    is applied only to the top 5 candidates in the second pass.
    """
    df_1m = fetch_1m_candles(exchange, symbol)
    if df_1m.empty or len(df_1m) < 30:
        return None

    df_1m = compute_scalp_indicators(df_1m)
    latest = df_1m.iloc[-1]

    # Skip if ATR is too high or too low
    atr_pct = float(latest["atr_pct"]) if not pd.isna(latest["atr_pct"]) else 0.001
    if atr_pct > 0.008 or atr_pct < 0.0002:
        return None

    # Run all detection methods
    candidates: list[tuple[str, float, str]] = []

    breakout = _detect_breakout(df_1m)
    if breakout["signal"] != "none":
        candidates.append((breakout["signal"], breakout["strength"], "breakout"))

    momentum = _detect_momentum_burst(df_1m)
    if momentum["signal"] != "none":
        candidates.append((momentum["signal"], momentum["strength"], "momentum_burst"))

    bounce = _detect_ema_bounce(df_1m)
    if bounce["signal"] != "none":
        candidates.append((bounce["signal"], bounce["strength"], "ema_bounce"))

    vol_spike = _detect_volume_spike(df_1m)
    if vol_spike["signal"] != "none":
        candidates.append((vol_spike["signal"], vol_spike["strength"], "volume_spike"))

    if not candidates:
        return None

    # Pick the strongest
    best = max(candidates, key=lambda x: x[1])
    direction, strength, setup_type = best

    # Confidence grading
    if strength >= 0.8 and setup_type in ("breakout", "momentum_burst"):
        confidence = "A"
    elif strength >= 0.5:
        confidence = "B"
    elif strength >= 0.3:
        confidence = "C"
    else:
        return None

    # Calculate entry, stop, target
    entry = float(latest["close"])
    sl_dist = max(atr_pct * 1.5 * entry, entry * 0.0012)
    sl_dist = min(sl_dist, entry * 0.0035)
    tp_dist = sl_dist * 3.0
    tp_dist = max(tp_dist, entry * 0.003)
    tp_dist = min(tp_dist, entry * 0.01)

    if direction == "long":
        stop = entry - sl_dist
        target = entry + tp_dist
    else:
        stop = entry + sl_dist
        target = entry - tp_dist

    # Leverage
    if "BTC" in symbol or "ETH" in symbol:
        leverage = min(100, config.MAX_LEVERAGE_SCALP)
    else:
        leverage = min(50, config.MAX_LEVERAGE_SCALP)

    rr = tp_dist / sl_dist if sl_dist > 0 else 0
    if rr < 2.0:
        return None

    return ScalpSignal(
        symbol=symbol, direction=direction, entry_price=entry,
        stop_price=round(stop, 8), target_price=round(target, 8),
        leverage=leverage, confidence=confidence, setup_type=setup_type,
        bars_hold=5,
        details={
            "strength": round(strength, 2),
            "atr_pct": round(atr_pct * 100, 4),
            "vol_ratio": round(float(latest["vol_ratio"]), 1) if not pd.isna(latest["vol_ratio"]) else 0,
            "consecutive": int(latest["consecutive"]) if not pd.isna(latest["consecutive"]) else 0,
            "trend_5m": "pending",
            "rr": round(rr, 1),
            "sl_pct": round(sl_dist / entry * 100, 3),
            "tp_pct": round(tp_dist / entry * 100, 3),
        },
    )
