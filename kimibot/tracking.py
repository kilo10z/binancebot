"""Trade + equity logging to CSV files for auditability and reporting.

Two files live next to the bot:

- trades.csv     — one row per trade entry (open event)
- snapshots.csv  — one row per cycle/heartbeat (equity curve)

Plain CSVs mean you can open them in any spreadsheet, or use the built-in
`run.py --report` command to see a formatted summary in the terminal.
"""

from __future__ import annotations
import csv
import datetime as _dt
import logging
from pathlib import Path

log = logging.getLogger(__name__)

ROOT = Path(__file__).parent
TRADES_CSV = ROOT / "trades.csv"
SNAPSHOTS_CSV = ROOT / "snapshots.csv"

TRADES_HEADER = [
    "ts_utc", "symbol", "direction", "leverage",
    "quantity", "entry_price", "stop_loss", "take_profit",
    "trailing_callback_pct", "score",
]
SNAPSHOTS_HEADER = [
    "ts_utc", "balance", "free", "unrealized_pnl",
    "open_positions", "open_symbols",
]


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_header(path: Path, header: list[str]) -> None:
    if path.exists() and path.stat().st_size > 0:
        return
    with path.open("w", newline="") as f:
        csv.writer(f).writerow(header)


def log_trade_open(params, score: int = 0) -> None:
    """Append a row for a newly opened position."""
    try:
        _ensure_header(TRADES_CSV, TRADES_HEADER)
        with TRADES_CSV.open("a", newline="") as f:
            csv.writer(f).writerow([
                _now(),
                params.symbol,
                params.direction,
                params.leverage,
                params.quantity,
                params.entry_price,
                params.stop_loss,
                params.take_profit,
                params.trailing_callback_pct or "",
                score,
            ])
    except Exception as e:
        log.warning("Failed to log trade open: %s", e)


def log_snapshot(
    balance: float,
    free: float,
    unrealized_pnl: float,
    open_positions: list[dict],
) -> None:
    """Append an equity-curve snapshot for the current cycle/heartbeat."""
    try:
        _ensure_header(SNAPSHOTS_CSV, SNAPSHOTS_HEADER)
        symbols = ",".join(p.get("symbol", "?") for p in open_positions)
        with SNAPSHOTS_CSV.open("a", newline="") as f:
            csv.writer(f).writerow([
                _now(),
                round(balance, 4),
                round(free, 4),
                round(unrealized_pnl, 4),
                len(open_positions),
                symbols,
            ])
    except Exception as e:
        log.warning("Failed to log snapshot: %s", e)


def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    try:
        with path.open() as f:
            return list(csv.DictReader(f))
    except Exception as e:
        log.warning("Failed to read %s: %s", path, e)
        return []


def read_trades() -> list[dict]:
    return _read_csv(TRADES_CSV)


def read_snapshots() -> list[dict]:
    return _read_csv(SNAPSHOTS_CSV)


def summary() -> dict:
    """Compute a lightweight summary from the logged CSVs.

    Returns a plain dict so it can be printed, sent to Telegram, etc.
    """
    snaps = read_snapshots()
    trades = read_trades()

    if not snaps:
        return {
            "current_balance": 0.0, "free_balance": 0.0, "unrealized_pnl": 0.0,
            "start_balance": 0.0, "total_pnl": 0.0, "total_pnl_pct": 0.0,
            "day_start_balance": 0.0, "day_pnl": 0.0, "day_pnl_pct": 0.0,
            "trade_count": len(trades), "today_trade_count": 0,
            "open_positions": 0, "open_symbols": "",
        }

    latest = snaps[-1]
    start_balance = float(snaps[0]["balance"]) if snaps else 0.0
    current = float(latest["balance"])

    today = _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%d")
    today_snaps = [s for s in snaps if s["ts_utc"].startswith(today)]
    day_start = float(today_snaps[0]["balance"]) if today_snaps else current

    def _pct(a: float, b: float) -> float:
        return ((a - b) / b * 100) if b > 0 else 0.0

    today_trades = [t for t in trades if t["ts_utc"].startswith(today)]

    return {
        "current_balance": current,
        "free_balance": float(latest["free"]),
        "unrealized_pnl": float(latest["unrealized_pnl"]),
        "start_balance": start_balance,
        "total_pnl": current - start_balance,
        "total_pnl_pct": _pct(current, start_balance),
        "day_start_balance": day_start,
        "day_pnl": current - day_start,
        "day_pnl_pct": _pct(current, day_start),
        "trade_count": len(trades),
        "today_trade_count": len(today_trades),
        "open_positions": int(latest["open_positions"]),
        "open_symbols": latest.get("open_symbols", ""),
    }


def format_report(max_trades: int = 10) -> str:
    """Render a text dashboard suitable for terminal printing or Telegram."""
    s = summary()
    trades = read_trades()
    recent = trades[-max_trades:][::-1]

    lines: list[str] = []
    lines.append("=" * 56)
    lines.append("  Binance Futures Bot — Status Report")
    lines.append("=" * 56)
    lines.append(f"  Current balance   : {s['current_balance']:>12.2f} USDT")
    lines.append(f"  Free balance      : {s['free_balance']:>12.2f} USDT")
    lines.append(f"  Unrealized PnL    : {s['unrealized_pnl']:>+12.2f} USDT")
    lines.append("-" * 56)
    lines.append(f"  Start balance     : {s['start_balance']:>12.2f} USDT")
    lines.append(
        f"  Total PnL         : {s['total_pnl']:>+12.2f} USDT  "
        f"({s['total_pnl_pct']:+.2f}%)"
    )
    lines.append(f"  Day start (UTC)   : {s['day_start_balance']:>12.2f} USDT")
    lines.append(
        f"  Today's PnL       : {s['day_pnl']:>+12.2f} USDT  "
        f"({s['day_pnl_pct']:+.2f}%)"
    )
    lines.append("-" * 56)
    lines.append(
        f"  Trades (all-time) : {s['trade_count']:>12d}   today: {s['today_trade_count']}"
    )
    lines.append(f"  Open positions    : {s['open_positions']}  {s['open_symbols']}")
    lines.append("=" * 56)

    if recent:
        lines.append(f"  Last {len(recent)} trade opens:")
        for t in recent:
            lines.append(
                f"    {t['ts_utc']}  {t['direction'].upper():<5} {t['symbol']:<20} "
                f"qty={t['quantity']}  lev={t['leverage']}x  "
                f"entry={t['entry_price']}"
            )
        lines.append("=" * 56)
    else:
        lines.append("  No trades logged yet.")
        lines.append("=" * 56)

    return "\n".join(lines)
