"""Technical indicator calculations using the `ta` library and pandas."""

import pandas as pd
import numpy as np
import ta


def compute_all(df: pd.DataFrame) -> pd.DataFrame:
    """Attach every indicator the signal engine needs to a candle DataFrame.

    Expects columns: open, high, low, close, volume (all lowercase).
    Returns the same DataFrame with extra columns appended.
    """
    h, l, c, v = df["high"], df["low"], df["close"], df["volume"]

    # ── Exponential Moving Averages ──────────────────────────────────────────
    df["ema9"] = ta.trend.ema_indicator(c, window=9)
    df["ema21"] = ta.trend.ema_indicator(c, window=21)
    df["ema50"] = ta.trend.ema_indicator(c, window=50)

    # ── RSI ──────────────────────────────────────────────────────────────────
    df["rsi"] = ta.momentum.rsi(c, window=14)

    # ── MACD ─────────────────────────────────────────────────────────────────
    macd = ta.trend.MACD(c, window_slow=26, window_fast=12, window_sign=9)
    df["macd"] = macd.macd()
    df["macd_signal"] = macd.macd_signal()
    df["macd_hist"] = macd.macd_diff()

    # ── Bollinger Bands ──────────────────────────────────────────────────────
    bb = ta.volatility.BollingerBands(c, window=20, window_dev=2)
    df["bb_upper"] = bb.bollinger_hband()
    df["bb_lower"] = bb.bollinger_lband()
    df["bb_mid"] = bb.bollinger_mavg()
    df["bb_width"] = (df["bb_upper"] - df["bb_lower"]) / df["bb_mid"]

    # ── ATR (Average True Range) ─────────────────────────────────────────────
    df["atr"] = ta.volatility.average_true_range(h, l, c, window=14)
    df["atr_pct"] = df["atr"] / c  # ATR as a fraction of price

    # ── ADX (Average Directional Index) — trend strength ─────────────────────
    df["adx"] = ta.trend.adx(h, l, c, window=14)

    # ── EMA 200 (used by the 15m multi-timeframe alignment filter) ───────────
    df["ema200"] = ta.trend.ema_indicator(c, window=200)

    # ── Volume SMA ───────────────────────────────────────────────────────────
    df["vol_sma20"] = ta.trend.sma_indicator(v, window=20)

    return df


def ema_crossover(df: pd.DataFrame, fast_col: str, slow_col: str) -> str:
    """Return 'golden' if fast just crossed above slow, 'death' if below, else 'none'."""
    if len(df) < 2:
        return "none"
    prev_fast, curr_fast = df[fast_col].iloc[-2], df[fast_col].iloc[-1]
    prev_slow, curr_slow = df[slow_col].iloc[-2], df[slow_col].iloc[-1]
    if np.isnan(prev_fast) or np.isnan(curr_fast):
        return "none"
    if prev_fast <= prev_slow and curr_fast > curr_slow:
        return "golden"
    if prev_fast >= prev_slow and curr_fast < curr_slow:
        return "death"
    return "none"


def macd_crossover(df: pd.DataFrame) -> str:
    """Return 'bullish', 'bearish', or 'none'."""
    if len(df) < 2:
        return "none"
    prev_hist = df["macd_hist"].iloc[-2]
    curr_hist = df["macd_hist"].iloc[-1]
    if np.isnan(prev_hist) or np.isnan(curr_hist):
        return "none"
    if prev_hist <= 0 and curr_hist > 0:
        return "bullish"
    if prev_hist >= 0 and curr_hist < 0:
        return "bearish"
    return "none"
