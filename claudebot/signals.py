"""Signal engine — scores each symbol for long / short bias using multi-indicator analysis."""

from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pandas as pd

import config
import filters
import indicators
import marketcap

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


@dataclass
class Signal:
    symbol: str
    direction: str        # "long" | "short" | "neutral"
    score: int            # positive = long bias, negative = short bias
    atr: float            # latest ATR value (used for SL/TP)
    atr_pct: float        # ATR as a percentage of price
    price: float          # latest close price
    details: dict         # breakdown of scoring


def _fetch_candles(exchange: "ccxt.binanceusdm", symbol: str, timeframe: str) -> pd.DataFrame:
    """Download OHLCV candles and return a cleaned DataFrame."""
    try:
        raw = exchange.fetch_ohlcv(symbol, timeframe, limit=config.CANDLE_LIMIT)
    except Exception as e:
        log.warning("Could not fetch %s %s candles: %s", symbol, timeframe, e)
        return pd.DataFrame()
    if not raw:
        return pd.DataFrame()
    df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    return df


def _score_symbol(df_1h: pd.DataFrame, df_4h: pd.DataFrame) -> tuple[int, dict]:
    """Run the multi-indicator scoring. Returns (net_score, details_dict).

    Positive score → long bias, negative → short bias.
    """
    score = 0
    details: dict = {}

    row = df_1h.iloc[-1]

    # 1. Trend filter (4h EMA50 slope over last 3 bars) ───────────────────────
    if len(df_4h) >= 3 and not pd.isna(df_4h["ema50"].iloc[-1]):
        slope = df_4h["ema50"].iloc[-1] - df_4h["ema50"].iloc[-3]
        if slope > 0:
            score += 1
            details["trend_4h"] = "up (+1)"
        elif slope < 0:
            score -= 1
            details["trend_4h"] = "down (-1)"
        else:
            details["trend_4h"] = "flat (0)"
    else:
        details["trend_4h"] = "n/a"

    # 2. EMA 9/21 crossover ───────────────────────────────────────────────────
    cross = indicators.ema_crossover(df_1h, "ema9", "ema21")
    if cross == "golden":
        score += 2
        details["ema_cross"] = "golden (+2)"
    elif cross == "death":
        score -= 2
        details["ema_cross"] = "death (-2)"
    else:
        details["ema_cross"] = "none (0)"

    # 3. RSI ──────────────────────────────────────────────────────────────────
    rsi = row["rsi"]
    if not pd.isna(rsi):
        if rsi < 30:
            score += 2
            details["rsi"] = f"{rsi:.1f} oversold (+2)"
        elif rsi > 70:
            score -= 2
            details["rsi"] = f"{rsi:.1f} overbought (-2)"
        elif rsi < 40:
            score += 1
            details["rsi"] = f"{rsi:.1f} low (+1)"
        elif rsi > 60:
            score -= 1
            details["rsi"] = f"{rsi:.1f} high (-1)"
        else:
            details["rsi"] = f"{rsi:.1f} neutral (0)"
    else:
        details["rsi"] = "n/a"

    # 4. MACD crossover ───────────────────────────────────────────────────────
    mc = indicators.macd_crossover(df_1h)
    if mc == "bullish":
        score += 2
        details["macd"] = "bullish (+2)"
    elif mc == "bearish":
        score -= 2
        details["macd"] = "bearish (-2)"
    else:
        details["macd"] = "none (0)"

    # 5. Bollinger Band position ──────────────────────────────────────────────
    close = row["close"]
    bb_low, bb_up = row["bb_lower"], row["bb_upper"]
    if not (pd.isna(bb_low) or pd.isna(bb_up)):
        bb_range = bb_up - bb_low
        if bb_range > 0:
            position = (close - bb_low) / bb_range
            if position < 0.15:
                score += 1
                details["bb"] = f"near lower ({position:.2f}) (+1)"
            elif position > 0.85:
                score -= 1
                details["bb"] = f"near upper ({position:.2f}) (-1)"
            else:
                details["bb"] = f"mid ({position:.2f}) (0)"
        else:
            details["bb"] = "n/a"
    else:
        details["bb"] = "n/a"

    # 6. Volume confirmation ──────────────────────────────────────────────────
    vol, vol_sma = row["volume"], row["vol_sma20"]
    if not pd.isna(vol_sma) and vol_sma > 0 and vol > 1.5 * vol_sma:
        bump = 1 if score > 0 else -1 if score < 0 else 0
        score += bump
        details["volume"] = f"spike {vol/vol_sma:.1f}x ({'+' if bump > 0 else ''}{bump})"
    else:
        details["volume"] = "normal (0)"

    return score, details


