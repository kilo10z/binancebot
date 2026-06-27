"""Market scanner — picks USDT-M futures pairs by volume + ADX + regime filter.

Enhanced with optional regime-aware filtering: in trending markets, prioritize
strong-trend pairs. In ranging conditions, be more selective.
"""

from __future__ import annotations
import logging
from typing import TYPE_CHECKING

import pandas as pd

import config
import indicators
import regime

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


def _top_by_volume(exchange: "ccxt.binanceusdm") -> list[tuple[str, float]]:
    """Return [(symbol, quoteVolume), ...] sorted by 24h quote volume."""
    try:
        exchange.load_markets(True)
        tickers = exchange.fetch_tickers()
    except Exception as e:
        log.error("Failed to fetch tickers: %s", e)
        return []

    candidates: list[tuple[str, float]] = []
    for symbol, ticker in tickers.items():
        if not symbol.endswith("/USDT:USDT"):
            continue
        quote_vol = ticker.get("quoteVolume") or 0
        if quote_vol < config.MIN_24H_VOLUME_USDT:
            continue
        candidates.append((symbol, float(quote_vol)))

    candidates.sort(key=lambda x: x[1], reverse=True)
    return candidates[: config.TOP_PAIRS_PREFILTER]


def _adx_for(exchange: "ccxt.binanceusdm", symbol: str) -> float | None:
    """Return the latest ADX(14) value on the analysis timeframe, or None on failure."""
    try:
        raw = exchange.fetch_ohlcv(symbol, config.ANALYSIS_TIMEFRAME, limit=50)
    except Exception as e:
        log.debug("ADX fetch failed for %s: %s", symbol, e)
        return None
    if not raw or len(raw) < 30:
        return None
    df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
    try:
        df = indicators.compute_all(df)
    except Exception as e:
        log.debug("ADX compute failed for %s: %s", symbol, e)
        return None
    adx_val = df["adx"].iloc[-1]
    if pd.isna(adx_val):
        return None
    return float(adx_val)


def fetch_top_pairs(exchange: "ccxt.binanceusdm", regime_filter: bool = True) -> list[str]:
    """Return the top N USDT-M pairs by volume with ADX and optional regime filter.

    Two-stage filter: volume (cheap) → ADX (moderate) → regime (optional, expensive).
    The regime filter detects the market regime for each candidate and:
      - Prioritizes "strong_trend" and "momentum" regimes (best trading conditions)
      - Accepts "volatile_breakout" with caution
      - Deprioritizes "ranging" (harder to trade profitably)
      - Accepts "weak_trend" if ADX is decent
    """
    by_vol = _top_by_volume(exchange)
    if not by_vol:
        log.warning("Scanner: no pairs passed volume filter")
        return []

    trending: list[str] = []
    regime_boosted: list[str] = []  # strong-trend/momentum pairs get priority

    for symbol, _ in by_vol:
        adx = _adx_for(exchange, symbol)
        if adx is None:
            continue
        if adx < config.MIN_ADX:
            log.debug("ADX low %s = %.1f (need >= %d)", symbol, adx, config.MIN_ADX)
            continue

        log.debug("ADX OK  %s = %.1f", symbol, adx)

        # Optional regime filter
        if regime_filter:
            try:
                mr = regime.regime_for_symbol(exchange, symbol)
                if mr.regime in ("strong_trend", "momentum"):
                    regime_boosted.append(symbol)
                    log.debug("REGIME BOOST %s: %s (strength=%.2f)",
                              symbol, mr.regime, mr.trend_strength)
                elif mr.regime == "ranging" and adx < 28:
                    # Skip low-ADX ranging pairs — they're chop
                    log.debug("REGIME SKIP %s: ranging + weak ADX", symbol)
                    continue
                else:
                    trending.append(symbol)
            except Exception as e:
                log.debug("Regime check failed for %s: %s", symbol, e)
                trending.append(symbol)
        else:
            trending.append(symbol)

        # Fill from boosted list first, then normal trending
        combined = regime_boosted + trending
        if len(combined) >= config.TOP_PAIRS_COUNT:
            break

    final = (regime_boosted + trending)[:config.TOP_PAIRS_COUNT]
    log.info(
        "Scanner: %d volume candidates → %d ADX-OK → %d regime-filtered (top %d)",
        len(by_vol), len(trending) + len(regime_boosted), len(final), config.TOP_PAIRS_COUNT,
    )
    if regime_boosted:
        log.info("  Regime-boosted (strong trend/momentum): %s", ", ".join(regime_boosted[:5]))
    return final
