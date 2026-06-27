"""Technical indicator calculations using the `ta` library and pandas.

Provides all indicators needed for the multi-strategy signal engine plus
regime detection and exit helpers.
"""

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
    df["atr_pct"] = df["atr"] / c

    # ── ADX ──────────────────────────────────────────────────────────────────
    df["adx"] = ta.trend.adx(h, l, c, window=14)

    # ── EMA 200 (multi-timeframe alignment) ──────────────────────────────────
    df["ema200"] = ta.trend.ema_indicator(c, window=200)

    # ── Volume SMA ───────────────────────────────────────────────────────────
    df["vol_sma20"] = ta.trend.sma_indicator(v, window=20)

    # ══════════════════════════════════════════════════════════════════════════
    #  NEW INDICATORS  (regime detection + multi-strategy + exit management)
    # ══════════════════════════════════════════════════════════════════════════

    # ATR percentile over last 100 bars
    df["atr_pctl"] = df["atr_pct"].rolling(100, min_periods=20).apply(
        lambda x: x.rank(pct=True).iloc[-1] * 100 if len(x) >= 20 else 50.0, raw=False
    )

    # ADX slope over last 5 bars
    df["adx_slope"] = df["adx"].rolling(6, min_periods=3).apply(
        lambda x: np.polyfit(np.arange(len(x)), x.values, 1)[0] if len(x) >= 3 else 0.0, raw=False
    )

    # BB width percentile
    df["bb_width_pctl"] = df["bb_width"].rolling(100, min_periods=20).apply(
        lambda x: x.rank(pct=True).iloc[-1] * 100 if len(x) >= 20 else 50.0, raw=False
    )

    # Rate of Change
    df["roc10"] = c.pct_change(10) * 100
    df["roc20"] = c.pct_change(20) * 100

    # Volume ratio & percentile
    df["vol_ratio"] = v / df["vol_sma20"].replace(0, np.nan)
    df["vol_pctl"] = v.rolling(50, min_periods=10).apply(
        lambda x: x.rank(pct=True).iloc[-1] * 100 if len(x) >= 10 else 50.0, raw=False
    )

    # Price position within Bollinger Bands (0 = lower, 1 = upper)
    bb_range = df["bb_upper"] - df["bb_lower"]
    df["price_position"] = ((c - df["bb_lower"]) / bb_range.replace(0, np.nan)).clip(0, 1)

    # Momentum quality: directional consistency over last 5 bars
    df["bar_direction"] = np.where(c >= df["open"], 1, -1)
    df["mom_quality"] = df["bar_direction"].rolling(5, min_periods=3).sum()

    # EMA alignment: +1 when stacked bullish, -1 bearish, 0 mixed
    def _ema_alignment(row):
        vals = [row.get(f"ema{c}") for c in (9, 21, 50, 200)]
        if any(pd.isna(v) for v in vals):
            return 0
        if vals[0] > vals[1] > vals[2] > vals[3]:
            return 1
        if vals[0] < vals[1] < vals[2] < vals[3]:
            return -1
        return 0

    df["ema_alignment"] = df.apply(_ema_alignment, axis=1)

    # Parabolic SAR
    try:
        psar_down = ta.trend.psar_down(h, l, c)
        df["psar"] = psar_down.fillna(ta.trend.psar_up(h, l, c))
    except Exception:
        df["psar"] = np.nan

    # Stochastic RSI
    try:
        stoch_rsi = ta.momentum.StochRSIIndicator(c, window=14, smooth1=3, smooth2=3)
        df["stoch_rsi_k"] = stoch_rsi.stochrsi_k()
        df["stoch_rsi_d"] = stoch_rsi.stochrsi_d()
    except Exception:
        df["stoch_rsi_k"] = np.nan
        df["stoch_rsi_d"] = np.nan

    # VWAP deviation
    typical_price = (h + l + c) / 3
    vwap_cumsum = (typical_price * v).cumsum() / v.cumsum().replace(0, np.nan)
    df["vwap_dev"] = (c - vwap_cumsum) / vwap_cumsum.replace(0, np.nan) * 100

    # Candle strength: body / range
    body = (c - df["open"]).abs()
    candle_range = h - l
    df["candle_strength"] = (body / candle_range.replace(0, np.nan)).fillna(0).clip(0, 1)

    # Consecutive bars in same direction
    df["consecutive_dir"] = _consecutive_direction(df["bar_direction"])

    return df


def _consecutive_direction(bar_dir: pd.Series) -> pd.Series:
    """Count consecutive bars in the same direction. Positive = bullish streak, negative = bearish."""
    result = pd.Series(0, index=bar_dir.index, dtype=float)
    count = 0
    for i, val in enumerate(bar_dir):
        if pd.isna(val):
            count = 0
        elif count == 0:
            count = int(val)
        elif (count > 0 and val > 0) or (count < 0 and val < 0):
            count += int(val)
        else:
            count = int(val)
        result.iloc[i] = float(count)
    return result


# ── Crossover helpers ────────────────────────────────────────────────────────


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


# ── Strategy-specific helpers ────────────────────────────────────────────────