def _mtf_alignment(df_15m: pd.DataFrame) -> str:
    """Return 'up' if 15m price is above EMA200, 'down' if below, else 'neutral'.

    This is the multi-timeframe alignment filter: we only take a trade if the
    lower-timeframe trend agrees with the higher-timeframe bias.
    """
    if df_15m.empty or len(df_15m) < 200:
        return "neutral"
    latest = df_15m.iloc[-1]
    price, ema200 = latest["close"], latest["ema200"]
    if pd.isna(ema200):
        return "neutral"
    if price > ema200:
        return "up"
    if price < ema200:
        return "down"
    return "neutral"


def analyse(exchange: "ccxt.binanceusdm", symbols: list[str]) -> list[Signal]:
    """Score every symbol and return a list of Signal objects sorted by |score| descending."""
    signals: list[Signal] = []

    for symbol in symbols:
        # ── Quality filters before we spend API calls on candles ─────────────
        if not marketcap.passes_marketcap_filter(symbol, config.MIN_MARKET_CAP_USD):
            log.debug("FILTER %s: market cap below $%s", symbol, f"{config.MIN_MARKET_CAP_USD:,.0f}")
            continue
        if not filters.listing_age_ok(exchange, symbol):
            log.debug("FILTER %s: listed less than %d days ago", symbol, config.MIN_LISTING_DAYS)
            continue

        df_1h = _fetch_candles(exchange, symbol, config.ANALYSIS_TIMEFRAME)
        if df_1h.empty or len(df_1h) < 50:
            continue

        df_4h = _fetch_candles(exchange, symbol, config.TREND_TIMEFRAME)
        if df_4h.empty or len(df_4h) < 20:
            continue

        df_15m = _fetch_candles(exchange, symbol, config.MTF_TIMEFRAME)
        if df_15m.empty or len(df_15m) < 200:
            log.debug("Not enough 15m history for MTF check on %s — skipping", symbol)
            continue

        try:
            df_1h = indicators.compute_all(df_1h)
            df_4h = indicators.compute_all(df_4h)
            df_15m = indicators.compute_all(df_15m)
        except Exception as e:
            log.warning("Indicator computation failed for %s: %s", symbol, e)
            continue

        net_score, details = _score_symbol(df_1h, df_4h)
        mtf = _mtf_alignment(df_15m)
        details["mtf_15m"] = mtf

        # MTF alignment veto: block long if 15m below EMA200, block short if above.
        if net_score > 0 and mtf == "down":
            log.debug("VETO %s long: 15m below EMA200", symbol)
            net_score = 0
        elif net_score < 0 and mtf == "up":
            log.debug("VETO %s short: 15m above EMA200", symbol)
            net_score = 0

        # ── Funding rate filter + directional nudge ──────────────────────────
        funding_rate = filters.fetch_funding_rate(exchange, symbol)
        details["funding"] = f"{funding_rate * 100:.4f}%" if funding_rate is not None else "n/a"
        if not filters.funding_ok(funding_rate):
            log.debug("VETO %s: funding rate extreme (%s)", symbol, details["funding"])
            net_score = 0
        else:
            bias = filters.funding_bias(funding_rate)
            if bias != 0:
                net_score += bias
                details["funding_bias"] = f"{'+' if bias > 0 else ''}{bias}"

        # ── Open interest confirmation ───────────────────────────────────────
        oi = filters.oi_trend(exchange, symbol)
        details["oi_trend"] = oi
        if config.REQUIRE_OI_CONFIRMATION and net_score != 0:
            if net_score > 0 and oi != "up":
                log.debug("VETO %s long: OI not rising (%s)", symbol, oi)
                net_score = 0
            elif net_score < 0 and oi == "down":
                # Falling OI on a would-be short means shorts are closing — weak setup.
                log.debug("VETO %s short: OI falling (covering, not new shorts)", symbol)
                net_score = 0

        direction = "long" if net_score > 0 else "short" if net_score < 0 else "neutral"
        latest = df_1h.iloc[-1]
        atr_val = float(latest["atr"]) if not pd.isna(latest["atr"]) else 0.0
        atr_pct_val = float(latest["atr_pct"]) if not pd.isna(latest["atr_pct"]) else 0.0

        signals.append(Signal(
            symbol=symbol,
            direction=direction,
            score=net_score,
            atr=atr_val,
            atr_pct=atr_pct_val,
            price=float(latest["close"]),
            details=details,
        ))

    signals.sort(key=lambda s: abs(s.score), reverse=True)
    return signals
