"""Scalping bot loop — high-frequency, high-leverage, short-hold trading.

Monitors 1m/5m candles on liquid pairs, enters on momentum bursts,
uses tight stops (0.1-0.3%), targets 0.3-1.0%, holds 30s-5min.

RATE-LIMIT OPTIMIZED:
  - Symbol list cached for 5 min (not fetched every scan)
  - 5m trend data only fetched for top 3 candidates with signals
  - No scanning while a position is open (just position checks)
  - Hard cap: sleeps if approaching rate limit
"""

from __future__ import annotations
import logging
import time
from datetime import datetime, timezone
from typing import Optional

import ccxt

import config
import notifier
import scalper
import risk_scalp
import trader
import wallet

log = logging.getLogger("scalper")


# Track open scalp position
_open_position: Optional[dict] = None
_entry_time: Optional[datetime] = None

# Rate limit tracking
_rate_limit_used: int = 0       # estimated weight used this minute
_rate_limit_reset: float = 0.0  # timestamp when we reset the counter


def _track_api_call(weight: int = 1) -> None:
    """Track estimated API weight. If approaching limit, sleep."""
    global _rate_limit_used, _rate_limit_reset
    now = time.time()
    if now > _rate_limit_reset:
        _rate_limit_used = 0
        _rate_limit_reset = now + 60
    _rate_limit_used += weight
    # If > 70% of limit used, slow down
    if _rate_limit_used > 1680:  # 70% of 2400
        sleep_time = max(_rate_limit_reset - now, 5)
        log.warning("Rate limit buffer: %.0fs until reset. Sleeping %.0fs...", sleep_time, sleep_time)
        time.sleep(sleep_time)
        _rate_limit_used = 0
        _rate_limit_reset = time.time() + 60


def create_exchange() -> ccxt.binanceusdm:
    """Create exchange connection with rate limiting enabled."""
    ex = ccxt.binanceusdm({
        "apiKey": config.API_KEY,
        "secret": config.API_SECRET,
        "enableRateLimit": True,
        "options": {"defaultType": "future", "adjustForTimeDifference": True},
    })
    if config.TESTNET:
        ex.set_sandbox_mode(True)
        log.info("TESTNET mode")
    else:
        log.info("MAINNET mode — REAL MONEY")
    ex.load_markets()
    return ex


# Cached symbol list
cached_symbols: list[str] = []
cached_symbols_ts: float = 0.0
CACHED_SYMBOLS_TTL: float = 300.0  # 5 minutes


def get_scalp_symbols(exchange: ccxt.binanceusdm) -> list[str]:
    """Fetch top N USDT-M perpetuals by 24h volume. Cached for 5 minutes.

    Returns the cached list if < 5 min old to avoid hitting rate limits.
    """
    global cached_symbols, cached_symbols_ts

    now = time.time()
    if cached_symbols and (now - cached_symbols_ts) < CACHED_SYMBOLS_TTL:
        log.debug("Using cached symbol list (%d symbols, %.0fs old)",
                  len(cached_symbols), now - cached_symbols_ts)
        return cached_symbols

    try:
        _track_api_call(weight=20)
        tickers = exchange.fetch_tickers()
    except Exception as e:
        log.error("Failed to fetch tickers: %s", e)
        return cached_symbols if cached_symbols else []

    candidates: list[tuple[str, float]] = []
    for symbol, ticker in tickers.items():
        if not symbol.endswith("/USDT:USDT"):
            continue
        quote_vol = ticker.get("quoteVolume") or 0
        if quote_vol < config.SCALP_MIN_VOLUME_24H:
            continue
        candidates.append((symbol, float(quote_vol)))

    candidates.sort(key=lambda x: x[1], reverse=True)
    top = [s for s, _ in candidates[:config.SCALP_TOP_N]]

    if not top:
        log.error("No symbols passed volume filter (min $%s 24h)",
                  f"{config.SCALP_MIN_VOLUME_24H:,.0f}")
        return cached_symbols if cached_symbols else []

    cached_symbols = top
    cached_symbols_ts = now
    log.info("Updated symbol list: top %d by volume | %s",
             len(top), ", ".join(top[:8]) + ("..." if len(top) > 8 else ""))
    return top


