"""Hybrid mode — semi-automatic trading.

The bot does the analysis and risk-sizing; YOU place the entry manually. Then
the bot takes over management:

  1. IDLE           — scan top-N pairs; when a strong signal appears, send a BUY
                      alert (pair, direction, leverage, quantity) and wait.
  2. AWAITING_ENTRY — poll the exchange for your manual fill. When detected,
                      attach exchange-side SL/TP. If you don't enter within
                      HYBRID_ENTRY_TIMEOUT_SECONDS, cancel and go back to IDLE.
  3. POSITION_OPEN  — monitor. SL/TP run on the exchange (fire even if offline).
                      If the live signal reverses, raise a SELL alert.
  4. AWAITING_SELL  — you have HYBRID_SELL_GRACE_SECONDS to close manually; if
                      you don't, the bot closes at market for you.

Only ONE position (or pending signal) at a time — no new BUY alert until the
current one is fully closed. A daily P&L summary is sent once per IST day.

State is persisted to hybrid_state.json so a restart resumes cleanly.
"""

from __future__ import annotations

import datetime as _dt
import json
import logging
import time
from pathlib import Path

import ccxt

import config
import notifier
import risk
import scanner
import signals as signals_module
import trader
import wallet
from risk import TradeParams

log = logging.getLogger(__name__)

STATE_FILE = Path(__file__).parent / "hybrid_state.json"
TRADES_FILE = Path(__file__).parent / "hybrid_trades.json"

IST = _dt.timezone(_dt.timedelta(minutes=config.IST_OFFSET_MINUTES))

# State machine values
IDLE = "IDLE"
AWAITING_ENTRY = "AWAITING_ENTRY"
POSITION_OPEN = "POSITION_OPEN"
AWAITING_SELL = "AWAITING_SELL"


# ─── Time helpers ─────────────────────────────────────────────────────────────


def _now() -> float:
    return time.time()


def _ist_now() -> _dt.datetime:
    return _dt.datetime.now(IST)


def _ist_date_str() -> str:
    return _ist_now().strftime("%Y-%m-%d")


# ─── State persistence ────────────────────────────────────────────────────────


def _default_state() -> dict:
    return {
        "state": IDLE,
        "rec": None,            # the active BUY recommendation (TradeParams as dict + atr/score)
        "rec_sent_ts": None,    # when the BUY alert was sent
        "position": None,       # {symbol, side, entry, qty}
        "balance_at_open": None,
        "sell_signal_ts": None,
        "last_ist_date": None,  # for daily-summary rollover detection
    }


def load_state() -> dict:
    if not STATE_FILE.exists():
        return _default_state()
    try:
        data = json.loads(STATE_FILE.read_text())
        # Backfill any missing keys from defaults (forward-compat).
        base = _default_state()
        base.update(data)
        return base
    except Exception as e:
        log.warning("Could not read hybrid_state.json (%s) — starting fresh", e)
        return _default_state()


def save_state(state: dict) -> None:
    try:
        STATE_FILE.write_text(json.dumps(state, indent=2))
    except Exception as e:
        log.warning("Failed to persist hybrid state: %s", e)


# ─── Trade log (for IST daily P&L) ────────────────────────────────────────────


def _log_closed_trade(symbol: str, side: str, realized_usdt: float) -> None:
    try:
        items = json.loads(TRADES_FILE.read_text()) if TRADES_FILE.exists() else []
    except Exception:
        items = []
    items.append({
        "ts_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ist_date": _ist_date_str(),
        "symbol": symbol,
        "side": side,
        "realized_usdt": round(realized_usdt, 4),
    })
    try:
        TRADES_FILE.write_text(json.dumps(items, indent=2))
    except Exception as e:
        log.warning("Failed to write hybrid_trades.json: %s", e)


