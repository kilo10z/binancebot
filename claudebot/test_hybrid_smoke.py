"""Offline smoke test for the hybrid state machine.

No network, no API keys. Uses a fake exchange + monkeypatched signal/scanner
calls to drive the machine through every transition and assert it behaves:

  IDLE --signal--> AWAITING_ENTRY --user fills--> POSITION_OPEN
       --reversal--> AWAITING_SELL --grace elapsed--> auto-close --> IDLE

Run: python test_hybrid_smoke.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import config
import hybrid
import notifier
import risk
import scanner
import signals as signals_module
import trader
import wallet


# Silence Telegram (not configured anyway) and make every notify a no-op recorder.
_alerts: list[str] = []
def _fake_send(text, *a, **k):
    _alerts.append(text.split("\n", 1)[0])
    return True
notifier.send = _fake_send


class FakeSig:
    def __init__(self, symbol, direction, score, price, atr):
        self.symbol = symbol
        self.direction = direction
        self.score = score
        self.price = price
        self.atr = atr
        self.atr_pct = atr / price if price else 0.0
        self.details = {}


class FakeExchange:
    """Minimal stand-in: holds a list of positions we mutate to simulate fills."""
    def __init__(self):
        self._positions = []
        self.closed_calls = []

    def fetch_positions(self):
        return list(self._positions)

    def set_leverage(self, lev, symbol):
        pass

    def set_margin_mode(self, mode, symbol):
        pass

    def create_order(self, **kwargs):
        # Used by attach_exits (SL/TP) and market_close_symbol.
        if kwargs.get("type") == "market" and kwargs.get("params", {}).get("reduceOnly"):
            self.closed_calls.append(kwargs["symbol"])
            self._positions = [p for p in self._positions if p["symbol"] != kwargs["symbol"]]
        return {"id": "fake"}

    def cancel_all_orders(self, symbol):
        pass

    def market(self, symbol):
        return {"precision": {"amount": 3}, "limits": {"amount": {"min": 0.001}, "cost": {"min": 5}}}


def _ok(cond, msg):
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {msg}")
    if not cond:
        _ok.failed = True
_ok.failed = False


def main() -> int:
    # Clean any prior state so the test is deterministic.
    for f in (hybrid.STATE_FILE, hybrid.TRADES_FILE):
        if f.exists():
            f.unlink()

    ex = FakeExchange()
    state = hybrid._default_state()

    # Wallet always reports a comfortable testnet-style balance.
    wallet.get_futures_balance = lambda e: 100.0
    wallet.get_free_balance = lambda e: 100.0

    # Scanner returns one pair; signals returns a strong LONG.
    # Use a low unit price so a $100 wallet produces a valid lot size
    # (mirrors trading a cheaper alt rather than 1 BTC).
    scanner.fetch_top_pairs = lambda e: ["BTC/USDT:USDT"]
    signal_long = FakeSig("BTC/USDT:USDT", "long", 6, 2000.0, 10.0)
    signals_module.analyse = lambda e, syms: [signal_long]

    print("1) IDLE → AWAITING_ENTRY (signal fires, BUY alert sent)")
    hybrid._handle_idle(ex, state)
    _ok(state["state"] == hybrid.AWAITING_ENTRY, "state moved to AWAITING_ENTRY")
    _ok(state["rec"] and state["rec"]["symbol"] == "BTC/USDT:USDT", "rec stored")
    _ok(any("BUY SIGNAL" in a for a in _alerts), "BUY alert sent")

    print("2) AWAITING_ENTRY → POSITION_OPEN (user manually fills)")
    ex._positions = [{
        "symbol": "BTC/USDT:USDT", "side": "long", "entryPrice": 2000.0, "contracts": 0.02,
        "liquidationPrice": 1600.0, "markPrice": 2000.0, "unrealizedPnl": 0.0,
    }]
    hybrid._handle_awaiting_entry(ex, state)
    _ok(state["state"] == hybrid.POSITION_OPEN, "state moved to POSITION_OPEN")
    _ok(state["position"]["symbol"] == "BTC/USDT:USDT", "position recorded")
    _ok(state["balance_at_open"] == 100.0, "balance_at_open captured")
    _ok(any("ENTRY DETECTED" in a for a in _alerts), "entry-detected alert sent")

    print("3) POSITION_OPEN → AWAITING_SELL (signal reverses to short)")
    signals_module.analyse = lambda e, syms: [FakeSig("BTC/USDT:USDT", "short", -6, 2020.0, 10.0)]
    hybrid._handle_position_open(ex, state, scan_due=True)
    _ok(state["state"] == hybrid.AWAITING_SELL, "state moved to AWAITING_SELL")
    _ok(any("TIME TO SELL" in a for a in _alerts), "SELL alert sent")

    print("4) AWAITING_SELL → IDLE (grace elapses, bot auto-closes)")
    # Simulate balance grew (profitable exit) and force grace to be elapsed.
    wallet.get_futures_balance = lambda e: 101.5
    state["sell_signal_ts"] = hybrid._now() - (config.HYBRID_SELL_GRACE_SECONDS + 1)
    hybrid._handle_awaiting_sell(ex, state)
    _ok(state["state"] == hybrid.IDLE, "state returned to IDLE")
    _ok("BTC/USDT:USDT" in ex.closed_calls, "market close order was sent")
    _ok(any("POSITION CLOSED" in a for a in _alerts), "closed alert sent")

    print("5) Daily trade log recorded the realized P&L")
    realized, count, wins = hybrid._daily_tally(hybrid._ist_date_str())
    _ok(count == 1, "one trade logged today")
    _ok(abs(realized - 1.5) < 1e-6, f"realized P&L ~+1.5 USDT (got {realized:+.4f})")
    _ok(wins == 1, "counted as a win")

    print("6) One-position lock: IDLE won't fire a new BUY while a position exists")
    _alerts.clear()
    ex._positions = [{
        "symbol": "ETH/USDT:USDT", "side": "long", "entryPrice": 3000.0, "contracts": 0.1,
        "liquidationPrice": 2400.0, "markPrice": 3000.0, "unrealizedPnl": 0.0,
    }]
    state["state"] = hybrid.IDLE
    hybrid._handle_idle(ex, state)
    _ok(state["state"] == hybrid.POSITION_OPEN, "adopted orphan position instead of sending BUY")
    _ok(not any("BUY SIGNAL" in a for a in _alerts), "no BUY alert while a position is open")

    # Clean up test artifacts.
    for f in (hybrid.STATE_FILE, hybrid.TRADES_FILE):
        if f.exists():
            f.unlink()

    print()
    if _ok.failed:
        print("RESULT: FAILED")
        return 1
    print("RESULT: ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
