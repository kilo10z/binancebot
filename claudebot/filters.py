"""Trade-entry filters derived from Binance futures market microstructure.

Three independent gates plus a small directional hint:

1. `listing_age_ok`  — reject pairs listed less than MIN_LISTING_DAYS ago.
2. `funding_ok`      — reject pairs where funding rate is extreme (crowded).
3. `oi_trend`        — returns 'up' / 'down' / 'flat' so the caller can
                       require rising open interest to confirm a directional move.

Also exposes `funding_bias(rate)` which returns a mild directional nudge:
very positive funding = market is over-long → slight short bias, and vice versa.
"""

from __future__ import annotations
import logging
import time
from typing import TYPE_CHECKING

import config

if TYPE_CHECKING:
    import ccxt

log = logging.getLogger(__name__)


# ── Listing age ──────────────────────────────────────────────────────────────

def listing_age_ok(exchange: "ccxt.binanceusdm", symbol: str) -> bool:
    """Return True if the pair has been listed for at least MIN_LISTING_DAYS."""
    if config.MIN_LISTING_DAYS <= 0:
        return True
    try:
        market = exchange.market(symbol)
        onboard_ms = None
        info = market.get("info", {}) or {}
        raw = info.get("onboardDate") or info.get("deliveryDate")
        if raw:
            onboard_ms = int(raw)
        if not onboard_ms:
            return True  # unknown → don't block
        age_days = (time.time() * 1000 - onboard_ms) / (1000 * 86400)
        if age_days < config.MIN_LISTING_DAYS:
            log.debug("%s listed %.1f days ago — too new", symbol, age_days)
            return False
        return True
    except Exception as e:
        log.debug("listing_age_ok failed for %s: %s", symbol, e)
        return True


# ── Funding rate ─────────────────────────────────────────────────────────────

def fetch_funding_rate(exchange: "ccxt.binanceusdm", symbol: str) -> float | None:
    """Return the current 8h funding rate (as a decimal fraction), or None."""
    try:
        fr = exchange.fetch_funding_rate(symbol)
        rate = fr.get("fundingRate")
        if rate is None:
            return None
        return float(rate)
    except Exception as e:
        log.debug("fetch_funding_rate failed for %s: %s", symbol, e)
        return None


def funding_ok(rate: float | None) -> bool:
    """Reject pairs with extreme funding — usually signals overcrowded positioning."""
    if rate is None:
        return True
    return abs(rate) <= config.MAX_FUNDING_RATE


def funding_bias(rate: float | None) -> int:
    """Small directional hint from funding.

    Positive funding (longs paying shorts) means the market is over-long, which
    often precedes a flush — so we lean *short* (-1). Negative funding means
    shorts are paying, so longs often win (+1). Magnitude is always 1.
    """
    if rate is None:
        return 0
    if rate > config.FUNDING_BIAS_THRESHOLD:
        return -1
    if rate < -config.FUNDING_BIAS_THRESHOLD:
        return 1
    return 0


# ── Open interest ────────────────────────────────────────────────────────────

def oi_trend(exchange: "ccxt.binanceusdm", symbol: str) -> str:
    """Return 'up', 'down', or 'flat' based on recent open-interest change.

    We compare the latest OI against N periods ago on the analysis timeframe.
    Rising OI + rising price = real money backing the move. Falling OI means
    the move is driven by position closures, which is less reliable.
    """
    if config.OI_TREND_LOOKBACK <= 0:
        return "flat"
    try:
        history = exchange.fetch_open_interest_history(
            symbol,
            timeframe=config.ANALYSIS_TIMEFRAME,
            limit=config.OI_TREND_LOOKBACK + 1,
        )
    except Exception as e:
        log.debug("fetch_open_interest_history failed for %s: %s", symbol, e)
        return "flat"

    if not history or len(history) < 2:
        return "flat"

    def _oi_value(entry: dict) -> float | None:
        val = (
            entry.get("openInterestAmount")
            or entry.get("openInterestValue")
            or entry.get("openInterest")
        )
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    first = _oi_value(history[0])
    last = _oi_value(history[-1])
    if first is None or last is None or first <= 0:
        return "flat"
    change = (last - first) / first
    if change >= config.OI_TREND_MIN_CHANGE:
        return "up"
    if change <= -config.OI_TREND_MIN_CHANGE:
        return "down"
    return "flat"