def _daily_tally(ist_date: str) -> tuple[float, int, int]:
    """Return (realized_usdt, trade_count, wins) for the given IST date."""
    try:
        items = json.loads(TRADES_FILE.read_text()) if TRADES_FILE.exists() else []
    except Exception:
        items = []
    day = [i for i in items if i.get("ist_date") == ist_date]
    realized = sum(float(i.get("realized_usdt", 0) or 0) for i in day)
    wins = sum(1 for i in day if float(i.get("realized_usdt", 0) or 0) > 0)
    return realized, len(day), wins


# ─── Signal helpers ───────────────────────────────────────────────────────────


def _best_signal(exchange) -> object | None:
    """Scan top-N pairs and return the single strongest actionable signal."""
    # Hybrid scans more pairs than the default scanner cap; widen it for this scan.
    saved = config.TOP_PAIRS_COUNT
    config.TOP_PAIRS_COUNT = config.HYBRID_TOP_N
    try:
        pairs = scanner.fetch_top_pairs(exchange)
    finally:
        config.TOP_PAIRS_COUNT = saved
    if not pairs:
        return None
    sigs = signals_module.analyse(exchange, pairs)
    # NEW: filter by confidence — only A and B grade signals are actionable
    actionable = [
        s for s in sigs
        if abs(s.score) >= config.MIN_SCORE_THRESHOLD
        and s.direction != "neutral"
        and getattr(s, "confidence", "C") != "C"
    ]
    if not actionable:
        return None
    return actionable[0]  # analyse() sorts by |score| descending


def _live_direction(exchange, symbol: str) -> str | None:
    """Re-analyse a single held symbol and return its current signal direction."""
    try:
        sigs = signals_module.analyse(exchange, [symbol])
    except Exception as e:
        log.debug("live direction check failed for %s: %s", symbol, e)
        return None
    if not sigs:
        return None
    return sigs[0].direction


# ─── State handlers ───────────────────────────────────────────────────────────


def _handle_idle(exchange, state: dict) -> None:
    # Safety: if a position somehow exists with no rec (e.g. you opened one
    # without a signal), adopt and protect it rather than ignore it.
    positions = trader.get_open_positions(exchange)
    if positions:
        _adopt_position(exchange, state, positions[0], rec_atr=0.0)
        return

    sig = _best_signal(exchange)
    if sig is None:
        log.info("hybrid: no actionable signal this scan")
        return

    balance = wallet.get_futures_balance(exchange)
    free = wallet.get_free_balance(exchange)
    params = risk.build_trade(sig, balance, free, exchange)
    if params is None:
        log.info("hybrid: signal on %s not tradeable at current wallet size", sig.symbol)
        return

    notifier.notify_hybrid_buy(sig, params)
    log.info("hybrid: BUY signal sent — %s %s lev=%dx qty=%s",
             params.direction.upper(), params.symbol, params.leverage, params.quantity)
    state["rec"] = {
        "symbol": params.symbol,
        "direction": params.direction,
        "leverage": params.leverage,
        "quantity": params.quantity,
        "entry_price": params.entry_price,
        "stop_loss": params.stop_loss,
        "take_profit": params.take_profit,
        "trailing_callback_pct": params.trailing_callback_pct,
        "atr": float(getattr(sig, "atr", 0.0) or 0.0),
        "score": int(sig.score),
    }
    state["rec_sent_ts"] = _now()
    state["state"] = AWAITING_ENTRY


def _handle_awaiting_entry(exchange, state: dict) -> None:
    positions = trader.get_open_positions(exchange)
    if positions:
        rec = state.get("rec") or {}
        _adopt_position(exchange, state, positions[0], rec_atr=float(rec.get("atr", 0.0) or 0.0))
        return

    # Timed out waiting for a manual fill → stand down.
    sent = state.get("rec_sent_ts") or 0
    if _now() - sent >= config.HYBRID_ENTRY_TIMEOUT_SECONDS:
        rec = state.get("rec") or {}
        notifier.notify_hybrid_expired(rec.get("symbol", "?"), rec.get("direction", "?"))
        log.info("hybrid: entry window expired for %s — back to IDLE", rec.get("symbol"))
        state.update({"rec": None, "rec_sent_ts": None, "state": IDLE})


