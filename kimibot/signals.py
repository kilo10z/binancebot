"""Signal engine — multi-strategy scoring with regime-aware selection.

Runs four strategies in parallel for every symbol:
  1. Trend Following   — enhanced EMA/RSI/MACD/BB scoring
  2. Momentum Breakout — price clearing recent highs/lows with volume
  3. Mean Reversion    — counter-trend on StochRSI/BB extremes
  4. Volatility Breakout — ATR expansion + volume surge

The regime detector picks which strategy the market currently favors,
but the selector can override if another strategy produces an A-grade signal.
"""

from __future__ import annotations
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

import pandas as pd

import config
import filters
import indicators
import marketcap
import regime

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


# ═══════════════════════════════════════════════════════════════════════════════
#  Data classes
# ═══════════════════════════════════════════════════════════════════════════════


@dataclass
class Signal:
    """A scored trading signal for a single symbol."""

    symbol: str
    direction: str        # "long" | "short" | "neutral"
    score: int            # positive = long bias, negative = short bias
    confidence: str       # "A" | "B" | "C"
    strategy: str         # "trend_follow" | "momentum" | "mean_revert" | "breakout"
    regime: str           # market regime at signal time
    atr: float
    atr_pct: float
    price: float
    details: dict
    entry_quality: float  # 0.0 to 1.0 composite


# ═══════════════════════════════════════════════════════════════════════════════
#  Data helpers
# ═══════════════════════════════════════════════════════════════════════════════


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


# ═══════════════════════════════════════════════════════════════════════════════
#  Strategy 1 — Trend Following (enhanced original)
# ═══════════════════════════════════════════════════════════════════════════════


