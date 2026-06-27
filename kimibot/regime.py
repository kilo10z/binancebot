"""Market regime detection for strategy selection and dynamic parameter adjustment.

Detects whether a market is in a strong trend, weak trend, ranging, volatile breakout,
or momentum regime. This drives which strategy the signal engine uses and how the
risk manager sizes positions.
"""

from __future__ import annotations
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd

import config
import indicators

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


@dataclass
class MarketRegime:
    """Classification of current market conditions."""

    regime: str = "weak_trend"       # "strong_trend" | "weak_trend" | "ranging" | "volatile_breakout" | "momentum"
    adx_slope: float = 0.0           # slope of ADX over last 5 bars (normalized)
    atr_percentile: float = 50.0     # 0-100, where current ATR ranks in last 100 bars
    bb_width_percentile: float = 50.0  # 0-100, Bollinger Band width percentile
    price_vs_ema50: float = 0.0      # +1 above, -1 below
    price_vs_ema200: float = 0.0     # +1 above, -1 below
    volume_regime: str = "normal"    # "high" | "normal" | "low"
    trend_strength: float = 0.5      # 0.0 to 1.0 composite score
    recommendation: str = "wait"     # "trend_follow" | "momentum" | "mean_revert" | "breakout" | "wait"


# ── Private helpers ──────────────────────────────────────────────────────────


def _adx_slope(df: pd.DataFrame, window: int = 5) -> float:
    """Compute normalized slope of ADX over the last `window` bars."""
    if len(df) < window + 1 or "adx" not in df.columns:
        return 0.0
    adx_series = df["adx"].dropna().tail(window)
    if len(adx_series) < window:
        return 0.0
    x = np.arange(len(adx_series))
    slope = np.polyfit(x, adx_series.values, 1)[0]
    return float(slope)


def _atr_percentile(df: pd.DataFrame, lookback: int = 100) -> float:
    """Return percentile (0-100) of current ATR% vs last `lookback` bars."""
    if len(df) < 20 or "atr_pct" not in df.columns:
        return 50.0
    atr_series = df["atr_pct"].dropna().tail(lookback)
    if len(atr_series) < 20:
        return 50.0
    current = atr_series.iloc[-1]
    sorted_vals = np.sort(atr_series.values)
    pctl = np.searchsorted(sorted_vals, current) / len(sorted_vals) * 100
    return float(pctl)


def _bb_width_percentile(df: pd.DataFrame, lookback: int = 100) -> float:
    """Return percentile of current BB width vs last `lookback` bars."""
    if len(df) < 20 or "bb_width" not in df.columns:
        return 50.0
    width_series = df["bb_width"].dropna().tail(lookback)
    if len(width_series) < 20:
        return 50.0
    current = width_series.iloc[-1]
    sorted_vals = np.sort(width_series.values)
    pctl = np.searchsorted(sorted_vals, current) / len(sorted_vals) * 100
    return float(pctl)


def _volume_regime(df: pd.DataFrame) -> str:
    """Classify current volume as high / normal / low vs 20-bar SMA."""
    if len(df) < 20 or "vol_sma20" not in df.columns:
        return "normal"
    latest_vol = df["volume"].iloc[-1]
    vol_sma = df["vol_sma20"].iloc[-1]
    if pd.isna(vol_sma) or vol_sma <= 0:
        return "normal"
    ratio = latest_vol / vol_sma
    if ratio > 2.0:
        return "high"
    if ratio < 0.5:
        return "low"
    return "normal"


def _price_vs_ema(df: pd.DataFrame, ema_col: str) -> float:
    """Return +1.0 if price above EMA, -1.0 if below, 0.0 if N/A."""
    if len(df) < 1 or ema_col not in df.columns:
        return 0.0
    price = df["close"].iloc[-1]
    ema = df[ema_col].iloc[-1]
    if pd.isna(ema):
        return 0.0
    return 1.0 if price > ema else -1.0


def _trend_strength_score(regime: "MarketRegime", df: pd.DataFrame) -> float:
    """Compute composite trend strength score 0.0 to 1.0."""
    if len(df) < 50:
        return 0.5
    adx = df["adx"].iloc[-1]
    if pd.isna(adx):
        return 0.5
    # ADX component (0-0.4)
    adx_score = min(float(adx) / 50.0, 1.0) * 0.4
    # EMA alignment component (0-0.3)
    ema_aligned = 0
    if regime.price_vs_ema50 > 0 and regime.price_vs_ema200 > 0:
        ema_aligned = 1
    elif regime.price_vs_ema50 < 0 and regime.price_vs_ema200 < 0:
        ema_aligned = 1
    ema_score = ema_aligned * 0.3
    # Volume component (0-0.3)
    vol_score = 0.3 if regime.volume_regime == "high" else 0.15
    return min(adx_score + ema_score + vol_score, 1.0)