def execute_scalp_entry(exchange: ccxt.binanceusdm, params: risk_scalp.ScalpTradeParams) -> bool:
    """Execute a scalp entry with stop-loss and take-profit."""
    side = "buy" if params.direction == "long" else "sell"

    try:
        _track_api_call(weight=1)
        exchange.set_leverage(params.leverage, params.symbol)
    except Exception as e:
        log.warning("set_leverage: %s", e)

    try:
        _track_api_call(weight=1)
        exchange.set_margin_mode("isolated", params.symbol)
    except Exception:
        pass

    try:
        _track_api_call(weight=1)
        order = exchange.create_order(
            symbol=params.symbol,
            type="market",
            side=side,
            amount=params.quantity,
        )
        fill_price = float(order.get("average", params.entry_price) or params.entry_price)
        log.info(
            "ENTRY %s %s | qty=%.4f | fill=%.4f | margin=%.2f USDT",
            side.upper(), params.symbol, params.quantity, fill_price, params.margin,
        )
    except Exception as e:
        log.error("Entry FAILED %s: %s", params.symbol, e)
        return False

    # Place stop-loss
    close_side = "sell" if params.direction == "long" else "buy"
    try:
        _track_api_call(weight=1)
        exchange.create_order(
            symbol=params.symbol,
            type="STOP_MARKET",
            side=close_side,
            amount=params.quantity,
            params={"stopPrice": params.stop_price, "reduceOnly": True},
        )
        log.info("SL placed for %s at %.4f", params.symbol, params.stop_price)
    except Exception as e:
        log.error("SL FAILED for %s: %s — position unprotected!", params.symbol, e)

    # Place take-profit
    try:
        _track_api_call(weight=1)
        exchange.create_order(
            symbol=params.symbol,
            type="TAKE_PROFIT_MARKET",
            side=close_side,
            amount=params.quantity,
            params={"stopPrice": params.target_price, "reduceOnly": True},
        )
        log.info("TP placed for %s at %.4f", params.symbol, params.target_price)
    except Exception as e:
        log.error("TP FAILED for %s: %s", params.symbol, e)

    # Send notification
    emoji = "🟢" if params.direction == "long" else "🔴"
    notifier.send(
        f"<b>{emoji} SCALP ENTRY — {params.direction.upper()} {params.symbol}</b>\n"
        f"Entry: {fill_price:.4f}\n"
        f"SL: {params.stop_price:.4f} ({abs(params.stop_price - fill_price) / fill_price * 100:.3f}%)\n"
        f"TP: {params.target_price:.4f} ({abs(params.target_price - fill_price) / fill_price * 100:.3f}%)\n"
        f"Leverage: {params.leverage}x | Margin: {params.margin:.2f} USDT\n"
        f"Setup: {params.setup_type}",
        kind=f"scalp_entry:{params.symbol}",
    )

    return True


def check_position_exit(exchange: ccxt.binanceusdm, symbol: str) -> tuple[bool, float]:
    """Check if scalp position is closed. Returns (is_closed, realized_pnl)."""
    try:
        _track_api_call(weight=5)
        positions = exchange.fetch_positions([symbol])
        for p in positions:
            if p.get("symbol") == symbol and abs(float(p.get("contracts", 0) or 0)) > 0:
                upnl = float(p.get("unrealizedPnl", 0) or 0)
                return False, upnl
        # Position not found = closed
        _track_api_call(weight=5)
        trades = exchange.fetch_my_trades(symbol, limit=5)
        pnl = sum(float(t.get("realizedPnl", 0) or 0) for t in trades[-3:])
        return True, pnl
    except Exception as e:
        log.debug("Position check failed: %s", e)
        return False, 0.0


def close_position_now(exchange: ccxt.binanceusdm, symbol: str, direction: str) -> float:
    """Close position at market. Returns realized PnL."""
    try:
        close_side = "sell" if direction == "long" else "buy"
        _track_api_call(weight=5)
        positions = exchange.fetch_positions([symbol])
        size = 0.0
        for p in positions:
            if p.get("symbol") == symbol:
                size = abs(float(p.get("contracts", 0) or 0))
                break
        if size <= 0:
            return 0.0

        _track_api_call(weight=1)
        exchange.create_order(
            symbol=symbol, type="market", side=close_side,
            amount=size, params={"reduceOnly": True},
        )
        log.info("CLOSED %s at market", symbol)
        time.sleep(1)

        try:
            _track_api_call(weight=1)
            exchange.cancel_all_orders(symbol)
        except Exception:
            pass

        _track_api_call(weight=5)
        trades = exchange.fetch_my_trades(symbol, limit=5)
        pnl = sum(float(t.get("realizedPnl", 0) or 0) for t in trades[-3:])
        return pnl
    except Exception as e:
        log.error("Close failed %s: %s", symbol, e)
        return 0.0