def _trend_strategy(df_1h: pd.DataFrame, df_4h: pd.DataFrame, df_15m: pd.DataFrame) -> tuple[int, dict]:
    """Enhanced trend-following score. Returns (score, details).

    Weights tuned for stronger conviction on high-quality setups:
    - EMA50 slope (4h):  ±2
    - EMA 9/21 cross:     ±3
    - RSI regime-aware:   ±2
    - MACD cross:         ±2
    - BB position:        ±1
    - Volume > 2x SMA:    ±2 (confirms direction)
    - EMA stack bonus:    +3 (all EMAs aligned)
    - MTF 15m EMA200 veto still applies
    """
    score = 0
    details: dict = {}
    row = df_1h.iloc[-1]

    # 1. Trend filter (4h EMA50 slope over last 3 bars)
    if len(df_4h) >= 3 and not pd.isna(df_4h["ema50"].iloc[-1]):
        slope = df_4h["ema50"].iloc[-1] - df_4h["ema50"].iloc[-3]
        if slope > 0:
            score += 2
            details["trend_4h"] = "up (+2)"
        elif slope < 0:
            score -= 2
            details["trend_4h"] = "down (-2)"
        else:
            details["trend_4h"] = "flat (0)"
    else:
        details["trend_4h"] = "n/a"

    # 2. EMA 9/21 crossover
    cross = indicators.ema_crossover(df_1h, "ema9", "ema21")
    if cross == "golden":
        score += 3
        details["ema_cross"] = "golden (+3)"
    elif cross == "death":
        score -= 3
        details["ema_cross"] = "death (-3)"
    else:
        details["ema_cross"] = "none (0)"

    # 3. RSI — regime-aware (no mean-reversion in strong trends)
    rsi = row["rsi"]
    if not pd.isna(rsi):
        if rsi < 25:
            score += 2
            details["rsi"] = f"{rsi:.1f} deeply oversold (+2)"
        elif rsi > 75:
            score -= 2
            details["rsi"] = f"{rsi:.1f} deeply overbought (-2)"
        elif rsi < 40:
            score += 1
            details["rsi"] = f"{rsi:.1f} weak (+1)"
        elif rsi > 60:
            score -= 1
            details["rsi"] = f"{rsi:.1f} weak (-1)"
        else:
            details["rsi"] = f"{rsi:.1f} neutral (0)"
    else:
        details["rsi"] = "n/a"

    # 4. MACD crossover
    mc = indicators.macd_crossover(df_1h)
    if mc == "bullish":
        score += 2
        details["macd"] = "bullish (+2)"
    elif mc == "bearish":
        score -= 2
        details["macd"] = "bearish (-2)"
    else:
        details["macd"] = "none (0)"

    # 5. Bollinger Band position
    close = row["close"]
    bb_low, bb_up = row["bb_lower"], row["bb_upper"]
    if not (pd.isna(bb_low) or pd.isna(bb_up)):
        bb_range = bb_up - bb_low
        if bb_range > 0:
            position = (close - bb_low) / bb_range
            if position < 0.1:
                score += 1
                details["bb"] = f"deep lower ({position:.2f}) (+1)"
            elif position > 0.9:
                score -= 1
                details["bb"] = f"deep upper ({position:.2f}) (-1)"
            else:
                details["bb"] = f"mid ({position:.2f}) (0)"
        else:
            details["bb"] = "n/a"
    else:
        details["bb"] = "n/a"

    # 6. Volume confirmation — must be > 2x SMA AND align with score direction
    vol, vol_sma = row["volume"], row["vol_sma20"]
    if not pd.isna(vol_sma) and vol_sma > 0 and vol > 2.0 * vol_sma:
        if score > 0:
            score += 2
            details["volume"] = f"spike {vol/vol_sma:.1f}x (+2)"
        elif score < 0:
            score -= 2
            details["volume"] = f"spike {vol/vol_sma:.1f}x (-2)"
        else:
            details["volume"] = f"spike {vol/vol_sma:.1f}x (0, no direction)"
    else:
        details["volume"] = "normal (0)"

    # 7. EMA alignment bonus — all EMAs stacked = strong trend
    ema_align = row.get("ema_alignment")
    if not pd.isna(ema_align):
        if ema_align > 0 and score > 0:
            score += 3
            details["ema_stack"] = "bullish stack (+3)"
        elif ema_align < 0 and score < 0:
            score -= 3
            details["ema_stack"] = "bearish stack (-3)"
        else:
            details["ema_stack"] = f"mixed ({ema_align}) (0)"
    else:
        details["ema_stack"] = "n/a"

    # 8. MTF alignment — 15m EMA200 veto
    mtf = _mtf_alignment(df_15m)
    details["mtf_15m"] = mtf
    if score > 0 and mtf == "down":
        details["mtf_veto"] = "long vetoed (0)"
        score = 0
    elif score < 0 and mtf == "up":
        details["mtf_veto"] = "short vetoed (0)"
        score = 0

    # 9. ADX quality check — minimum trend strength
    adx = row.get("adx")
    if not pd.isna(adx) and adx < config.MIN_ADX:
        # In weak trend, reduce score but don't kill it
        old_score = score
        score = int(score * 0.5) if score != 0 else 0
        details["adx_filter"] = f"weak adx={adx:.1f}, score {old_score} → {score}"
    else:
        details["adx_filter"] = f"ok adx={adx:.1f}" if not pd.isna(adx) else "n/a"

    return score, details


# ═══════════════════════════════════════════════════════════════════════════════
#  Strategy 2 — Momentum Breakout
# ═══════════════════════════════════════════════════════════════════════════════


def _momentum_strategy(df_1h: pd.DataFrame, df_4h: pd.DataFrame) -> tuple[int, dict]:
    """Momentum breakout: price clears recent highs/lows with volume and trend alignment.

    Returns score ±6 if conditions met (always high-conviction when triggered).
    """
    result = indicators.momentum_breakout_signal(df_1h, lookback=20)
    details = {
        "strategy": "momentum",
        "breakout": result["signal"],
        "strength": f"{result['strength']:.2f}",
        "level": f"{result['breakout_level']:.4f}",
    }

    if result["signal"] == "none":
        return 0, details

    # Additional checks: EMA50 alignment, ADX minimum
    latest = df_1h.iloc[-1]
    close = float(latest["close"])
    ema50 = latest.get("ema50")
    adx = latest.get("adx")

    if result["signal"] == "long":
        if (not pd.isna(ema50)) and close > float(ema50) and (not pd.isna(adx)) and adx > 20:
            details["confirmation"] = f"trend+adx ok, lev={result['breakout_level']:.4f}"
            return 6, details
    elif result["signal"] == "short":
        if (not pd.isna(ema50)) and close < float(ema50) and (not pd.isna(adx)) and adx > 20:
            details["confirmation"] = f"trend+adx ok, lev={result['breakout_level']:.4f}"
            return -6, details

    details["confirmation"] = "failed EMA/ADX filter"
    return 0, details


