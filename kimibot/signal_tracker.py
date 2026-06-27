"""Signal recommendation tracker — stores open recommendations and updates
their status (still open, hit TP, hit SL, signal reversed) as new prices come in.

This is for the *signal dashboard* mode where the bot only suggests trades and
does not execute them. We persist a JSON list to disk so recommendations
survive across restarts.
"""

from __future__ import annotations
import datetime as _dt
import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

STORE = Path(__file__).parent / "signal_recommendations.json"


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load() -> list[dict]:
    if not STORE.exists():
        return []
    try:
        return json.loads(STORE.read_text())
    except Exception:
        return []


def _save(items: list[dict]) -> None:
    STORE.write_text(json.dumps(items, indent=2))


def list_all() -> list[dict]:
    return _load()


def list_open() -> list[dict]:
    return [s for s in _load() if s.get("status") == "open"]


def list_closed() -> list[dict]:
    return [s for s in _load() if s.get("status") != "open"]


def add(
    symbol: str,
    direction: str,
    entry: float,
    stop_loss: float,
    take_profit: float,
    leverage: int,
    suggested_margin_usdt: float,
    score: int,
    notes: str = "",
) -> dict:
    """Create and persist a new open recommendation.

    Returns the stored dict (with assigned id).
    """
    items = _load()
    rec = {
        "id": (max((s.get("id", 0) for s in items), default=0) + 1),
        "ts_opened": _now(),
        "ts_closed": None,
        "symbol": symbol,
        "direction": direction,
        "entry": float(entry),
        "stop_loss": float(stop_loss),
        "take_profit": float(take_profit),
        "leverage": int(leverage),
        "suggested_margin_usdt": float(suggested_margin_usdt),
        "score": int(score),
        "status": "open",
        "exit_reason": None,
        "exit_price": None,
        "pnl_pct": None,
        "notes": notes,
    }
    items.append(rec)
    _save(items)
    return rec


def already_open(symbol: str) -> bool:
    return any(
        s.get("status") == "open" and s.get("symbol") == symbol
        for s in _load()
    )


def close_manually(rec_id: int, exit_price: float | None = None, reason: str = "manual") -> bool:
    items = _load()
    for s in items:
        if s.get("id") == rec_id and s.get("status") == "open":
            _close(s, exit_price or s.get("entry"), reason)
            _save(items)
            return True
    return False


def update_open_against_prices(
    prices: dict[str, float],
    current_signals: dict[str, str],
    on_close=None,
) -> list[dict]:
    """For every open recommendation, check current price vs SL / TP / signal direction.

    `prices` maps symbol → latest price.
    `current_signals` maps symbol → "long" | "short" | "neutral" (the live signal).
    `on_close` is an optional callback invoked with each closed record (e.g. to
    fire a Telegram alert from the background scanner).

    Returns the list of recommendations that were closed in this pass.
    """
    items = _load()
    closed: list[dict] = []
    for s in items:
        if s.get("status") != "open":
            continue
        sym = s["symbol"]
        if sym not in prices:
            continue
        price = prices[sym]
        direction = s["direction"]
        sl = s["stop_loss"]
        tp = s["take_profit"]

        exit_reason = None
        if direction == "long":
            if price <= sl:
                exit_reason = "stop_loss"
            elif price >= tp:
                exit_reason = "take_profit"
        else:  # short
            if price >= sl:
                exit_reason = "stop_loss"
            elif price <= tp:
                exit_reason = "take_profit"

        # Signal-reversal exit: if current signal flipped against us
        live = current_signals.get(sym)
        if exit_reason is None and live is not None:
            if direction == "long" and live == "short":
                exit_reason = "signal_reversed"
            elif direction == "short" and live == "long":
                exit_reason = "signal_reversed"

        if exit_reason:
            _close(s, price, exit_reason)
            closed.append(s)

    if closed:
        _save(items)
        if on_close:
            for s in closed:
                try:
                    on_close(s)
                except Exception as e:
                    log.warning("on_close callback failed: %s", e)
    return closed


def _close(rec: dict, exit_price: float, reason: str) -> None:
    rec["status"] = "closed"
    rec["ts_closed"] = _now()
    rec["exit_price"] = float(exit_price)
    rec["exit_reason"] = reason

    entry = rec["entry"]
    lev = rec["leverage"] or 1
    if rec["direction"] == "long":
        raw_pct = (exit_price - entry) / entry
    else:
        raw_pct = (entry - exit_price) / entry
    # Leveraged P&L%
    rec["pnl_pct"] = round(raw_pct * lev * 100, 4)


def stats() -> dict:
    """Aggregate stats over all closed recommendations."""
    closed = list_closed()
    if not closed:
        return {
            "total": 0, "wins": 0, "losses": 0, "win_rate": 0.0,
            "avg_pnl_pct": 0.0, "best_pct": 0.0, "worst_pct": 0.0,
            "open": len(list_open()),
        }
    wins = sum(1 for s in closed if (s.get("pnl_pct") or 0) > 0)
    losses = sum(1 for s in closed if (s.get("pnl_pct") or 0) <= 0)
    pcts = [s.get("pnl_pct") or 0 for s in closed]
    return {
        "total": len(closed),
        "wins": wins,
        "losses": losses,
        "win_rate": (wins / len(closed) * 100) if closed else 0.0,
        "avg_pnl_pct": sum(pcts) / len(pcts) if pcts else 0.0,
        "best_pct": max(pcts) if pcts else 0.0,
        "worst_pct": min(pcts) if pcts else 0.0,
        "open": len(list_open()),
    }