def run_scalp_loop() -> None:
    """Main scalping loop. Rate-limit aware."""
    exchange = create_exchange()
    symbols = get_scalp_symbols(exchange)

    if not symbols:
        log.error("No valid symbols. Exiting.")
        return

    log.info("=" * 60)
    log.info("SCALPING BOT v3")
    log.info("Scanning: top %d by volume (updated every 5 min)", config.SCALP_TOP_N)
    log.info("Leverage: up to %dx | Risk/trade: auto-scaled | Max trades/day: %d",
             config.MAX_LEVERAGE_SCALP, config.MAX_TRADES_PER_DAY)
    log.info("API: rate-limit tracking enabled | Scans only when no position open")
    log.info("THIS IS HIGH RISK — 50-100x LEVERAGE — ONLY MONEY YOU CAN LOSE")
    log.info("=" * 60)

    global _open_position, _entry_time

    last_scan = 0.0

    while True:
        try:
            now = time.time()

            # ── Check daily limits (wallet-scaled) ──────────────────────────
            _track_api_call(weight=1)
            wallet_balance = wallet.get_futures_balance(exchange)
            ok, reason = risk_scalp.can_trade_today(wallet_balance)
            if not ok:
                if int(now) % 300 == 0:
                    log.info("Trading halted: %s", reason)
                time.sleep(config.SCALP_TICK_INTERVAL_SECONDS)
                continue

            # ── Refresh symbol list (cached, cheap) ─────────────────────────
            symbols = get_scalp_symbols(exchange)
            if not symbols:
                time.sleep(60)
                continue

            # ── Check open position ──────────────────────────────────────────
            if _open_position is not None:
                sym = _open_position["symbol"]
                direction = _open_position["direction"]

                # Check if closed by SL/TP
                closed, pnl = check_position_exit(exchange, sym)
                if closed:
                    log.info("Position closed: %s %s PnL=$%.2f", direction, sym, pnl)
                    risk_scalp.record_trade_result(pnl)
                    _open_position = None
                    _entry_time = None

                    emoji = "✅" if pnl > 0 else "🛑"
                    notifier.send(
                        f"<b>{emoji} SCALP CLOSED — {direction.upper()} {sym}</b>\n"
                        f"P&L: {pnl:+.2f} USDT\n"
                        f"Trades today: {risk_scalp.get_daily_stats()['trades_today']}",
                        kind=f"scalp_exit:{sym}",
                    )
                    time.sleep(2)
                    continue

                # Check time exit
                if _entry_time is not None:
                    hold_seconds = (datetime.now(timezone.utc) - _entry_time).total_seconds()
                    if hold_seconds > config.SCALP_MAX_HOLD_SECONDS:
                        log.info("TIME EXIT: %s held %.0fs", sym, hold_seconds)
                        pnl = close_position_now(exchange, sym, direction)
                        risk_scalp.record_trade_result(pnl)
                        _open_position = None
                        _entry_time = None
                        notifier.send(
                            f"<b>⏱ TIME EXIT — {direction.upper()} {sym}</b>\n"
                            f"P&L: {pnl:+.2f} USDT (held {hold_seconds:.0f}s)",
                            kind=f"scalp_time:{sym}",
                        )
                        time.sleep(2)
                        continue

                # Position still open — wait. DON'T scan while in a trade.
                time.sleep(config.SCALP_TICK_INTERVAL_SECONDS)
                continue

            # ── No position open — scan for entries ──────────────────────────
            if now - last_scan < config.SCALP_SCAN_INTERVAL_SECONDS:
                time.sleep(config.SCALP_TICK_INTERVAL_SECONDS)
                continue
            last_scan = now

            # Check minimum balance
            if wallet_balance < 10:
                log.warning("Wallet balance too low: %.2f", wallet_balance)
                time.sleep(60)
                continue

            # Scan all symbols (optimized: 1m only, 5m only for top signals)
            signals = scalper.scan_all_optimized(exchange, symbols)
            if not signals:
                continue

            # Log what we found
            log.info("Found %d scalp signal(s):", len(signals))
            for s in signals[:3]:
                log.info("  %s %s | conf=%s | setup=%s | SL=%.3f%% | TP=%.3f%% | R:R=%.1f",
                         s.direction, s.symbol, s.confidence, s.setup_type,
                         s.details.get("sl_pct", 0), s.details.get("tp_pct", 0),
                         s.details.get("rr", 0))

            # Take the best signal (A-grade only, or best B if no A)
            best = None
            for s in signals:
                if s.confidence == "A":
                    best = s
                    break
            if best is None:
                for s in signals:
                    if s.confidence == "B":
                        best = s
                        break

            if best is None:
                continue

            # Build trade parameters
            params = risk_scalp.build_scalp_trade(best, wallet_balance, exchange)
            if params is None:
                continue

            # Execute
            success = execute_scalp_entry(exchange, params)
            if success:
                _open_position = {
                    "symbol": params.symbol,
                    "direction": params.direction,
                    "quantity": params.quantity,
                    "entry": params.entry_price,
                    "stop": params.stop_price,
                    "target": params.target_price,
                }
                _entry_time = datetime.now(timezone.utc)
                log.info("Position opened: %s %s", params.direction, params.symbol)

                time.sleep(config.SCALP_TICK_INTERVAL_SECONDS)

        except ccxt.NetworkError as e:
            log.error("Network: %s", e)
            time.sleep(10)
        except ccxt.ExchangeError as e:
            # Check if rate limited
            if "429" in str(e) or "rate limit" in str(e).lower():
                log.warning("Rate limited! Sleeping 60s...")
                time.sleep(60)
            else:
                log.error("Exchange: %s", e)
                time.sleep(30)
        except KeyboardInterrupt:
            log.info("Shutting down...")
            break
        except Exception as e:
            log.exception("Error: %s", e)
            time.sleep(10)

    # Cleanup: close any open position on shutdown
    if _open_position is not None:
        log.info("Closing open position on shutdown...")
        close_position_now(exchange, _open_position["symbol"], _open_position["direction"])