# ═══════════════════════════════════════════════════════════════════════════════
#  Strategy 3 — Mean Reversion
# ═══════════════════════════════════════════════════════════════════════════════


def _mean_reversion_strategy(
    df_1h: pd.DataFrame, df_4h: pd.DataFrame, funding_rate: float | None = None
) -> tuple[int, dict]:
    """Mean reversion: counter-trend on extreme conditions.

    Only activates in ranging / weak-trend regimes with extreme readings.
    Score ±5 when triggered.
    """
    result = indicators.mean_reversion_signal(df_1h, funding_rate)
    details = {
        "strategy": "mean_revert",
        "setup": result["setup"],
        "strength": f"{result['strength']:.2f}",
    }

    if result["signal"] == "none" or result["strength"] < 0.7:
        return 0, details

    # Additional: check 4h trend is NOT strongly against us
    if len(df_4h) >= 3 and not pd.isna(df_4h["ema50"].iloc[-1]):
        slope_4h = df_4h["ema50"].iloc[-1] - df_4h["ema50"].iloc[-3]
        if result["signal"] == "long" and slope_4h < -0.5:
            details["confirmation"] = "4h strongly down — skip"
            return 0, details
        if result["signal"] == "short" and slope_4h > 0.5:
            details["confirmation"] = "4h strongly up — skip"
            return 0, details

    details["confirmation"] = "ok"
    if result["signal"] == "long":
        return 5, details
    return -5, details


# ═══════════════════════════════════════════════════════════════════════════════
#  Strategy 4 — Volatility Breakout
# ═══════════════════════════════════════════════════════════════════════════════


def _volatility_breakout_strategy(df_1h: pd.DataFrame, df_4h: pd.DataFrame) -> tuple[int, dict]:
    """Volatility breakout: expanding volatility + volume surge + directional move.

    Score ±5 when ATR percentile > 80, BB width expanding, volume > 3x.
    """
    latest = df_1h.iloc[-1]
    details: dict = {"strategy": "breakout"}

    atr_pctl = latest.get("atr_pctl")
    bb_width_pctl = latest.get("bb_width_pctl")
    vol_ratio = latest.get("vol_ratio")

    # Check volatility expansion
    if pd.isna(atr_pctl) or atr_pctl < 80:
        details["atr"] = f"{atr_pctl:.1f} (need >80)"
        return 0, details
    if pd.isna(bb_width_pctl) or bb_width_pctl < 70:
        details["bb_width"] = f"{bb_width_pctl:.1f} (need >70)"
        return 0, details
    if pd.isna(vol_ratio) or vol_ratio < 3.0:
        details["volume"] = f"{vol_ratio:.1f}x (need >3x)"
        return 0, details

    details["atr"] = f"{atr_pctl:.1f}"
    details["bb_width"] = f"{bb_width_pctl:.1f}"
    details["volume"] = f"{vol_ratio:.1f}x"

    # Direction: follow the candle direction + EMA alignment
    close = float(latest["close"])
    open_ = float(latest["open"])
    ema50 = latest.get("ema50")
    candle_dir = "long" if close > open_ else "short"

    if candle_dir == "long" and (not pd.isna(ema50)) and close > float(ema50):
        details["direction"] = "long (candle + EMA50)"
        return 5, details
    elif candle_dir == "short" and (not pd.isna(ema50)) and close < float(ema50):
        details["direction"] = "short (candle + EMA50)"
        return -5, details
    else:
        details["direction"] = f"{candle_dir} but EMA50 disagrees — skip"
        return 0, details


# ═══════════════════════════════════════════════════════════════════════════════
#  MTF helper
# ═══════════════════════════════════════════════════════════════════════════════


def _mtf_alignment(df_15m: pd.DataFrame) -> str:
    """Return 'up' if 15m price is above EMA200, 'down' if below, else 'neutral'."""
    if df_15m.empty or len(df_15m) < 200:
        return "neutral"
    latest = df_15m.iloc[-1]
    price, ema200 = latest["close"], latest["ema200"]
    if pd.isna(ema200):
        return "neutral"
    return "up" if price > ema200 else "down"