# ── Public API ───────────────────────────────────────────────────────────────


def detect_regime(df_1h: pd.DataFrame, df_4h: pd.DataFrame) -> MarketRegime:
    """Analyze price action and indicators to classify current market regime.

    Uses 1h data for volatility / volume and 4h data for trend structure.
    Returns a ``MarketRegime`` with a regime name and a recommended strategy.
    """
    # Ensure indicators are computed
    if "atr_pct" not in df_1h.columns:
        df_1h = indicators.compute_all(df_1h.copy())
    if "ema50" not in df_4h.columns:
        df_4h = indicators.compute_all(df_4h.copy())

    adx_slope = _adx_slope(df_1h)
    atr_pctl = _atr_percentile(df_1h)
    bb_width_pctl = _bb_width_percentile(df_1h)
    vol_regime = _volume_regime(df_1h)
    pv_ema50 = _price_vs_ema(df_1h, "ema50")
    pv_ema200 = _price_vs_ema(df_1h, "ema200")

    # Classify regime
    adx = float(df_1h["adx"].iloc[-1]) if "adx" in df_1h.columns and len(df_1h) > 0 else 20.0
    if pd.isna(adx):
        adx = 20.0

    regime_name = "weak_trend"
    if adx > 30 and abs(adx_slope) > 0.5:
        regime_name = "strong_trend"
    elif adx < 20:
        regime_name = "ranging"
    elif atr_pctl > 80 and bb_width_pctl > 70 and vol_regime == "high":
        regime_name = "volatile_breakout"
    elif adx > 25 and vol_regime == "high" and abs(pv_ema50) > 0:
        if len(df_1h) >= 11:
            roc5 = (df_1h["close"].iloc[-1] / df_1h["close"].iloc[-6] - 1.0) * 100 if df_1h["close"].iloc[-6] > 0 else 0.0
            roc10 = (df_1h["close"].iloc[-1] / df_1h["close"].iloc[-11] - 1.0) * 100 if df_1h["close"].iloc[-11] > 0 else 0.0
            if abs(roc5) > abs(roc10) * 0.6 and abs(roc5) > 1.0:
                regime_name = "momentum"

    regime = MarketRegime(
        regime=regime_name,
        adx_slope=adx_slope,
        atr_percentile=atr_pctl,
        bb_width_percentile=bb_width_pctl,
        price_vs_ema50=pv_ema50,
        price_vs_ema200=pv_ema200,
        volume_regime=vol_regime,
        trend_strength=0.0,
        recommendation="wait",
    )
    regime.trend_strength = _trend_strength_score(regime, df_1h)
    regime.recommendation = best_strategy_for_regime(regime)
    return regime


def regime_for_symbol(exchange: "ccxt.binanceusdm", symbol: str) -> MarketRegime:
    """Fetch candles and detect regime for a single symbol."""
    try:
        raw_1h = exchange.fetch_ohlcv(symbol, config.ANALYSIS_TIMEFRAME, limit=150)
        raw_4h = exchange.fetch_ohlcv(symbol, config.TREND_TIMEFRAME, limit=100)
    except Exception as e:
        log.debug("regime_for_symbol fetch failed for %s: %s", symbol, e)
        return MarketRegime()

    if not raw_1h or not raw_4h or len(raw_1h) < 50 or len(raw_4h) < 20:
        return MarketRegime()

    df_1h = pd.DataFrame(raw_1h, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df_4h = pd.DataFrame(raw_4h, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df_1h["timestamp"] = pd.to_datetime(df_1h["timestamp"], unit="ms")
    df_4h["timestamp"] = pd.to_datetime(df_4h["timestamp"], unit="ms")

    return detect_regime(df_1h, df_4h)


def best_strategy_for_regime(regime: MarketRegime) -> str:
    """Return recommended strategy name based on regime."""
    mapping = {
        "strong_trend": "trend_follow",
        "momentum": "momentum",
        "volatile_breakout": "breakout",
        "ranging": "mean_revert",
        "weak_trend": "wait",
    }
    return mapping.get(regime.regime, "wait")