def momentum_breakout_signal(df: pd.DataFrame, lookback: int = 20) -> dict:
    """Check if price broke above/below recent high/low with volume.

    Returns {"signal": "long"|"short"|"none", "strength": float, "breakout_level": float}
    """
    result = {"signal": "none", "strength": 0.0, "breakout_level": 0.0}
    if len(df) < lookback + 5:
        return result

    latest = df.iloc[-1]
    prior_window = df.iloc[-(lookback + 1):-1]
    prior_high = float(prior_window["high"].max())
    prior_low = float(prior_window["low"].min())
    ref_close = float(df["close"].iloc[-(lookback + 1)])
    close = float(latest["close"])

    if ref_close <= 0:
        return result

    ret = (close / ref_close - 1.0) * 100
    vol_sma = latest["vol_sma20"]
    vol_ok = (not pd.isna(vol_sma)) and vol_sma > 0 and float(latest["volume"]) > 2.0 * float(vol_sma)
    ema_trend = latest["ema50"]
    trend_up = (not pd.isna(ema_trend)) and close > float(ema_trend)
    trend_dn = (not pd.isna(ema_trend)) and close < float(ema_trend)
    adx_ok = float(latest.get("adx", 0)) > 20 if not pd.isna(latest.get("adx")) else False

    if close >= prior_high and trend_up and vol_ok and ret >= 2.0 and adx_ok:
        result["signal"] = "long"
        result["strength"] = min(abs(ret) / 5.0, 1.0)  # normalize 5% = max strength
        result["breakout_level"] = prior_high
    elif close <= prior_low and trend_dn and vol_ok and ret <= -2.0 and adx_ok:
        result["signal"] = "short"
        result["strength"] = min(abs(ret) / 5.0, 1.0)
        result["breakout_level"] = prior_low

    return result


def exhaustion_signal(df: pd.DataFrame) -> dict:
    """Detect momentum exhaustion for early exit.

    Uses StochRSI extreme + consecutive bar count + RSI divergence.
    Returns {"exhausted": bool, "confidence": float, "direction": str}
    """
    result = {"exhausted": False, "confidence": 0.0, "direction": "none"}
    if len(df) < 20:
        return result

    latest = df.iloc[-1]
    stoch_k = latest.get("stoch_rsi_k")
    consecutive = latest.get("consecutive_dir", 0)
    rsi = latest.get("rsi")

    # StochRSI extreme + long consecutive streak = exhaustion
    if not pd.isna(stoch_k) and not pd.isna(consecutive):
        if stoch_k > 95 and consecutive >= 5:
            result["exhausted"] = True
            result["confidence"] = min((stoch_k - 95) / 5.0 + consecutive / 10.0, 1.0)
            result["direction"] = "long"  # longs are exhausted
        elif stoch_k < 5 and consecutive <= -5:
            result["exhausted"] = True
            result["confidence"] = min((5 - stoch_k) / 5.0 + abs(consecutive) / 10.0, 1.0)
            result["direction"] = "short"

    # RSI divergence check (simplified: price made higher high but RSI didn't)
    if len(df) >= 10 and result["direction"] == "none":
        recent = df.tail(10)
        price_high_idx = recent["close"].idxmax()
        price_low_idx = recent["close"].idxmin()
        if price_high_idx == recent.index[-1]:
            # Current bar is highest price
            rsi_now = recent["rsi"].iloc[-1]
            rsi_max = recent["rsi"].max()
            if not pd.isna(rsi_now) and not pd.isna(rsi_max) and rsi_now < rsi_max * 0.98:
                result["exhausted"] = True
                result["confidence"] = 0.6
                result["direction"] = "long"
        elif price_low_idx == recent.index[-1]:
            rsi_now = recent["rsi"].iloc[-1]
            rsi_min = recent["rsi"].min()
            if not pd.isna(rsi_now) and not pd.isna(rsi_min) and rsi_now > rsi_min * 1.02:
                result["exhausted"] = True
                result["confidence"] = 0.6
                result["direction"] = "short"

    return result


def mean_reversion_signal(df: pd.DataFrame, funding_rate: float | None = None) -> dict:
    """Detect oversold/overbought conditions for mean-reversion trades.

    Uses StochRSI extremes, BB position, RSI level.
    Returns {"signal": "long"|"short"|"none", "strength": float, "setup": str}
    """
    result = {"signal": "none", "strength": 0.0, "setup": ""}
    if len(df) < 20:
        return result

    latest = df.iloc[-1]
    stoch_k = latest.get("stoch_rsi_k")
    price_pos = latest.get("price_position")
    rsi = latest.get("rsi")

    # Oversold: StochRSI < 10, price near lower BB, RSI < 30
    oversold_score = 0.0
    if not pd.isna(stoch_k) and stoch_k < 10:
        oversold_score += 0.4
    if not pd.isna(price_pos) and price_pos < 0.1:
        oversold_score += 0.3
    if not pd.isna(rsi) and rsi < 30:
        oversold_score += 0.3

    # Overbought: StochRSI > 90, price near upper BB, RSI > 70
    overbought_score = 0.0
    if not pd.isna(stoch_k) and stoch_k > 90:
        overbought_score += 0.4
    if not pd.isna(price_pos) and price_pos > 0.9:
        overbought_score += 0.3
    if not pd.isna(rsi) and rsi > 70:
        overbought_score += 0.3

    # Funding extreme adds to conviction
    if funding_rate is not None and abs(funding_rate) > 0.0005:
        if funding_rate > 0 and oversold_score > 0:
            oversold_score += 0.2  # overlong funding + oversold = stronger long
        if funding_rate < 0 and overbought_score > 0:
            overbought_score += 0.2

    if oversold_score >= 0.7:
        result["signal"] = "long"
        result["strength"] = min(oversold_score, 1.0)
        result["setup"] = f"oversold stoch={stoch_k:.1f} bb_pos={price_pos:.2f} rsi={rsi:.1f}"
    elif overbought_score >= 0.7:
        result["signal"] = "short"
        result["strength"] = min(overbought_score, 1.0)
        result["setup"] = f"overbought stoch={stoch_k:.1f} bb_pos={price_pos:.2f} rsi={rsi:.1f}"

    return result