# ═══════════════════════════════════════════════════════════════════════════════
#  Signal selection
# ═══════════════════════════════════════════════════════════════════════════════


def _grade_confidence(score: int, strategy: str) -> str:
    """Grade signal confidence: A = take immediately, B = consider, C = skip."""
    abs_score = abs(score)
    if strategy == "momentum" and abs_score >= 6:
        return "A"
    if strategy in ("mean_revert", "breakout") and abs_score >= 5:
        return "B"
    if abs_score >= 7:
        return "A"
    if abs_score >= 5:
        return "B"
    if abs_score >= 4:
        return "C"
    return "C"


def _select_best_signal(
    candidates: list[tuple[int, dict, str]],  # (score, details, strategy_name)
    market_regime: regime.MarketRegime,
) -> tuple[int, dict, str, str]:
    """Pick the best signal across all strategies.

    Priority:
      1. Regime-matching A-grade signals
      2. Regime-matching B-grade signals
      3. Any A-grade signal
      4. Any B-grade signal
      5. Neutral (no trade)
    """
    if not candidates:
        return 0, {"selection": "no candidates"}, "none", "C"

    recommended = market_regime.recommendation

    # Build graded list
    graded: list[tuple[int, dict, str, str]] = []  # score, details, strategy, confidence
    for score, details, strat_name in candidates:
        conf = _grade_confidence(score, strat_name)
        graded.append((score, details, strat_name, conf))

    # Priority 1: regime-matching A-grade
    matching_a = [g for g in graded if g[2] == recommended and g[3] == "A"]
    if matching_a:
        best = max(matching_a, key=lambda x: abs(x[0]))
        best[1]["selection"] = f"regime-matching A (regime={market_regime.regime})"
        return best

    # Priority 2: regime-matching B-grade
    matching_b = [g for g in graded if g[2] == recommended and g[3] == "B"]
    if matching_b:
        best = max(matching_b, key=lambda x: abs(x[0]))
        best[1]["selection"] = f"regime-matching B (regime={market_regime.regime})"
        return best

    # Priority 3: any A-grade
    any_a = [g for g in graded if g[3] == "A"]
    if any_a:
        best = max(any_a, key=lambda x: abs(x[0]))
        best[1]["selection"] = f"any A-grade (regime={market_regime.regime})"
        return best

    # Priority 4: any B-grade
    any_b = [g for g in graded if g[3] == "B"]
    if any_b:
        best = max(any_b, key=lambda x: abs(x[0]))
        best[1]["selection"] = f"any B-grade (regime={market_regime.regime})"
        return best

    # Nothing actionable
    return 0, {"selection": "no actionable grade"}, "none", "C"


# ═══════════════════════════════════════════════════════════════════════════════
#  Main entry point
# ═══════════════════════════════════════════════════════════════════════════════


