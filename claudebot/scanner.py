"""Market scanner — picks USDT-M futures pairs by volume + ADX trend strength."""

from __future__ import annotations
import logging
from typing import TYPE_CHECKING

import pandas as pd

import config
import indicators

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
        candidates.append((symbol, quote_vol))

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


def fetch_top_pairs(exchange: "ccxt.binanceusdm") -> list[str]:
    """Return the top N USDT-M pairs by volume with ADX above the threshold.

    Two-stage filter: first rank by 24h volume (cheap — one API call), then
    pull short candle histories only for the top candidates to compute ADX
    (expensive — one call per symbol). This keeps the scan fast even with
    hundreds of listed pairs.
    """
    by_vol = _top_by_volume(exchange)
    if not by_vol:
        log.warning("Scanner: no pairs passed volume filter")
        return []

    trending: list[str] = []
    for symbol, _ in by_vol:
        adx = _adx_for(exchange, symbol)
        if adx is None:
            continue
        if adx >= config.MIN_ADX:
            trending.append(symbol)
            log.debug("ADX OK  %s = %.1f", symbol, adx)
        else:
            log.debug("ADX low %s = %.1f (need >= %d)", symbol, adx, config.MIN_ADX)
        if len(trending) >= config.TOP_PAIRS_COUNT:
            break

    log.info(
        "Scanner: %d volume candidates → %d with ADX >= %d",
        len(by_vol), len(trending), config.MIN_ADX,
    )
    return trending
