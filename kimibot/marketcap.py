"""Market-cap lookup via CoinGecko, with 24h disk cache.

This is intentionally simple: we fetch the top ~500 coins by market cap once
per day and match by ticker symbol. If a coin is not in that list, its market
cap is below roughly $20M and it automatically fails the filter.

CoinGecko's public endpoint is free and unkeyed, but rate-limited (~10–30
calls/min). Caching keeps us well under that.
"""

from __future__ import annotations
import json
import logging
import time
from pathlib import Path

import requests

log = logging.getLogger(__name__)

CACHE_FILE = Path(__file__).parent / "marketcap_cache.json"
CACHE_TTL = 24 * 3600   # refresh once a day
COINGECKO_URL = "https://api.coingecko.com/api/v3/coins/markets"
PAGES_TO_FETCH = 2      # 250 per page → top 500 coins


def _load_cache() -> dict:
    if not CACHE_FILE.exists():
        return {}
    try:
        return json.loads(CACHE_FILE.read_text())
    except Exception:
        return {}


def _save_cache(cache: dict) -> None:
    try:
        CACHE_FILE.write_text(json.dumps(cache))
    except Exception as e:
        log.warning("Failed to write marketcap cache: %s", e)


def _fetch_fresh() -> dict:
    """Fetch top N coins from CoinGecko and return symbol→market_cap_usd dict."""
    data: dict[str, float] = {}
    for page in range(1, PAGES_TO_FETCH + 1):
        try:
            resp = requests.get(
                COINGECKO_URL,
                params={
                    "vs_currency": "usd",
                    "order": "market_cap_desc",
                    "per_page": 250,
                    "page": page,
                },
                timeout=10,
            )
            resp.raise_for_status()
            for coin in resp.json():
                sym = (coin.get("symbol") or "").upper()
                mcap = coin.get("market_cap")
                if sym and isinstance(mcap, (int, float)) and mcap > 0:
                    # If the same symbol appears twice (different chains), keep the higher
                    if sym not in data or mcap > data[sym]:
                        data[sym] = float(mcap)
            time.sleep(1.2)  # gentle on their free tier
        except Exception as e:
            log.warning("CoinGecko page %d fetch failed: %s", page, e)
    return data


def get_market_cap_map() -> dict:
    """Return a cached symbol → market-cap-USD dict, refreshing once per day."""
    cache = _load_cache()
    now = time.time()
    fetched_at = cache.get("_fetched_at", 0)
    data = cache.get("data", {})
    if data and now - fetched_at < CACHE_TTL:
        return data

    log.info("Refreshing CoinGecko market-cap data...")
    fresh = _fetch_fresh()
    if fresh:
        cache = {"_fetched_at": now, "data": fresh}
        _save_cache(cache)
        log.info("Cached market caps for %d coins", len(fresh))
        return fresh

    # Refresh failed — fall back to whatever stale data we have rather than
    # breaking the bot entirely.
    if data:
        log.warning("Using stale market-cap cache (refresh failed)")
        return data
    return {}


def get_market_cap_usd(base_symbol: str) -> float | None:
    """Return USD market cap for a base ticker like 'BTC', or None if unknown."""
    data = get_market_cap_map()
    return data.get(base_symbol.upper())


def passes_marketcap_filter(ccxt_symbol: str, min_mcap_usd: float) -> bool:
    """Return True if the base asset's market cap is >= min_mcap_usd.

    `ccxt_symbol` looks like "BTC/USDT:USDT". We extract "BTC" as the base.
    Unknown symbols (not in CoinGecko top 500) return False, which means
    they are below ~$20M market cap — that's the intended behaviour.
    """
    if min_mcap_usd <= 0:
        return True  # filter disabled
    base = ccxt_symbol.split("/")[0].upper()
    mcap = get_market_cap_usd(base)
    if mcap is None:
        log.debug("Market cap unknown for %s — rejecting (likely < $20M)", base)
        return False
    return mcap >= min_mcap_usd