def analyse(exchange: "ccxt.binanceusdm", symbols: list[str]) -> list[Signal]:
    """Score every symbol with the multi-strategy engine.

    Returns a list of Signal objects sorted by |score| descending.
    Only signals with confidence A or B are truly actionable;
    C-grade signals are included for completeness but should be skipped.
    """
    signals: list[Signal] = []

    for symbol in symbols:
        # ── Quality filters before we spend API calls on candles ─────────────
        if not marketcap.passes_marketcap_filter(symbol, config.MIN_MARKET_CAP_USD):
            log.debug("FILTER %s: market cap below $%s", symbol, f"{config.MIN_MARKET_CAP_USD:,.0f}")
            continue
        if not filters.listing_age_ok(exchange, symbol):
            log.debug("FILTER %s: listed less than %d days ago", symbol, config.MIN_LISTING_DAYS)
            continue

        # Fetch all timeframes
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

        # Detect regime
        market_regime = regime.detect_regime(df_1h, df_4h)

        # ── Run all four strategies ──────────────────────────────────────────
        candidates: list[tuple[int, dict, str]] = []

        # Strategy 1: Trend Following
        trend_score, trend_details = _trend_strategy(df_1h, df_4h, df_15m)
        if trend_score != 0:
            candidates.append((trend_score, trend_details, "trend_follow"))

        # Strategy 2: Momentum Breakout
        mom_score, mom_details = _momentum_strategy(df_1h, df_4h)
        if mom_score != 0:
            candidates.append((mom_score, mom_details, "momentum"))

        # Strategy 3: Mean Reversion
        funding_rate = filters.fetch_funding_rate(exchange, symbol)
        mr_score, mr_details = _mean_reversion_strategy(df_1h, df_4h, funding_rate)
        if mr_score != 0:
            candidates.append((mr_score, mr_details, "mean_revert"))

        # Strategy 4: Volatility Breakout
        vol_score, vol_details = _volatility_breakout_strategy(df_1h, df_4h)
        if vol_score != 0:
            candidates.append((vol_score, vol_details, "breakout"))

        # ── Select the best signal across strategies ─────────────────────────
        best_score, best_details, best_strategy, best_conf = _select_best_signal(
            candidates, market_regime
        )

        # ── Post-selection filters ────────────────────────────────────────────
        # Funding rate filter (applied to the selected signal)
        if best_score != 0 and best_strategy not in ("mean_revert",):
            # Mean-revert already uses funding, don't double-filter
            if not filters.funding_ok(funding_rate):
                log.debug("VETO %s: funding rate extreme — %s", symbol, best_strategy)
                best_score = 0
                best_details["funding_veto"] = "extreme funding"
            elif best_score != 0 and funding_rate is not None:
                bias = filters.funding_bias(funding_rate)
                if bias != 0:
                    best_score += bias
                    best_details["funding_bias"] = f"{'+' if bias > 0 else ''}{bias}"

        # OI confirmation (only for non-mean-revert strategies)
        if config.REQUIRE_OI_CONFIRMATION and best_score != 0 and best_strategy != "mean_revert":
            oi = filters.oi_trend(exchange, symbol)
            best_details["oi_trend"] = oi
            if best_score > 0 and oi != "up":
                log.debug("VETO %s long: OI not rising (%s)", symbol, oi)
                best_score = 0
                best_details["oi_veto"] = "long needs rising OI"
            elif best_score < 0 and oi == "down":
                log.debug("VETO %s short: OI falling (%s)", symbol, oi)
                best_score = 0
                best_details["oi_veto"] = "short rejected, OI falling"

        # ── Build final signal ───────────────────────────────────────────────
        direction = "long" if best_score > 0 else "short" if best_score < 0 else "neutral"
        latest = df_1h.iloc[-1]
        atr_val = float(latest["atr"]) if not pd.isna(latest["atr"]) else 0.0
        atr_pct_val = float(latest["atr_pct"]) if not pd.isna(latest["atr_pct"]) else 0.0

        # Re-grade after post-filters
        final_conf = _grade_confidence(best_score, best_strategy)

        # Compute entry quality (composite 0.0-1.0)
        entry_quality = _compute_entry_quality(best_score, best_strategy, market_regime, latest)

        signals.append(Signal(
            symbol=symbol,
            direction=direction,
            score=best_score,
            confidence=final_conf,
            strategy=best_strategy,
            regime=market_regime.regime,
            atr=atr_val,
            atr_pct=atr_pct_val,
            price=float(latest["close"]),
            details=best_details,
            entry_quality=entry_quality,
        ))

    signals.sort(key=lambda s: abs(s.score), reverse=True)
    return signals


def _compute_entry_quality(
    score: int, strategy: str, market_regime: regime.MarketRegime, latest: pd.Series
) -> float:
    """Compute a composite entry quality score 0.0-1.0."""
    quality = 0.0
    abs_score = abs(score)

    # Score component (0-0.4)
    quality += min(abs_score / 10.0, 0.4)

    # Regime alignment (0-0.3)
    recommended = regime.best_strategy_for_regime(market_regime)
    if strategy == recommended:
        quality += 0.3
    elif strategy != "none":
        quality += 0.1

    # Trend strength (0-0.2)
    quality += market_regime.trend_strength * 0.2

    # Volume confirmation (0-0.1)
    vol_ratio = latest.get("vol_ratio")
    if not pd.isna(vol_ratio) and vol_ratio > 2.0:
        quality += 0.1

    return min(quality, 1.0)
