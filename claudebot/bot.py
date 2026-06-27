"""Main bot — orchestrates scanning, analysis, risk checks, and trade execution in a loop."""

from __future__ import annotations
import datetime as _dt
import json
import logging
import time
from dataclasses import asdict, is_dataclass
from pathlib import Path

import ccxt

import config
import notifier
import scanner
import signal_tracker
import signals
import risk
import tracking
import trader
import wallet

# When True, the bot scans + analyses + alerts but never places orders.
# Set by run.py via the --signals-only flag.
NO_TRADE_MODE = False

LATEST_SCAN_FILE = Path(__file__).parent / "latest_scan.json"
ACTIONABLE_LOG = Path(__file__).parent / "actionable_signals.csv"

log = logging.getLogger(__name__)


def _now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_latest_scan(sigs: list, scanned_pairs: list[str]) -> None:
    """Persist the latest scan to disk so the Streamlit dashboard can read it."""
    try:
        data = {
            "ts": _now_iso(),
            "scanned_pairs": scanned_pairs,
            "signals": [
                {
                    "symbol": s.symbol,
                    "direction": s.direction,
                    "score": s.score,
                    "price": s.price,
                    "atr": s.atr,
                    "atr_pct": s.atr_pct,
                    "details": s.details,
                }
                for s in sigs
            ],
        }
        LATEST_SCAN_FILE.write_text(json.dumps(data, indent=2))
    except Exception as e:
        log.warning("Failed to write latest_scan.json: %s", e)


def _log_actionable(sig, params) -> None:
    """Append an actionable signal to actionable_signals.csv."""
    import csv
    header = [
        "ts_utc", "symbol", "direction", "score", "leverage", "entry",
        "stop_loss", "take_profit", "trailing_callback_pct",
    ]
    new_file = not ACTIONABLE_LOG.exists() or ACTIONABLE_LOG.stat().st_size == 0
    try:
        with ACTIONABLE_LOG.open("a", newline="") as f:
            w = csv.writer(f)
            if new_file:
                w.writerow(header)
            w.writerow([
                _now_iso(), sig.symbol, sig.direction, sig.score,
                params.leverage, sig.price, params.stop_loss, params.take_profit,
                params.trailing_callback_pct or "",
            ])
    except Exception as e:
        log.warning("Failed to log actionable signal: %s", e)


def create_exchange() -> ccxt.binanceusdm:
    """Instantiate the CCXT Binance USD-M futures exchange object."""
    ex = ccxt.binanceusdm({
        "apiKey": config.API_KEY,
        "secret": config.API_SECRET,
        "enableRateLimit": True,
        "options": {
            "defaultType": "future",
            "adjustForTimeDifference": True,
        },
    })
    if config.TESTNET:
        ex.set_sandbox_mode(True)
        log.info("Running in TESTNET mode")
    else:
        log.info("Running in MAINNET mode — real money!")
    ex.load_markets()
    return ex


def run_cycle(exchange: ccxt.binanceusdm) -> None:
    """Execute one full scan → analyse → trade cycle."""
    # ── Wallet check ─────────────────────────────────────────────────────────
    balance = wallet.get_futures_balance(exchange)
    free = wallet.get_free_balance(exchange)
    positions = trader.get_open_positions(exchange)
    unrealized = sum(float(p.get("unrealizedPnl", 0) or 0) for p in positions)
    log.info("Futures wallet: total=%.2f USDT | free=%.2f USDT", balance, free)

    tracking.log_snapshot(balance, free, unrealized, positions)
    wallet.record_initial_balance(balance)

    if balance < config.MIN_TRADING_BALANCE_USDT and not NO_TRADE_MODE:
        log.warning("Balance too low (%.2f) — waiting for funds", balance)
        return

    if not NO_TRADE_MODE:
        # ── Liquidation safety check ─────────────────────────────────────────
        closed = trader.emergency_close_if_near_liquidation(exchange)
        if closed:
            balance = wallet.get_futures_balance(exchange)
            free = wallet.get_free_balance(exchange)

        # ── Drawdown guard ───────────────────────────────────────────────────
        if wallet.check_drawdown(balance):
            log.warning("Drawdown limit reached — skipping this cycle")
            return

        # ── Daily loss circuit breaker ───────────────────────────────────────
        if wallet.check_daily_loss(balance):
            log.warning("Daily loss limit reached — halting trading until UTC midnight")
            return

        # ── Profit protection ────────────────────────────────────────────────
        wallet.maybe_transfer_profit(exchange, balance)
        balance = wallet.get_futures_balance(exchange)
        free = wallet.get_free_balance(exchange)

    # ── Open positions ───────────────────────────────────────────────────────
    if NO_TRADE_MODE:
        open_syms: set[str] = set()
        slots = max(config.MAX_OPEN_POSITIONS, 5)  # alert on up to 5 signals/cycle
    else:
        open_syms = trader.get_open_symbols(exchange)
        open_count = len(open_syms)
        log.info("Open positions: %d / %d max", open_count, config.MAX_OPEN_POSITIONS)
        if open_count >= config.MAX_OPEN_POSITIONS:
            log.info("Max positions reached — nothing to do")
            return
        slots = config.MAX_OPEN_POSITIONS - open_count

    # ── Scan market ──────────────────────────────────────────────────────────
    pairs = scanner.fetch_top_pairs(exchange)
    if not pairs:
        log.warning("Scanner returned no pairs")
        return

    # ── Analyse signals ──────────────────────────────────────────────────────
    all_signals = signals.analyse(exchange, pairs)
    _write_latest_scan(all_signals, pairs)

    # ── Check exits on tracked paper recommendations ─────────────────────────
    # This is what produces the "time to sell" Telegram alerts.
    prices_now = {s.symbol: s.price for s in all_signals}
    dirs_now = {s.symbol: s.direction for s in all_signals}
    closed_recs = signal_tracker.update_open_against_prices(
        prices_now, dirs_now, on_close=notifier.notify_signal_exit,
    )
    if closed_recs:
        log.info("Closed %d tracked paper recommendation(s) this cycle", len(closed_recs))

    actionable = [
        s for s in all_signals
        if abs(s.score) >= config.MIN_SCORE_THRESHOLD
        and s.direction != "neutral"
        and s.symbol not in open_syms
    ]

    if not actionable:
        log.info("No actionable signals this cycle")
        _log_top_signals(all_signals)
        return

    log.info("Actionable signals: %d", len(actionable))
    for sig in actionable[:5]:
        log.info(
            "  %s %s score=%d atr_pct=%.3f%% | %s",
            sig.direction.upper(), sig.symbol, sig.score,
            sig.atr_pct * 100, sig.details,
        )

    # ── Build & execute trades ───────────────────────────────────────────────
    trades_placed = 0
    signals_alerted = 0

    for sig in actionable:
        if trades_placed >= slots:
            break
        current_free = wallet.get_free_balance(exchange)
        params = risk.build_trade(sig, balance, current_free, exchange)
        if params is None:
            continue

        if NO_TRADE_MODE:
            _log_actionable(sig, params)
            notifier.notify_actionable_signal(sig, params)
            signals_alerted += 1
            trades_placed += 1  # count as a "slot" used so we don't spam dups in the same cycle
        else:
            success = trader.execute_trade(exchange, params)
            if success:
                trades_placed += 1
                time.sleep(1)

    if NO_TRADE_MODE:
        log.info("Cycle complete — alerted %d actionable signal(s) (no trades placed)", signals_alerted)
    else:
        log.info("Cycle complete — placed %d new trades", trades_placed)