def _adopt_position(exchange, state: dict, pos: dict, rec_atr: float) -> None:
    """Take ownership of an open position: attach SL/TP, move to POSITION_OPEN."""
    symbol = pos.get("symbol")
    side = pos.get("side")  # "long" | "short"
    entry = float(pos.get("entryPrice") or 0)
    qty = abs(float(pos.get("contracts", 0) or 0))
    if not symbol or qty <= 0 or entry <= 0:
        log.warning("hybrid: cannot adopt malformed position: %s", pos)
        return

    leverage = state.get("rec", {}).get("leverage") if state.get("rec") else None
    leverage = leverage or risk.calculate_leverage(0.0, wallet.get_futures_balance(exchange))

    sl, tp = risk._exit_prices(side, entry, rec_atr)
    trailing_cb = config.TSL_CALLBACK_PCT if config.SL_MODE == "trailing" else None
    params = TradeParams(
        symbol=symbol, direction=side, leverage=int(leverage), quantity=qty,
        entry_price=entry, stop_loss=sl, take_profit=tp, trailing_callback_pct=trailing_cb,
    )
    trader.attach_exits(exchange, params)

    notifier.notify_hybrid_entry_detected(symbol, side, entry, qty)
    log.info("hybrid: adopted %s %s qty=%.6f entry=%.6f — exits attached",
             side.upper(), symbol, qty, entry)
    state["position"] = {"symbol": symbol, "side": side, "entry": entry, "qty": qty}
    state["balance_at_open"] = wallet.get_futures_balance(exchange)
    state["rec"] = None
    state["rec_sent_ts"] = None
    state["sell_signal_ts"] = None
    state["state"] = POSITION_OPEN


def _position_gone(exchange, symbol: str) -> bool:
    return symbol not in trader.get_open_symbols(exchange)


def _finalize_close(state: dict, reason: str) -> None:
    """Notify, log, and return to IDLE. Realized P&L is precomputed into
    state["_realized"] by the caller (from the wallet-balance delta)."""
    pos = state.get("position") or {}
    symbol = pos.get("symbol", "?")
    side = pos.get("side", "?")
    realized = float(state.get("_realized") or 0.0)
    notifier.notify_hybrid_closed(symbol, side, reason, realized)
    _log_closed_trade(symbol, side, realized)
    log.info("hybrid: closed %s %s (%s) realized=%+.2f USDT", side, symbol, reason, realized)
    state.update({
        "position": None, "balance_at_open": None, "sell_signal_ts": None,
        "_realized": None, "state": IDLE,
    })


def _compute_realized(exchange, state: dict) -> float:
    bal_open = state.get("balance_at_open")
    if bal_open is None:
        return 0.0
    return wallet.get_futures_balance(exchange) - float(bal_open)


def _handle_position_open(exchange, state: dict, scan_due: bool) -> None:
    pos = state.get("position") or {}
    symbol = pos.get("symbol")
    side = pos.get("side")

    # Closed on the exchange (SL/TP fired) or manually? Detect and finalize.
    if _position_gone(exchange, symbol):
        state["_realized"] = _compute_realized(exchange, state)
        _finalize_close(state, "exchange exit (SL/TP) or manual close")
        return

    # Only re-evaluate the signal on the scan cadence (limits API calls).
    if scan_due:
        live = _live_direction(exchange, symbol)
        reversed_ = (
            (side == "long" and live == "short") or
            (side == "short" and live == "long")
        )
        if reversed_:
            notifier.notify_hybrid_sell(symbol, side, "signal_reversed",
                                        config.HYBRID_SELL_GRACE_SECONDS)
            log.info("hybrid: SELL signal for %s %s (reversal) — grace %ds",
                     side, symbol, config.HYBRID_SELL_GRACE_SECONDS)
            state["sell_signal_ts"] = _now()
            state["state"] = AWAITING_SELL