def _log_top_signals(sigs: list[signals.Signal]) -> None:
    """Log the top 5 signals even if none were actionable (useful for debugging)."""
    top = sigs[:5]
    if not top:
        return
    log.info("Top signals (below threshold):")
    for s in top:
        log.info("  %s %s score=%d | %s", s.direction, s.symbol, s.score, s.details)


def _heartbeat(exchange: ccxt.binanceusdm) -> None:
    """Log a short 'alive' line with balance and open-position count."""
    try:
        bal = wallet.get_futures_balance(exchange)
        free = wallet.get_free_balance(exchange)
        positions = trader.get_open_positions(exchange)
        unrealized = sum(float(p.get("unrealizedPnl", 0) or 0) for p in positions)
        log.info(
            "heartbeat: alive | balance=%.2f USDT | open=%d | uPnL=%+.2f",
            bal, len(positions), unrealized,
        )
        tracking.log_snapshot(bal, free, unrealized, positions)
        _maybe_daily_summary(bal)
    except Exception as e:
        log.warning("heartbeat failed: %s", e)


# Track last day we sent a summary so we only send once per UTC day.
_last_summary_date: str | None = None


def _maybe_daily_summary(current_balance: float) -> None:
    """Send a daily summary to Telegram once per UTC day."""
    global _last_summary_date
    import datetime as _dt
    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    if _last_summary_date == today:
        return
    if _last_summary_date is None:
        # First run today — don't fire an immediate summary; wait until next day flip.
        _last_summary_date = today
        return
    _last_summary_date = today
    try:
        notifier.notify_daily_summary(tracking.summary())
    except Exception as e:
        log.debug("daily summary send failed: %s", e)


def main_loop() -> None:
    """Run the bot forever.

    The outer tick runs every HEARTBEAT_SECONDS. A full scan/analyse/trade
    cycle only runs every SCAN_INTERVAL_SECONDS; intermediate ticks just log
    a heartbeat and check for liquidation danger. This gives fast safety
    reactions without hammering the API on every heartbeat.
    """
    exchange = create_exchange()

    log.info("=" * 60)
    log.info("Binance Futures Trading Bot started")
    log.info(
        "Testnet: %s | Scan every: %ds | Heartbeat every: %ds",
        config.TESTNET, config.SCAN_INTERVAL_SECONDS, config.HEARTBEAT_SECONDS,
    )
    log.info(
        "Max positions: %d | Risk/trade: %.1f%% | Leverage mode: %s (cap %dx)",
        config.MAX_OPEN_POSITIONS, config.RISK_PER_TRADE * 100,
        config.LEVERAGE_MODE, config.MAX_LEVERAGE,
    )
    log.info(
        "Exit: SL=%s (%.2f%% TSL) | TP=%s (%.2f%%)",
        config.SL_MODE, config.TSL_CALLBACK_PCT,
        config.TP_MODE, config.TP_FIXED_PCT * 100,
    )
    log.info("=" * 60)

    last_full_cycle = 0.0

    while True:
        try:
            now = time.time()
            if now - last_full_cycle >= config.SCAN_INTERVAL_SECONDS:
                run_cycle(exchange)
                last_full_cycle = now
            else:
                _heartbeat(exchange)
                trader.emergency_close_if_near_liquidation(exchange)
        except ccxt.NetworkError as e:
            log.error("Network error: %s — retrying next tick", e)
        except ccxt.ExchangeError as e:
            log.error("Exchange error: %s — retrying next tick", e)
        except KeyboardInterrupt:
            log.info("Shutting down gracefully...")
            break
        except Exception as e:
            log.exception("Unexpected error: %s", e)

        try:
            time.sleep(config.HEARTBEAT_SECONDS)
        except KeyboardInterrupt:
            log.info("Shutting down gracefully...")
            break