def _handle_awaiting_sell(exchange, state: dict) -> None:
    pos = state.get("position") or {}
    symbol = pos.get("symbol")

    # You (or the exchange SL/TP) closed it during the grace window.
    if _position_gone(exchange, symbol):
        state["_realized"] = _compute_realized(exchange, state)
        _finalize_close(state, "closed during sell window")
        return

    # Grace elapsed and still open → close it for you.
    sent = state.get("sell_signal_ts") or 0
    if _now() - sent >= config.HYBRID_SELL_GRACE_SECONDS:
        log.info("hybrid: grace elapsed for %s — auto-closing at market", symbol)
        ok = trader.market_close_symbol(exchange, symbol)
        time.sleep(1.5)  # let the fill settle so the balance delta is accurate
        state["_realized"] = _compute_realized(exchange, state)
        _finalize_close(state, "auto-closed by bot" if ok else "auto-close attempted")


# ─── Daily summary ────────────────────────────────────────────────────────────


def _maybe_daily_summary(exchange, state: dict) -> None:
    today = _ist_date_str()
    last = state.get("last_ist_date")
    if last is None:
        state["last_ist_date"] = today
        return
    if today != last:
        # An IST day just ended (the day == `last`). Summarise it.
        realized, count, wins = _daily_tally(last)
        try:
            balance = wallet.get_futures_balance(exchange)
        except Exception:
            balance = 0.0
        notifier.notify_hybrid_daily(last, realized, count, wins, balance)
        log.info("hybrid: daily summary for %s — %+.2f USDT over %d trades",
                 last, realized, count)
        state["last_ist_date"] = today


# ─── Main loop ────────────────────────────────────────────────────────────────


def run_hybrid_loop(exchange) -> None:
    state = load_state()

    log.info("=" * 60)
    log.info("HYBRID MODE started")
    log.info("Testnet: %s | scan every %ds | poll every %ds",
             config.TESTNET, config.SCAN_INTERVAL_SECONDS, config.HYBRID_POLL_SECONDS)
    log.info("Sell grace: %ds | entry timeout: %ds | leverage cap: %dx",
             config.HYBRID_SELL_GRACE_SECONDS, config.HYBRID_ENTRY_TIMEOUT_SECONDS,
             config.MAX_LEVERAGE)
    log.info("Resuming in state: %s", state.get("state"))
    log.info("=" * 60)

    if not notifier.enabled():
        log.warning("Telegram is NOT configured — alerts will only appear in this log.")

    last_scan = 0.0

    while True:
        try:
            now = _now()
            scan_due = (now - last_scan) >= config.SCAN_INTERVAL_SECONDS
            current = state.get("state", IDLE)

            if current == IDLE:
                if scan_due:
                    _handle_idle(exchange, state)
                    last_scan = now
            elif current == AWAITING_ENTRY:
                _handle_awaiting_entry(exchange, state)
            elif current == POSITION_OPEN:
                _handle_position_open(exchange, state, scan_due)
                if scan_due:
                    last_scan = now
            elif current == AWAITING_SELL:
                _handle_awaiting_sell(exchange, state)
            else:
                log.warning("hybrid: unknown state %r — resetting to IDLE", current)
                state["state"] = IDLE

            _maybe_daily_summary(exchange, state)
            save_state(state)

        except ccxt.NetworkError as e:
            log.error("hybrid: network error: %s — retrying", e)
        except ccxt.ExchangeError as e:
            log.error("hybrid: exchange error: %s — retrying", e)
        except KeyboardInterrupt:
            log.info("hybrid: shutting down (state saved).")
            save_state(state)
            break
        except Exception as e:
            log.exception("hybrid: unexpected error: %s", e)

        try:
            time.sleep(config.HYBRID_POLL_SECONDS)
        except KeyboardInterrupt:
            log.info("hybrid: shutting down (state saved).")
            save_state(state)
            break
