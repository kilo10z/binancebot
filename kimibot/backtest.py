"""Backtest engine for the futures bot strategy.

Replays the live signal logic (signals._score_symbol, _mtf_alignment, filters.*)
against historical Binance USD-M data with no look-ahead, realistic fees,
and slippage. Outputs per-symbol and aggregate metrics.

Usage:
    python backtest.py --symbols BTC/USDT:USDT,ETH/USDT:USDT --months 6
    python backtest.py --months 12 --start-balance 100

Data is cached in backtest_cache/ keyed by symbol + timeframe + day window,
so successive runs within the same day are fast.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import ccxt
import numpy as np
import pandas as pd

import config
import filters
import indicators
import signals as signals_module
import regime


CACHE_DIR = Path(__file__).parent / "backtest_cache"
CACHE_DIR.mkdir(exist_ok=True)

# Binance USD-M taker fee with VIP 0: 0.04% per side. Pessimistic for retail.
TAKER_FEE = 0.0004
# Conservative slippage estimate for market orders on liquid pairs.
SLIPPAGE = 0.0005

# Default symbol universe: top 5 perpetuals by long-run volume.
DEFAULT_SYMBOLS = "BTC/USDT:USDT,ETH/USDT:USDT,SOL/USDT:USDT,BNB/USDT:USDT,XRP/USDT:USDT"

log = logging.getLogger("backtest")


@dataclass
class Trade:
    symbol: str
    direction: str
    entry_time: pd.Timestamp
    entry_price: float
    quantity: float
    leverage: int
    score: int
    exit_time: Optional[pd.Timestamp] = None
    exit_price: Optional[float] = None
    exit_reason: str = ""
    pnl_usdt: float = 0.0
    pnl_pct: float = 0.0
    fees_usdt: float = 0.0
    # ATR-mode static exit levels (None for trailing mode)
    static_sl: Optional[float] = None
    static_tp: Optional[float] = None


@dataclass
class StratParams:
    """Subset of config that the sweep varies. The rest stays at config defaults."""
    tp_pct: float = config.TP_FIXED_PCT
    tsl_pct: float = config.TSL_CALLBACK_PCT
    min_score: int = config.MIN_SCORE_THRESHOLD
    min_adx: int = config.MIN_ADX
    # Exit mode: "trailing" uses TSL%/TP% as before. "atr" uses static SL/TP
    # at distance atr * mult from entry. ATR exits are tested separately.
    exit_mode: str = "trailing"
    atr_sl_mult: float = 1.5
    atr_tp_mult: float = 2.5
    # Mean-reversion mode: when set, override score with funding-based signal.
    # |funding| > funding_threshold → counter-trend trade.
    strategy_mode: str = "trend"   # "trend" | "meanrev_funding" | "momentum"
    funding_threshold: float = 0.0005
    # Momentum mode: breakout above the prior `mom_lookback`-bar high, in the
    # EMA50 trend direction, with a volume surge and a minimum recent return.
    mom_lookback: int = 20
    mom_threshold: float = 0.0      # minimum |recent return| over the lookback
    vol_mult: float = 1.5           # volume must exceed vol_mult × 20-bar avg

    def label(self) -> str:
        if self.strategy_mode == "momentum":
            return (f"MOMENTUM brk={self.mom_lookback} ret>{self.mom_threshold*100:.1f}% "
                    f"vol>{self.vol_mult:.1f}x TSL={self.tsl_pct:.1f}% TP={self.tp_pct*100:.1f}%")
        if self.strategy_mode == "meanrev_funding":
            return (f"MEANREV funding>{self.funding_threshold*100:.3f}% "
                    f"{'TSL=' + f'{self.tsl_pct:.1f}%' if self.exit_mode == 'trailing' else f'ATR SL={self.atr_sl_mult:.1f}×'} "
                    f"TP={self.tp_pct*100:.1f}%")
        if self.exit_mode == "atr":
            return (f"ATR SL={self.atr_sl_mult:.1f}× TP={self.atr_tp_mult:.1f}× "
                    f"score>={self.min_score} ADX>={self.min_adx}")
        return f"TP={self.tp_pct*100:.1f}% TSL={self.tsl_pct:.1f}% score>={self.min_score} ADX>={self.min_adx}"


@dataclass
class SinglePositionParams:
    """Parameters for single-best-signal backtest (matches live bot behavior)."""
    capital: float = 1000.0
    max_positions: int = 1
    partial_tp: bool = True
    tp_first_pct: float = 0.04
    tp_second_pct: float = 0.08
    tsl_mult: float = 2.0
    max_hold_bars: int = 48
    min_confidence: str = "B"


# ─── Data fetching ────────────────────────────────────────────────────────────


def _floor_day_ms(ms: int) -> int:
    """Round a timestamp down to the start of its UTC day."""
    day_ms = 24 * 60 * 60 * 1000
    return (ms // day_ms) * day_ms


def _cache_path(symbol: str, kind: str, timeframe: str, since_ms: int, until_ms: int) -> Path:
    safe = symbol.replace("/", "_").replace(":", "_")
    return CACHE_DIR / f"{safe}__{kind}__{timeframe}__{since_ms}__{until_ms}.pkl"


def _fetch_ohlcv_paginated(exchange, symbol: str, timeframe: str, since_ms: int, until_ms: int) -> pd.DataFrame:
    out = []
    tf_ms = exchange.parse_timeframe(timeframe) * 1000
    cursor = since_ms
    while cursor < until_ms:
        try:
            batch = exchange.fetch_ohlcv(symbol, timeframe, since=cursor, limit=1500)
        except Exception as e:
            log.warning("ohlcv %s %s @ %s: %s — retrying after 2s", symbol, timeframe, cursor, e)
            time.sleep(2)
            continue
        if not batch:
            break
        out.extend(batch)
        last_ts = batch[-1][0]
        if last_ts <= cursor:
            break
        cursor = last_ts + tf_ms
        time.sleep(exchange.rateLimit / 1000.0)
    if not out:
        return pd.DataFrame(columns=["timestamp", "open", "high", "low", "close", "volume"])
    df = pd.DataFrame(out, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df = df.drop_duplicates("timestamp").sort_values("timestamp").reset_index(drop=True)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    return df


def _fetch_funding_paginated(exchange, symbol: str, since_ms: int, until_ms: int) -> pd.DataFrame:
    out = []
    cursor = since_ms
    while cursor < until_ms:
        try:
            batch = exchange.fetch_funding_rate_history(symbol, since=cursor, limit=1000)
        except Exception as e:
            log.warning("funding %s @ %s: %s — stopping", symbol, cursor, e)
            break
        if not batch:
            break
        out.extend(batch)
        last_ts = batch[-1].get("timestamp")
        if not last_ts or last_ts <= cursor:
            break
        cursor = last_ts + 1
        time.sleep(exchange.rateLimit / 1000.0)
    if not out:
        return pd.DataFrame(columns=["timestamp", "rate"])
    df = pd.DataFrame([
        {"timestamp": e.get("timestamp"), "rate": e.get("fundingRate")}
        for e in out if e.get("timestamp") is not None and e.get("fundingRate") is not None
    ])
    if df.empty:
        return pd.DataFrame(columns=["timestamp", "rate"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df["rate"] = df["rate"].astype(float)
    return df.sort_values("timestamp").reset_index(drop=True)


def _fetch_oi_paginated(exchange, symbol: str, timeframe: str, since_ms: int, until_ms: int) -> pd.DataFrame:
    # Binance USD-M only retains open-interest history for the last ~30 days,
    # and rejects requests right at the 30-day boundary with code -1130.
    # Back off by 2 hours to stay safely inside the retention window.
    retention_cutoff = int(time.time() * 1000) - (30 * 24 - 2) * 60 * 60 * 1000
    effective_since = max(since_ms, retention_cutoff)
    if effective_since >= until_ms:
        return pd.DataFrame(columns=["timestamp", "oi"])
    out = []
    tf_ms = exchange.parse_timeframe(timeframe) * 1000
    cursor = effective_since
    while cursor < until_ms:
        try:
            batch = exchange.fetch_open_interest_history(symbol, timeframe=timeframe, since=cursor, limit=500)
        except Exception as e:
            log.warning("oi %s @ %s: %s — stopping", symbol, cursor, e)
            break
        if not batch:
            break
        out.extend(batch)
        last_ts = batch[-1].get("timestamp")
        if not last_ts or last_ts <= cursor:
            break
        cursor = last_ts + tf_ms
        time.sleep(exchange.rateLimit / 1000.0)
    if not out:
        return pd.DataFrame(columns=["timestamp", "oi"])
    rows = []
    for e in out:
        ts = e.get("timestamp")
        if ts is None:
            continue
        val = e.get("openInterestAmount") or e.get("openInterestValue") or e.get("openInterest")
        if val is None:
            continue
        try:
            rows.append({"timestamp": ts, "oi": float(val)})
        except (TypeError, ValueError):
            continue
    if not rows:
        return pd.DataFrame(columns=["timestamp", "oi"])
    df = pd.DataFrame(rows)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    return df.sort_values("timestamp").reset_index(drop=True)


def _load_or_fetch(exchange, symbol: str, kind: str, timeframe: str, since_ms: int, until_ms: int) -> pd.DataFrame:
    path = _cache_path(symbol, kind, timeframe, since_ms, until_ms)
    if path.exists():
        return pd.read_pickle(path)
    if kind == "ohlcv":
        df = _fetch_ohlcv_paginated(exchange, symbol, timeframe, since_ms, until_ms)
    elif kind == "funding":
        df = _fetch_funding_paginated(exchange, symbol, since_ms, until_ms)
    elif kind == "oi":
        df = _fetch_oi_paginated(exchange, symbol, timeframe, since_ms, until_ms)
    else:
        raise ValueError(f"unknown data kind: {kind}")
    df.to_pickle(path)
    return df


# ─── Sizing & leverage (mirrors risk.py for fidelity) ─────────────────────────


def _leverage_for(equity: float) -> int:
    for threshold, lev in config.LEVERAGE_TIERS:
        if equity < threshold:
            return min(lev, config.MAX_LEVERAGE)
    return config.MIN_LEVERAGE


def _funding_at(df_funding: pd.DataFrame, ts: pd.Timestamp) -> Optional[float]:
    if df_funding.empty:
        return None
    matches = df_funding[df_funding["timestamp"] <= ts]
    if matches.empty:
        return None
    return float(matches["rate"].iloc[-1])


def _oi_trend_at(df_oi: pd.DataFrame, ts: pd.Timestamp) -> str:
    if df_oi.empty or config.OI_TREND_LOOKBACK <= 0:
        return "flat"
    matches = df_oi[df_oi["timestamp"] <= ts]
    if len(matches) < config.OI_TREND_LOOKBACK + 1:
        return "flat"
    window = matches.tail(config.OI_TREND_LOOKBACK + 1)
    first = float(window["oi"].iloc[0])
    last = float(window["oi"].iloc[-1])
    if first <= 0:
        return "flat"
    change = (last - first) / first
    if change >= config.OI_TREND_MIN_CHANGE:
        return "up"
    if change <= -config.OI_TREND_MIN_CHANGE:
        return "down"
    return "flat"


# ─── Simulation ───────────────────────────────────────────────────────────────


def simulate_symbol(
    symbol: str,
    df_1h: pd.DataFrame,
    df_4h: pd.DataFrame,
    df_15m: pd.DataFrame,
    df_funding: pd.DataFrame,
    df_oi: pd.DataFrame,
    start_balance: float,
    params: Optional[StratParams] = None,
    start_ts: Optional[pd.Timestamp] = None,
    end_ts: Optional[pd.Timestamp] = None,
    skip_indicators: bool = False,
    use_mtf: bool = True,
) -> tuple[list[Trade], pd.DataFrame, dict]:
    """Walk forward primary candle by candle. Returns (trades, equity_curve_df, rejects).

    Despite their names, df_1h/df_4h/df_15m are treated as (primary, trend_filter, mtf):
    - 1h-primary (default):  primary=1h,  trend=4h,  mtf=15m
    - 15m-primary:           primary=15m, trend=1h,  mtf=ignored (call with use_mtf=False)

    `params.strategy_mode` switches between "trend" (default indicator scoring) and
    "meanrev_funding" (counter-trade extreme funding rates).
    `use_mtf=False` disables the 15m EMA200 veto entirely (used by 15m-primary).
    """
    if params is None:
        params = StratParams()
    if skip_indicators:
        df1h, df4h, df15m = df_1h, df_4h, df_15m
    else:
        df1h = indicators.compute_all(df_1h.copy())
        df4h = indicators.compute_all(df_4h.copy())
        df15m = indicators.compute_all(df_15m.copy())

    # Precompute, for each 1h candle, the right-most index in the 4h and 15m
    # frames whose timestamp <= the 1h candle. One vectorised searchsorted call
    # replaces an O(n) boolean mask per loop iteration. Big win for the sweep.
    ts_1h = df1h["timestamp"].to_numpy()
    ts_4h = df4h["timestamp"].to_numpy()
    ts_15m = df15m["timestamp"].to_numpy()
    # 'right' so equal timestamps include the bar; subtract 1 to make it inclusive index
    idx_4h_for = np.searchsorted(ts_4h, ts_1h, side="right") - 1
    idx_15m_for = np.searchsorted(ts_15m, ts_1h, side="right") - 1

    trades: list[Trade] = []
    open_trade: Optional[Trade] = None
    trail_anchor: Optional[float] = None
    equity = start_balance
    equity_rows: list[tuple[pd.Timestamp, float]] = []

    # Per-symbol rejection counters so we can diagnose "why 0 trades".
    rejects = {
        "weak_adx": 0,
        "insufficient_history": 0,
        "score_zero": 0,
        "score_below_threshold": 0,
        "mtf_veto": 0,
        "funding_extreme": 0,
        "oi_missing": 0,
        "oi_long_not_up": 0,
        "oi_short_falling": 0,
        "sizing_zero": 0,
    }
    oi_window_ms = (config.OI_TREND_LOOKBACK + 1) * 60 * 60 * 1000  # 1h timeframe
    oi_earliest = df_oi["timestamp"].min() if not df_oi.empty else None

    base_warmup = 250  # need enough history for EMA200, MACD warmup, etc.
    start_idx = base_warmup
    if start_ts is not None:
        # Start trading at first candle >= start_ts, but never before warmup.
        in_window = df1h.index[df1h["timestamp"] >= start_ts]
        if len(in_window) == 0:
            return trades, pd.DataFrame(columns=["timestamp", "equity"]), rejects
        start_idx = max(base_warmup, int(in_window[0]))
    if len(df1h) <= start_idx:
        return trades, pd.DataFrame(columns=["timestamp", "equity"]), rejects

    for i in range(start_idx, len(df1h)):
        candle = df1h.iloc[i]
        now_ts = candle["timestamp"]
        if end_ts is not None and now_ts > end_ts:
            break
        high = float(candle["high"])
        low = float(candle["low"])

        # ── Manage open position with intra-bar exits ────────────────────────
        if open_trade is not None:
            if params.exit_mode == "atr":
                # Static SL / TP set at entry from ATR — no trailing.
                sl_px = open_trade.static_sl
                tp_px = open_trade.static_tp
                if open_trade.direction == "long":
                    if low <= sl_px:
                        exit_px = sl_px * (1.0 - SLIPPAGE)
                        equity = _close(open_trade, now_ts, exit_px, "atr_stop", trades, equity)
                        open_trade, trail_anchor = None, None
                    elif high >= tp_px:
                        exit_px = tp_px * (1.0 - SLIPPAGE)
                        equity = _close(open_trade, now_ts, exit_px, "atr_tp", trades, equity)
                        open_trade, trail_anchor = None, None
                else:  # short
                    if high >= sl_px:
                        exit_px = sl_px * (1.0 + SLIPPAGE)
                        equity = _close(open_trade, now_ts, exit_px, "atr_stop", trades, equity)
                        open_trade, trail_anchor = None, None
                    elif low <= tp_px:
                        exit_px = tp_px * (1.0 + SLIPPAGE)
                        equity = _close(open_trade, now_ts, exit_px, "atr_tp", trades, equity)
                        open_trade, trail_anchor = None, None
            elif open_trade.direction == "long":
                # Pessimistic: check exits against PRIOR-BAR anchor's stop.
                # We can't know intra-bar order from OHLC, so assume the stop
                # could have been hit before any new high. Only update anchor
                # AFTER confirming no exit happened this bar.
                prior_anchor = trail_anchor if trail_anchor is not None else open_trade.entry_price
                prior_stop = prior_anchor * (1.0 - params.tsl_pct / 100.0)
                tp_price = open_trade.entry_price * (1.0 + params.tp_pct)
                if low <= prior_stop:
                    exit_px = prior_stop * (1.0 - SLIPPAGE)
                    equity = _close(open_trade, now_ts, exit_px, "trailing_stop", trades, equity)
                    open_trade, trail_anchor = None, None
                elif high >= tp_price:
                    exit_px = tp_price * (1.0 - SLIPPAGE)
                    equity = _close(open_trade, now_ts, exit_px, "take_profit", trades, equity)
                    open_trade, trail_anchor = None, None
                else:
                    trail_anchor = max(prior_anchor, high)
            else:  # short, trailing mode
                prior_anchor = trail_anchor if trail_anchor is not None else open_trade.entry_price
                prior_stop = prior_anchor * (1.0 + params.tsl_pct / 100.0)
                tp_price = open_trade.entry_price * (1.0 - params.tp_pct)
                if high >= prior_stop:
                    exit_px = prior_stop * (1.0 + SLIPPAGE)
                    equity = _close(open_trade, now_ts, exit_px, "trailing_stop", trades, equity)
                    open_trade, trail_anchor = None, None
                elif low <= tp_price:
                    exit_px = tp_price * (1.0 + SLIPPAGE)
                    equity = _close(open_trade, now_ts, exit_px, "take_profit", trades, equity)
                    open_trade, trail_anchor = None, None
                else:
                    trail_anchor = min(prior_anchor, low)

        # ── Look for new entry on this 1h candle close ────────────────────────
        if open_trade is None:
            adx = candle["adx"]
            atr = candle["atr"]
            if pd.isna(adx) or adx < params.min_adx or pd.isna(atr) or atr <= 0:
                rejects["weak_adx"] += 1
                equity_rows.append((now_ts, equity))
                continue

            i4 = int(idx_4h_for[i])
            i15 = int(idx_15m_for[i])
            min_mtf_len = 199 if use_mtf else 0
            if i4 < 19 or i15 < min_mtf_len:
                rejects["insufficient_history"] += 1
                equity_rows.append((now_ts, equity))
                continue
            df1h_slice = df1h.iloc[: i + 1]
            df4h_slice = df4h.iloc[: i4 + 1]

            if params.strategy_mode == "meanrev_funding":
                # Counter-trend on extreme funding. No indicator scoring.
                fr = _funding_at(df_funding, now_ts)
                if fr is None or abs(fr) < params.funding_threshold:
                    rejects["score_zero"] += 1
                    equity_rows.append((now_ts, equity))
                    continue
                # Crowded longs → short. Crowded shorts → long.
                score = params.min_score if fr < 0 else -params.min_score
            elif params.strategy_mode == "momentum":
                # Breakout: close clears the prior K-bar high (long) or low (short),
                # in the EMA50 trend direction, with a volume surge and enough
                # recent return. Uses only data up to and including this candle.
                K = params.mom_lookback
                if len(df1h_slice) < K + 2:
                    rejects["insufficient_history"] += 1
                    equity_rows.append((now_ts, equity))
                    continue
                close = float(candle["close"])
                prior_high = float(df1h_slice["high"].iloc[-(K + 1):-1].max())
                prior_low = float(df1h_slice["low"].iloc[-(K + 1):-1].min())
                ref_close = float(df1h_slice["close"].iloc[-(K + 1)])
                ret = (close / ref_close - 1.0) if ref_close > 0 else 0.0
                ema_trend = candle["ema50"]
                vsma = candle["vol_sma20"]
                vol_ok = (not pd.isna(vsma)) and vsma > 0 and float(candle["volume"]) > params.vol_mult * vsma
                trend_up = (not pd.isna(ema_trend)) and close > float(ema_trend)
                trend_dn = (not pd.isna(ema_trend)) and close < float(ema_trend)
                if close >= prior_high and trend_up and vol_ok and ret >= params.mom_threshold:
                    score = params.min_score
                elif close <= prior_low and trend_dn and vol_ok and ret <= -params.mom_threshold:
                    score = -params.min_score
                else:
                    score = 0
                    rejects["score_zero"] += 1
            else:
                score, _details = signals_module._score_symbol(df1h_slice, df4h_slice)
                if score == 0:
                    rejects["score_zero"] += 1

            if use_mtf:
                df15m_slice = df15m.iloc[: i15 + 1]
                mtf = signals_module._mtf_alignment(df15m_slice)
                if score > 0 and mtf == "down":
                    rejects["mtf_veto"] += 1
                    score = 0
                elif score < 0 and mtf == "up":
                    rejects["mtf_veto"] += 1
                    score = 0

            if params.strategy_mode not in ("meanrev_funding", "momentum"):
                # Trend mode: extreme funding rejects the trade and a mild bias nudges score.
                funding_rate = _funding_at(df_funding, now_ts)
                if not filters.funding_ok(funding_rate):
                    rejects["funding_extreme"] += 1
                    score = 0
                elif score != 0:
                    score += filters.funding_bias(funding_rate)

            # OI confirmation — but only when we actually have OI data covering
            # this timestamp. Binance retains OI history for ~30d only, so older
            # backtest windows have no data; skipping the gate there is more
            # honest than blocking every trade. For meanrev mode we skip the
            # confirmation entirely since the setup is *against* the recent flow.
            if config.REQUIRE_OI_CONFIRMATION and score != 0 and params.strategy_mode not in ("meanrev_funding", "momentum"):
                oi_data_present = (
                    oi_earliest is not None
                    and now_ts >= oi_earliest + pd.Timedelta(milliseconds=oi_window_ms)
                )
                if oi_data_present:
                    oi_dir = _oi_trend_at(df_oi, now_ts)
                    if score > 0 and oi_dir != "up":
                        rejects["oi_long_not_up"] += 1
                        score = 0
                    elif score < 0 and oi_dir == "down":
                        rejects["oi_short_falling"] += 1
                        score = 0
                else:
                    rejects["oi_missing"] += 1

            if abs(score) < params.min_score:
                if score != 0:
                    rejects["score_below_threshold"] += 1
                equity_rows.append((now_ts, equity))
                continue

            direction = "long" if score > 0 else "short"
            entry_ref_price = float(candle["close"])
            leverage = _leverage_for(equity)
            risk_usdt = equity * config.RISK_PER_TRADE
            if params.exit_mode == "atr":
                sl_dist = atr * params.atr_sl_mult
            else:
                sl_dist = entry_ref_price * (params.tsl_pct / 100.0)
            if sl_dist <= 0:
                equity_rows.append((now_ts, equity))
                continue
            risk_notional = risk_usdt / (sl_dist / entry_ref_price)
            margin_notional = equity * config.POSITION_MARGIN_PCT * leverage
            notional = min(risk_notional, margin_notional)
            if notional < 5.0 or equity < config.MIN_TRADING_BALANCE_USDT:
                rejects["sizing_zero"] += 1
                equity_rows.append((now_ts, equity))
                continue
            qty = notional / entry_ref_price
            slipped_entry = entry_ref_price * (1.0 + SLIPPAGE) if direction == "long" else entry_ref_price * (1.0 - SLIPPAGE)
            entry_fee = notional * TAKER_FEE
            equity -= entry_fee

            # Pre-compute static SL/TP for ATR mode (locked in at entry)
            static_sl, static_tp = None, None
            if params.exit_mode == "atr":
                tp_dist_abs = atr * params.atr_tp_mult
                if direction == "long":
                    static_sl = slipped_entry - sl_dist
                    static_tp = slipped_entry + tp_dist_abs
                else:
                    static_sl = slipped_entry + sl_dist
                    static_tp = slipped_entry - tp_dist_abs

            open_trade = Trade(
                symbol=symbol,
                direction=direction,
                entry_time=now_ts,
                entry_price=slipped_entry,
                quantity=qty,
                leverage=leverage,
                score=score,
                fees_usdt=entry_fee,
                static_sl=static_sl,
                static_tp=static_tp,
            )
            trail_anchor = slipped_entry

        equity_rows.append((now_ts, equity))

    # Close any still-open position at the final bar close (mark-to-market exit).
    if open_trade is not None:
        last = df1h.iloc[-1]
        exit_px = float(last["close"])
        equity = _close(open_trade, last["timestamp"], exit_px, "eod_close", trades, equity)
        equity_rows.append((last["timestamp"], equity))

    eq_df = pd.DataFrame(equity_rows, columns=["timestamp", "equity"])
    return trades, eq_df, rejects


# ═══════════════════════════════════════════════════════════════════════════════
#  SINGLE-POSITION SIMULATION (matches live bot behavior)
# ═══════════════════════════════════════════════════════════════════════════════


def simulate_single_position(
    exchange,
    symbols: list[str],
    since_ms: int,
    until_ms: int,
    params: SinglePositionParams,
) -> tuple[list[Trade], pd.DataFrame]:
    """Simulate the bot's ACTUAL behavior: pick the #1 signal, trade it,
    when it exits, pick the next #1 signal from the current scan.

    This models capital rotation — the full capital is always seeking
    the best available signal. Compounds between trades.

    Returns (trades, equity_curve_df).
    """
    import pandas as pd

    log.info("Loading data for %d symbols...", len(symbols))

    # Load & pre-compute indicators for all symbols
    data: dict = {}
    for sym in symbols:
        try:
            df_1h = _load_or_fetch(exchange, sym, "ohlcv", "1h", since_ms, until_ms)
            df_4h = _load_or_fetch(exchange, sym, "ohlcv", "4h", since_ms, until_ms)
            df_15m = _load_or_fetch(exchange, sym, "ohlcv", "15m", since_ms, until_ms)
            df_funding = _load_or_fetch(exchange, sym, "funding", "8h", since_ms, until_ms)
        except Exception as e:
            log.warning("Data fetch failed for %s: %s", sym, e)
            continue
        if len(df_1h) < 300:
            log.warning("Insufficient 1h history for %s (%d bars)", sym, len(df_1h))
            continue
        d1 = indicators.compute_all(df_1h.copy())
        d4 = indicators.compute_all(df_4h.copy())
        d15 = indicators.compute_all(df_15m.copy())
        data[sym] = (d1, d4, d15, df_funding)

    if not data:
        log.error("No symbols loaded — aborting.")
        return [], pd.DataFrame(columns=["timestamp", "equity"])

    # Build aligned timeline across all symbols
    all_timestamps = sorted(set(
        ts for sym, (d1, d4, d15, df_f) in data.items()
        for ts in d1["timestamp"]
    ))

    trades: list[Trade] = []
    equity = params.capital
    equity_rows: list[tuple[pd.Timestamp, float]] = []

    # Position state
    open_trade: Trade | None = None
    trail_anchor: float | None = None
    entry_bar_idx: int = 0
    tp1_hit: bool = False

    # Warmup: skip first 250 bars for indicator stabilization
    warmup = 250
    ts_list = all_timestamps[warmup:]

    for bar_idx, now_ts in enumerate(ts_list):
        # ── Manage open position ─────────────────────────────────────────────
        if open_trade is not None:
            # Get the current bar's price for this symbol
            sym = open_trade.symbol
            d1, d4, d15, df_f = data.get(sym, (None, None, None, None))
            if d1 is not None:
                bar_row = d1[d1["timestamp"] == now_ts]
                if not bar_row.empty:
                    high = float(bar_row["high"].iloc[0])
                    low = float(bar_row["low"].iloc[0])
                    close = float(bar_row["close"].iloc[0])
                    atr = float(bar_row["atr"].iloc[0]) if not pd.isna(bar_row["atr"].iloc[0]) else open_trade.entry_price * 0.01

                    # Partial TP1 check
                    if params.partial_tp and not tp1_hit:
                        tp1_price = open_trade.entry_price * (1 + params.tp_first_pct) if open_trade.direction == "long" \
                            else open_trade.entry_price * (1 - params.tp_first_pct)
                        if (open_trade.direction == "long" and high >= tp1_price) or \
                           (open_trade.direction == "short" and low <= tp1_price):
                            # Close 50% at TP1
                            half_qty = open_trade.quantity / 2
                            exit_px = tp1_price * (1.0 - SLIPPAGE) if open_trade.direction == "long" else tp1_price * (1.0 + SLIPPAGE)
                            # Realize half
                            notional = open_trade.entry_price * half_qty
                            if open_trade.direction == "long":
                                gross_pnl = (exit_px - open_trade.entry_price) * half_qty
                            else:
                                gross_pnl = (open_trade.entry_price - exit_px) * half_qty
                            exit_fee = exit_px * half_qty * TAKER_FEE
                            half_pnl = gross_pnl - exit_fee
                            equity += half_pnl
                            open_trade.pnl_usdt += half_pnl
                            open_trade.fees_usdt += exit_fee
                            open_trade.quantity -= half_qty
                            tp1_hit = True
                            log.debug("TP1 hit for %s: %.4f, P&L %.2f", sym, tp1_price, half_pnl)

                    # Trailing stop check
                    sl_dist = atr * params.tsl_mult
                    if open_trade.direction == "long":
                        prior_anchor = trail_anchor if trail_anchor is not None else open_trade.entry_price
                        prior_stop = prior_anchor - sl_dist
                        # TP2 check
                        tp2_price = open_trade.entry_price * (1 + params.tp_second_pct)
                        if low <= prior_stop:
                            exit_px = prior_stop * (1.0 - SLIPPAGE)
                            equity = _close_sp(open_trade, now_ts, exit_px, "trailing_stop", trades, equity)
                            open_trade, trail_anchor = None, None
                            tp1_hit = False
                        elif high >= tp2_price:
                            exit_px = tp2_price * (1.0 - SLIPPAGE)
                            equity = _close_sp(open_trade, now_ts, exit_px, "take_profit_2", trades, equity)
                            open_trade, trail_anchor = None, None
                            tp1_hit = False
                        else:
                            trail_anchor = max(prior_anchor, high)
                    else:  # short
                        prior_anchor = trail_anchor if trail_anchor is not None else open_trade.entry_price
                        prior_stop = prior_anchor + sl_dist
                        tp2_price = open_trade.entry_price * (1 - params.tp_second_pct)
                        if high >= prior_stop:
                            exit_px = prior_stop * (1.0 + SLIPPAGE)
                            equity = _close_sp(open_trade, now_ts, exit_px, "trailing_stop", trades, equity)
                            open_trade, trail_anchor = None, None
                            tp1_hit = False
                        elif low <= tp2_price:
                            exit_px = tp2_price * (1.0 + SLIPPAGE)
                            equity = _close_sp(open_trade, now_ts, exit_px, "take_profit_2", trades, equity)
                            open_trade, trail_anchor = None, None
                            tp1_hit = False
                        else:
                            trail_anchor = min(prior_anchor, low)

                    # Time exit
                    bars_held = bar_idx - entry_bar_idx
                    if open_trade is not None and bars_held >= params.max_hold_bars:
                        # Compute current P&L
                        if open_trade.direction == "long":
                            cur_pnl_pct = (close - open_trade.entry_price) / open_trade.entry_price
                        else:
                            cur_pnl_pct = (open_trade.entry_price - close) / open_trade.entry_price
                        if cur_pnl_pct < config.TIME_EXIT_MIN_PROFIT:
                            exit_px = close * (1.0 - SLIPPAGE) if open_trade.direction == "long" else close * (1.0 + SLIPPAGE)
                            equity = _close_sp(open_trade, now_ts, exit_px, "time_exit", trades, equity)
                            open_trade, trail_anchor = None, None
                            tp1_hit = False

            # Signal reversal check: re-scan for best signal
            if open_trade is not None:
                best_score = 0
                best_dir = open_trade.direction
                for sym2, (d1_2, d4_2, d15_2, df_f_2) in data.items():
                    if sym2 != open_trade.symbol:
                        continue
                    bar_row_2 = d1_2[d1_2["timestamp"] == now_ts]
                    if bar_row_2.empty:
                        continue
                    # Quick score check
                    try:
                        mr = regime.detect_regime(d1_2.iloc[:bar_row_2.index[0]+1], d4_2)
                        score_2, _ = signals_module._score_symbol(
                            d1_2.iloc[:bar_row_2.index[0]+1],
                            d4_2.iloc[:min(bar_row_2.index[0]//4 + 1, len(d4_2))]
                        )
                        if abs(score_2) > abs(best_score):
                            best_score = score_2
                            best_dir = "long" if score_2 > 0 else "short"
                    except Exception:
                        continue

                if (open_trade.direction == "long" and best_dir == "short" and best_score <= -4) or \
                   (open_trade.direction == "short" and best_dir == "long" and best_score >= 4):
                    exit_px = close * (1.0 - SLIPPAGE) if open_trade.direction == "long" else close * (1.0 + SLIPPAGE)
                    equity = _close_sp(open_trade, now_ts, exit_px, "signal_reversed", trades, equity)
                    open_trade, trail_anchor = None, None
                    tp1_hit = False

        # ── Look for new entry ───────────────────────────────────────────────
        if open_trade is None:
            best_signal: tuple[int, str, str, str, float, float] | None = None  # score, sym, dir, conf, atr, atr_pct

            for sym, (d1, d4, d15, df_f) in data.items():
                bar_row = d1[d1["timestamp"] == now_ts]
                if bar_row.empty:
                    continue
                idx = bar_row.index[0]
                if idx < 50:
                    continue

                try:
                    d1_slice = d1.iloc[:idx+1]
                    d4_slice = d4.iloc[:min(idx//4 + 1, len(d4))]
                    d15_slice = d15.iloc[:min(idx//4 + 1, len(d15))]

                    mr = regime.detect_regime(d1_slice, d4_slice)
                    score, details = signals_module._score_symbol(d1_slice, d4_slice)

                    # MTF veto
                    mtf = signals_module._mtf_alignment(d15_slice)
                    if score > 0 and mtf == "down":
                        score = 0
                    elif score < 0 and mtf == "up":
                        score = 0

                    # Funding filter
                    if score != 0 and not filters.funding_ok(None):
                        score = 0

                    conf = "A" if abs(score) >= 7 else "B" if abs(score) >= 5 else "C"

                    if abs(score) >= config.MIN_SCORE_THRESHOLD and conf != "C":
                        atr_val = float(bar_row["atr"].iloc[0]) if not pd.isna(bar_row["atr"].iloc[0]) else 0.0
                        atr_pct_val = float(bar_row["atr_pct"].iloc[0]) if not pd.isna(bar_row["atr_pct"].iloc[0]) else 0.0
                        if best_signal is None or abs(score) > abs(best_signal[0]):
                            best_signal = (score, sym, "long" if score > 0 else "short", conf, atr_val, atr_pct_val)
                except Exception as e:
                    continue

            # Enter the best signal
            if best_signal is not None:
                score, sym, direction, conf, atr_val, atr_pct_val = best_signal
                sym_data = data.get(sym)
                if sym_data is None:
                    continue
                d1, d4, d15, df_f = sym_data
                bar_row = d1[d1["timestamp"] == now_ts]
                if bar_row.empty:
                    continue

                entry_price = float(bar_row["close"].iloc[0])
                atr = atr_val if atr_val > 0 else entry_price * 0.01

                # Leverage
                lev = min(config.LEVERAGE_BY_REGIME.get("strong_trend", 5), config.MAX_LEVERAGE)

                # Position sizing: risk-based
                risk_usdt = equity * config.RISK_PER_TRADE
                sl_dist = entry_price * (params.tsl_mult / 100.0) if params.tsl_mult < 10 else atr * params.tsl_mult
                if sl_dist <= 0:
                    sl_dist = entry_price * 0.015
                risk_notional = risk_usdt / (sl_dist / entry_price)
                margin_notional = equity * config.POSITION_MARGIN_PCT * lev
                kelly_notional = equity * 0.125  # quarter-Kelly at 0.5
                notional = min(risk_notional, margin_notional, kelly_notional)

                if notional < 5.0 or notional <= 0:
                    continue

                qty = notional / entry_price
                slipped_entry = entry_price * (1.0 + SLIPPAGE) if direction == "long" else entry_price * (1.0 - SLIPPAGE)
                entry_fee = notional * TAKER_FEE
                equity -= entry_fee

                open_trade = Trade(
                    symbol=sym,
                    direction=direction,
                    entry_time=now_ts,
                    entry_price=slipped_entry,
                    quantity=qty,
                    leverage=lev,
                    score=score,
                    fees_usdt=entry_fee,
                )
                trail_anchor = slipped_entry
                entry_bar_idx = bar_idx
                tp1_hit = False

        equity_rows.append((now_ts, equity))

    # Close any still-open position at the final bar
    if open_trade is not None:
        sym_data = data.get(open_trade.symbol)
        if sym_data is not None:
            d1, d4, d15, df_f = sym_data
            last = d1.iloc[-1]
            exit_px = float(last["close"])
            equity = _close_sp(open_trade, last["timestamp"], exit_px, "eod_close", trades, equity)
            equity_rows.append((last["timestamp"], equity))

    eq_df = pd.DataFrame(equity_rows, columns=["timestamp", "equity"])
    return trades, eq_df


def _close_sp(
    trade: Trade,
    ts: pd.Timestamp,
    price: float,
    reason: str,
    trades_list: list[Trade],
    equity: float,
) -> float:
    """Close a single-position trade. Returns new equity."""
    trade.exit_time = ts
    trade.exit_price = price
    trade.exit_reason = reason
    notional_at_entry = trade.entry_price * trade.quantity
    if trade.direction == "long":
        gross_pnl = (price - trade.entry_price) * trade.quantity
    else:
        gross_pnl = (trade.entry_price - price) * trade.quantity
    exit_fee = price * trade.quantity * TAKER_FEE
    trade.fees_usdt += exit_fee
    trade.pnl_usdt = gross_pnl - exit_fee
    trade.pnl_pct = (trade.pnl_usdt / notional_at_entry) if notional_at_entry else 0.0
    trades_list.append(trade)
    return equity + trade.pnl_usdt


# ─── Reporting ────────────────────────────────────────────────────────────────


def _close(
    trade: Trade,
    ts: pd.Timestamp,
    price: float,
    reason: str,
    trades_list: list[Trade],
    equity: float,
) -> float:
    """Realise a trade. Returns new equity after settling pnl + exit fee."""
    trade.exit_time = ts
    trade.exit_price = price
    trade.exit_reason = reason
    notional_at_entry = trade.entry_price * trade.quantity
    if trade.direction == "long":
        gross_pnl = (price - trade.entry_price) * trade.quantity
    else:
        gross_pnl = (trade.entry_price - price) * trade.quantity
    exit_fee = price * trade.quantity * TAKER_FEE
    trade.fees_usdt += exit_fee
    trade.pnl_usdt = gross_pnl - exit_fee
    trade.pnl_pct = (trade.pnl_usdt / notional_at_entry) if notional_at_entry else 0.0
    trades_list.append(trade)
    return equity + trade.pnl_usdt


# ─── Reporting ────────────────────────────────────────────────────────────────


def _format_summary(
    label: str,
    trades: list[Trade],
    eq_df: pd.DataFrame,
    start_balance: float,
    rejects: dict | None = None,
) -> str:
    lines = []
    lines.append("=" * 64)
    lines.append(f"  {label}")
    lines.append("=" * 64)
    if not trades:
        lines.append("  No trades executed.")
        if rejects:
            lines.append("  Rejection breakdown (candles blocked at each gate):")
            for k, v in rejects.items():
                if v:
                    lines.append(f"    {k:24s}: {v}")
        lines.append("=" * 64)
        return "\n".join(lines)

    df = pd.DataFrame([{
        "pnl_usdt": t.pnl_usdt,
        "pnl_pct": t.pnl_pct,
        "reason": t.exit_reason,
        "direction": t.direction,
    } for t in trades])

    n = len(df)
    wins = df[df["pnl_usdt"] > 0]
    losses = df[df["pnl_usdt"] <= 0]
    total_pnl = df["pnl_usdt"].sum()
    win_rate = len(wins) / n if n else 0.0
    avg_win = wins["pnl_usdt"].mean() if len(wins) else 0.0
    avg_loss = losses["pnl_usdt"].mean() if len(losses) else 0.0
    gross_win = wins["pnl_usdt"].sum() if len(wins) else 0.0
    gross_loss = abs(losses["pnl_usdt"].sum()) if len(losses) else 0.0
    profit_factor = (gross_win / gross_loss) if gross_loss > 0 else float("inf")
    expectancy = total_pnl / n if n else 0.0

    end_equity = float(eq_df["equity"].iloc[-1]) if not eq_df.empty else start_balance + total_pnl
    total_return_pct = (end_equity - start_balance) / start_balance * 100 if start_balance else 0.0

    if not eq_df.empty:
        eq_df = eq_df.copy()
        eq_df["peak"] = eq_df["equity"].cummax()
        eq_df["dd"] = (eq_df["equity"] - eq_df["peak"]) / eq_df["peak"]
        max_dd = float(eq_df["dd"].min()) * 100
        start_ts = eq_df["timestamp"].iloc[0]
        end_ts = eq_df["timestamp"].iloc[-1]
        period = f"{start_ts:%Y-%m-%d}  →  {end_ts:%Y-%m-%d}"
    else:
        max_dd = 0.0
        period = "n/a"

    reason_counts = df["reason"].value_counts().to_dict()
    longs = df[df["direction"] == "long"]
    shorts = df[df["direction"] == "short"]

    lines.append(f"  Period           : {period}")
    lines.append(f"  Start balance    : {start_balance:>10.2f} USDT")
    lines.append(f"  End balance      : {end_equity:>10.2f} USDT")
    lines.append(f"  Total return     : {total_return_pct:>+10.2f}%")
    lines.append("-" * 64)
    lines.append(f"  Trades           : {n:>10d}   (long {len(longs)} / short {len(shorts)})")
    lines.append(f"  Win rate         : {win_rate*100:>10.2f}%")
    lines.append(f"  Avg win          : {avg_win:>+10.2f} USDT")
    lines.append(f"  Avg loss         : {avg_loss:>+10.2f} USDT")
    lines.append(f"  Expectancy/trade : {expectancy:>+10.4f} USDT")
    if profit_factor == float("inf"):
        lines.append(f"  Profit factor    :        inf")
    else:
        lines.append(f"  Profit factor    : {profit_factor:>10.2f}")
    lines.append(f"  Max drawdown     : {max_dd:>+10.2f}%")
    lines.append(f"  Exit reasons     : {reason_counts}")
    if rejects:
        active = {k: v for k, v in rejects.items() if v}
        if active:
            lines.append(f"  Rejection counts : {active}")
    lines.append("=" * 64)
    return "\n".join(lines)


# ─── Parameter sweep with walk-forward validation ────────────────────────────


def _sweep_grid_trailing() -> list[StratParams]:
    """Trailing-stop variant. Kept modest to fit in ~10-15 min on top-20."""
    grid = []
    for tp in (0.02, 0.025, 0.03, 0.04, 0.06):
        for tsl in (1.0, 1.5, 2.5):
            for min_score in (3, 4, 5):
                for min_adx in (20, 25):
                    grid.append(StratParams(tp_pct=tp, tsl_pct=tsl, min_score=min_score, min_adx=min_adx))
    return grid


def _sweep_grid_atr() -> list[StratParams]:
    """ATR static-stop variant. Static SL/TP locked at entry from ATR multiples."""
    grid = []
    for sl_mult in (1.0, 1.5, 2.0, 2.5):
        for tp_mult in (1.5, 2.0, 3.0, 4.0):
            for min_score in (3, 4):
                for min_adx in (20, 25):
                    grid.append(StratParams(
                        exit_mode="atr",
                        atr_sl_mult=sl_mult,
                        atr_tp_mult=tp_mult,
                        min_score=min_score,
                        min_adx=min_adx,
                    ))
    return grid


def _sweep_grid_15m() -> list[StratParams]:
    """15m-primary trend variant. Tighter TPs/TSLs match the faster timeframe."""
    grid = []
    for tp in (0.01, 0.015, 0.02, 0.03):
        for tsl in (0.5, 0.8, 1.0):
            for min_score in (3, 4):
                for min_adx in (20, 25):
                    grid.append(StratParams(tp_pct=tp, tsl_pct=tsl, min_score=min_score, min_adx=min_adx))
    return grid


def _sweep_grid_meanrev() -> list[StratParams]:
    """Mean-reversion on extreme funding. Counter-trade the crowd."""
    grid = []
    for funding_thr in (0.0003, 0.0005, 0.0008, 0.0012):
        for tsl in (1.0, 1.5, 2.0):
            for tp in (0.015, 0.02, 0.03):
                grid.append(StratParams(
                    strategy_mode="meanrev_funding",
                    funding_threshold=funding_thr,
                    tsl_pct=tsl,
                    tp_pct=tp,
                    min_score=1,  # any non-zero score triggers in meanrev mode
                    min_adx=0,    # ranging conditions = low ADX; don't filter
                ))
    return grid


def _sweep_grid_momentum() -> list[StratParams]:
    """High-conviction breakout-momentum — trade only decisive moves.

    Like an active trader: don't buy every twitch above a recent high, require
    the coin to have ALREADY moved (mom_threshold), with a strong volume surge
    and optional ADX trend confirmation. Far fewer trades, higher edge per trade.
    TP fixed at 8% (dominant in the loose sweep); exits use the corrected trail.
    """
    grid = []
    for lookback in (10, 20):
        for mom_threshold in (0.01, 0.02, 0.03):   # require +1/2/3% recent move
            for min_adx in (0, 20, 25):            # trend-strength confirmation
                for vol_mult in (1.5, 2.0):        # volume surge
                    for tsl in (1.5, 3.5):
                        grid.append(StratParams(
                            strategy_mode="momentum",
                            mom_lookback=lookback,
                            mom_threshold=mom_threshold,
                            vol_mult=vol_mult,
                            tsl_pct=tsl,
                            tp_pct=0.08,
                            min_score=1,   # momentum sets score = ±1 on a valid breakout
                            min_adx=min_adx,
                        ))
    return grid


def _sweep_grid(variant: str) -> list[StratParams]:
    if variant == "atr":
        return _sweep_grid_atr()
    if variant == "15m":
        return _sweep_grid_15m()
    if variant == "meanrev":
        return _sweep_grid_meanrev()
    if variant == "momentum":
        return _sweep_grid_momentum()
    return _sweep_grid_trailing()


def _run_window(
    data: dict, params: StratParams, start_balance: float,
    start_ts: Optional[pd.Timestamp], end_ts: Optional[pd.Timestamp],
    use_mtf: bool = True,
) -> tuple[int, float]:
    """Run one params combo across all symbols in one time window.

    Returns (total_trades, pooled_return_pct).
    """
    total_trades = 0
    pooled_delta = 0.0
    for sym, (d1, d4, d15, df_fund, df_oi) in data.items():
        trades, eq_df, _ = simulate_symbol(
            sym, d1, d4, d15, df_fund, df_oi, start_balance,
            params=params, start_ts=start_ts, end_ts=end_ts,
            skip_indicators=True, use_mtf=use_mtf,
        )
        total_trades += len(trades)
        if not eq_df.empty:
            pooled_delta += float(eq_df["equity"].iloc[-1]) - start_balance
    pool_basis = start_balance * len(data)
    pooled_return = (pooled_delta / pool_basis * 100.0) if pool_basis else 0.0
    return total_trades, pooled_return


def sweep_walk_forward(
    exchange, symbols: list[str], since_ms: int, until_ms: int,
    start_balance: float, tune_frac: float = 0.7, variant: str = "trailing",
) -> None:
    """Sweep parameter grid on first `tune_frac` of data, test top 5 on the rest."""
    # Load + precompute once per symbol — the sweep reuses the same indicator columns.
    data: dict = {}
    for sym in symbols:
        log.info("Loading %s ...", sym)
        try:
            df_1h = _load_or_fetch(exchange, sym, "ohlcv", "1h", since_ms, until_ms)
            df_4h = _load_or_fetch(exchange, sym, "ohlcv", "4h", since_ms, until_ms)
            df_15m = _load_or_fetch(exchange, sym, "ohlcv", "15m", since_ms, until_ms)
            df_funding = _load_or_fetch(exchange, sym, "funding", "8h", since_ms, until_ms)
            df_oi = _load_or_fetch(exchange, sym, "oi", "1h", since_ms, until_ms)
        except Exception as e:
            log.error("  data fetch failed: %s", e)
            continue
        if len(df_1h) < 400:
            log.warning("  insufficient 1h history (%d) — skipping", len(df_1h))
            continue
        d1 = indicators.compute_all(df_1h.copy())
        d4 = indicators.compute_all(df_4h.copy())
        d15 = indicators.compute_all(df_15m.copy())
        if variant == "15m":
            # 15m primary, 1h as trend filter, MTF disabled. The third slot is
            # unused since use_mtf=False; passing d1 just satisfies the tuple shape.
            data[sym] = (d15, d1, d1, df_funding, df_oi)
        else:
            data[sym] = (d1, d4, d15, df_funding, df_oi)

    if not data:
        log.error("No symbols loaded — aborting sweep.")
        return

    mid_ms = since_ms + int(tune_frac * (until_ms - since_ms))
    mid_ts = pd.to_datetime(mid_ms, unit="ms", utc=True)
    log.info("Walk-forward split: tune %s → %s | test %s → %s",
             pd.to_datetime(since_ms, unit="ms", utc=True).strftime("%Y-%m-%d"),
             mid_ts.strftime("%Y-%m-%d"),
             mid_ts.strftime("%Y-%m-%d"),
             pd.to_datetime(until_ms, unit="ms", utc=True).strftime("%Y-%m-%d"))

    use_mtf = variant not in ("15m", "momentum")
    grid = _sweep_grid(variant)
    log.info("Sweeping %d parameter combos (variant=%s, use_mtf=%s) across %d symbols ...",
             len(grid), variant, use_mtf, len(data))
    results = []
    for idx, params in enumerate(grid, 1):
        n_trades, ret = _run_window(data, params, start_balance, start_ts=None, end_ts=mid_ts, use_mtf=use_mtf)
        results.append({"params": params, "tune_trades": n_trades, "tune_return": ret})
        if idx % 10 == 0 or idx == len(grid):
            log.info("  [%d/%d] %s → %d trades, %+.2f%%", idx, len(grid), params.label(), n_trades, ret)

    # Filter to combos with enough tuning trades for statistical meaning.
    MIN_TUNE_TRADES = 20
    eligible = [r for r in results if r["tune_trades"] >= MIN_TUNE_TRADES]
    if not eligible:
        log.warning("No combo had >= %d tuning trades — falling back to all combos.", MIN_TUNE_TRADES)
        eligible = results
    eligible.sort(key=lambda r: r["tune_return"], reverse=True)
    top = eligible[:5]

    log.info("Re-running top 5 combos on out-of-sample test window ...")
    for r in top:
        n_trades, ret = _run_window(data, r["params"], start_balance, start_ts=mid_ts, end_ts=None, use_mtf=use_mtf)
        r["test_trades"] = n_trades
        r["test_return"] = ret

    # Also evaluate the *current config* (baseline) on the test window so we have
    # a comparison: would tuning have actually helped?
    baseline = StratParams()
    baseline_test_trades, baseline_test_ret = _run_window(
        data, baseline, start_balance, start_ts=mid_ts, end_ts=None, use_mtf=use_mtf,
    )

    # ── Report ────────────────────────────────────────────────────────────────
    print()
    print("=" * 96)
    print("  PARAMETER SWEEP — Walk-Forward Validation")
    print("=" * 96)
    print(f"  Symbols evaluated   : {len(data)}")
    print(f"  Start balance/sym   : {start_balance:.2f} USDT")
    print(f"  Grid size           : {len(grid)} combos")
    print(f"  Tuning window       : first {int(tune_frac*100)}% of data")
    print(f"  Test window         : last  {int((1-tune_frac)*100)}% of data (unseen during selection)")
    print(f"  Min trades to rank  : {MIN_TUNE_TRADES}  (combos below this excluded)")
    print("-" * 96)
    header = f"  {'#':<3} {'Params':<46} {'Tune Trd':>9} {'Tune Ret':>10}  {'Test Trd':>9} {'Test Ret':>10}"
    print(header)
    print("-" * 96)
    for i, r in enumerate(top, 1):
        p = r["params"]
        print(f"  {i:<3} {p.label():<46} {r['tune_trades']:>9d} {r['tune_return']:>+9.2f}%  "
              f"{r['test_trades']:>9d} {r['test_return']:>+9.2f}%")
    print("-" * 96)
    print(f"  {'·':<3} {'BASELINE (current config)':<46} {'':>9} {'':>10}  "
          f"{baseline_test_trades:>9d} {baseline_test_ret:>+9.2f}%")
    print("=" * 96)
    print()
    print("  HOW TO READ THIS:")
    print("    • Tune Ret was used to pick these combos — it's the best on tuning data.")
    print("    • Test Ret is the SAME combo run on data it was NEVER fit to. That's the honest number.")
    print("    • Compare each combo's Test Ret to the BASELINE (current config) Test Ret.")
    print("    • If most top combos beat baseline on test → tuning has real value.")
    print("    • If top combos UNDERPERFORM baseline on test → we overfit, keep current config.")
    print()


# ─── Entry point ──────────────────────────────────────────────────────────────


def _top_n_by_volume(exchange, n: int) -> list[str]:
    """Pick the top N USDT-M perpetual pairs by current 24h quote volume.

    Mirrors scanner._top_by_volume but lets us pick exactly N for backtest sweeps.
    Note: uses *current* volume to pick the universe — there's survivorship bias
    against pairs that were top-volume historically but aren't now. The live bot
    has the same property, so the backtest is faithful to live behaviour.
    """
    exchange.load_markets(True)
    tickers = exchange.fetch_tickers()
    cands: list[tuple[str, float]] = []
    for symbol, ticker in tickers.items():
        if not symbol.endswith("/USDT:USDT"):
            continue
        vol = ticker.get("quoteVolume") or 0
        if vol < config.MIN_24H_VOLUME_USDT:
            continue
        cands.append((symbol, float(vol)))
    cands.sort(key=lambda x: x[1], reverse=True)
    return [s for s, _ in cands[:n]]


# ═══════════════════════════════════════════════════════════════════════════════
#  SCALPING BACKTEST
# ═══════════════════════════════════════════════════════════════════════════════


def backtest_scalp(
    exchange,
    symbols: list[str],
    since_ms: int,
    until_ms: int,
    leverage: int = 50,
    risk_usd: float = 3.0,
    max_trades_per_day: int = 10,
    sl_pct: float = 0.002,
    tp_pct: float = 0.006,
    start_balance: float = 100.0,
) -> tuple[list[Trade], pd.DataFrame]:
    """Backtest the scalping strategy on 1m historical data.

    Simulates: scan 1m candles → enter on breakout/momentum → hold max 5min → exit on SL/TP/time.
    """
    import scalper

    log.info("Loading 1m data for %d symbols...", len(symbols))
    data: dict = {}
    for sym in symbols:
        try:
            df_1m = _load_or_fetch(exchange, sym, "ohlcv", "1m", since_ms, until_ms)
            df_5m = _load_or_fetch(exchange, sym, "ohlcv", "5m", since_ms, until_ms)
        except Exception as e:
            log.warning("Data fetch failed for %s: %s", sym, e)
            continue
        if len(df_1m) < 60:
            continue
        d1 = scalper.compute_scalp_indicators(df_1m.copy())
        d5 = scalper.compute_scalp_indicators(df_5m.copy()) if not df_5m.empty else pd.DataFrame()
        data[sym] = (d1, d5)

    if not data:
        return [], pd.DataFrame(columns=["timestamp", "equity"])

    # Build timeline
    all_ts = sorted(set(ts for sym, (d1, d5) in data.items() for ts in d1["timestamp"]))
    warmup = 30
    ts_list = all_ts[warmup:]

    trades: list[Trade] = []
    equity = start_balance
    equity_rows: list[tuple[pd.Timestamp, float]] = []

    open_trade: Trade | None = None
    entry_ts_idx: int = 0
    trades_today: int = 0
    daily_pnl: float = 0.0
    current_date: str = ""

    fee_rate = config.SCALP_TAKER_FEE + config.SCALP_SLIPPAGE  # per side

    for idx, ts in enumerate(ts_list):
        date_str = ts.strftime("%Y-%m-%d")
        if date_str != current_date:
            current_date = date_str
            trades_today = 0
            daily_pnl = 0.0

        # Check daily limits
        if trades_today >= max_trades_per_day:
            equity_rows.append((ts, equity))
            continue
        if daily_pnl <= -config.MAX_DAILY_LOSS_USD:
            equity_rows.append((ts, equity))
            continue

        # ── Manage open position ──────────────────────────────────────────────
        if open_trade is not None:
            sym = open_trade.symbol
            d1, d5 = data.get(sym, (None, None))
            if d1 is not None:
                bar_row = d1[d1["timestamp"] == ts]
                if not bar_row.empty:
                    high = float(bar_row["high"].iloc[0])
                    low = float(bar_row["low"].iloc[0])
                    close = float(bar_row["close"].iloc[0])

                    # SL check
                    if open_trade.direction == "long" and low <= open_trade.stop_price:
                        exit_px = open_trade.stop_price * (1.0 - config.SCALP_SLIPPAGE)
                        pnl = (exit_px - open_trade.entry_price) * open_trade.quantity
                        pnl -= open_trade.entry_price * open_trade.quantity * fee_rate * 2
                        equity += pnl
                        open_trade.exit_time = ts
                        open_trade.exit_price = exit_px
                        open_trade.pnl_usdt = pnl
                        open_trade.pnl_pct = pnl / (open_trade.entry_price * open_trade.quantity)
                        open_trade.exit_reason = "stop_loss"
                        trades.append(open_trade)
                        daily_pnl += pnl
                        trades_today += 1
                        open_trade = None
                    elif open_trade.direction == "short" and high >= open_trade.stop_price:
                        exit_px = open_trade.stop_price * (1.0 + config.SCALP_SLIPPAGE)
                        pnl = (open_trade.entry_price - exit_px) * open_trade.quantity
                        pnl -= open_trade.entry_price * open_trade.quantity * fee_rate * 2
                        equity += pnl
                        open_trade.exit_time = ts
                        open_trade.exit_price = exit_px
                        open_trade.pnl_usdt = pnl
                        open_trade.pnl_pct = pnl / (open_trade.entry_price * open_trade.quantity)
                        open_trade.exit_reason = "stop_loss"
                        trades.append(open_trade)
                        daily_pnl += pnl
                        trades_today += 1
                        open_trade = None
                    # TP check
                    elif open_trade is not None:
                        if open_trade.direction == "long" and high >= open_trade.take_profit_price:
                            exit_px = open_trade.take_profit_price * (1.0 - config.SCALP_SLIPPAGE)
                            pnl = (exit_px - open_trade.entry_price) * open_trade.quantity
                            pnl -= open_trade.entry_price * open_trade.quantity * fee_rate * 2
                            equity += pnl
                            open_trade.exit_time = ts
                            open_trade.exit_price = exit_px
                            open_trade.pnl_usdt = pnl
                            open_trade.pnl_pct = pnl / (open_trade.entry_price * open_trade.quantity)
                            open_trade.exit_reason = "take_profit"
                            trades.append(open_trade)
                            daily_pnl += pnl
                            trades_today += 1
                            open_trade = None
                        elif open_trade.direction == "short" and low <= open_trade.take_profit_price:
                            exit_px = open_trade.take_profit_price * (1.0 + config.SCALP_SLIPPAGE)
                            pnl = (open_trade.entry_price - exit_px) * open_trade.quantity
                            pnl -= open_trade.entry_price * open_trade.quantity * fee_rate * 2
                            equity += pnl
                            open_trade.exit_time = ts
                            open_trade.exit_price = exit_px
                            open_trade.pnl_usdt = pnl
                            open_trade.pnl_pct = pnl / (open_trade.entry_price * open_trade.quantity)
                            open_trade.exit_reason = "take_profit"
                            trades.append(open_trade)
                            daily_pnl += pnl
                            trades_today += 1
                            open_trade = None

                    # Time exit
                    if open_trade is not None and (idx - entry_ts_idx) > config.SCALP_MAX_HOLD_SECONDS / 60:
                        exit_px = close * (1.0 - config.SCALP_SLIPPAGE) if open_trade.direction == "long" else close * (1.0 + config.SCALP_SLIPPAGE)
                        if open_trade.direction == "long":
                            pnl = (exit_px - open_trade.entry_price) * open_trade.quantity
                        else:
                            pnl = (open_trade.entry_price - exit_px) * open_trade.quantity
                        pnl -= open_trade.entry_price * open_trade.quantity * fee_rate * 2
                        equity += pnl
                        open_trade.exit_time = ts
                        open_trade.exit_price = exit_px
                        open_trade.pnl_usdt = pnl
                        open_trade.pnl_pct = pnl / (open_trade.entry_price * open_trade.quantity)
                        open_trade.exit_reason = "time_exit"
                        trades.append(open_trade)
                        daily_pnl += pnl
                        trades_today += 1
                        open_trade = None

        # ── Look for new entry ────────────────────────────────────────────────
        if open_trade is None and trades_today < max_trades_per_day:
            best_signal = None
            best_strength = 0.0

            for sym, (d1, d5) in data.items():
                bar_row = d1[d1["timestamp"] == ts]
                if bar_row.empty:
                    continue
                bi = bar_row.index[0]
                if bi < 20:
                    continue

                # Manual signal detection (simplified for backtest speed)
                breakout = scalper._detect_breakout(d1.iloc[:bi+1])
                if breakout["signal"] != "none":
                    dir_ = breakout["signal"]
                    entry = float(bar_row["close"].iloc[0])
                    sl = entry * (1 - sl_pct) if dir_ == "long" else entry * (1 + sl_pct)
                    tp = entry * (1 + tp_pct) if dir_ == "long" else entry * (1 - tp_pct)
                    rr = tp_pct / sl_pct
                    if rr >= 2.0 and breakout["strength"] > best_strength:
                        best_signal = (sym, dir_, entry, sl, tp, leverage, "breakout")
                        best_strength = breakout["strength"]

            if best_signal is not None:
                sym, dir_, entry, sl, tp, lev, setup = best_signal
                # Size: risk_usd / (sl_pct) = notional
                notional = risk_usd / sl_pct
                qty = notional / entry
                margin = notional / lev

                if margin <= equity * 0.5 and margin >= 1.0:
                    entry_fee = notional * fee_rate
                    equity -= entry_fee

                    open_trade = Trade(
                        symbol=sym, direction=dir_, entry_time=ts,
                        entry_price=entry, quantity=qty, leverage=lev,
                        score=0, fees_usdt=entry_fee,
                    )
                    open_trade.stop_price = sl
                    open_trade.take_profit_price = tp
                    entry_ts_idx = idx

        equity_rows.append((ts, equity))

    # Close any open position
    if open_trade is not None:
        sym = open_trade.symbol
        d1, d5 = data.get(sym, (None, None))
        if d1 is not None:
            last = d1.iloc[-1]
            close = float(last["close"])
            exit_px = close * (1.0 - config.SCALP_SLIPPAGE) if open_trade.direction == "long" else close * (1.0 + config.SCALP_SLIPPAGE)
            if open_trade.direction == "long":
                pnl = (exit_px - open_trade.entry_price) * open_trade.quantity
            else:
                pnl = (open_trade.entry_price - exit_px) * open_trade.quantity
            pnl -= open_trade.entry_price * open_trade.quantity * fee_rate * 2
            equity += pnl
            open_trade.exit_time = last["timestamp"]
            open_trade.exit_price = exit_px
            open_trade.pnl_usdt = pnl
            open_trade.pnl_pct = pnl / (open_trade.entry_price * open_trade.quantity)
            open_trade.exit_reason = "eod"
            trades.append(open_trade)

    eq_df = pd.DataFrame(equity_rows, columns=["timestamp", "equity"])
    return trades, eq_df


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backtest the futures bot strategy on historical Binance data.")
    parser.add_argument("--symbols", default=DEFAULT_SYMBOLS,
                        help=f"comma-separated CCXT symbols (default: {DEFAULT_SYMBOLS})")
    parser.add_argument("--top-n", type=int, default=0,
                        help="if set, ignore --symbols and pick the top N USDT-M perpetuals by current volume")
    parser.add_argument("--months", type=int, default=6, help="months of history to test (default: 6)")
    parser.add_argument("--start-balance", type=float, default=100.0,
                        help="paper starting balance per symbol in USDT (default: 100)")
    parser.add_argument("--sweep", action="store_true",
                        help="run a parameter sweep with walk-forward validation instead of a single backtest")
    parser.add_argument("--variant", default="trailing",
                        choices=["trailing", "atr", "15m", "meanrev", "momentum"],
                        help="strategy variant for sweep: 'trailing' (default), 'atr' (static ATR SL/TP), "
                             "'15m' (15m primary timeframe), 'meanrev' (counter-trade extreme funding), "
                             "'momentum' (breakout on the movers)")
    parser.add_argument("--tune-frac", type=float, default=0.7,
                        help="fraction of data used for tuning when --sweep (default: 0.7)")
    parser.add_argument("--single-position", action="store_true",
                        help="Simulate single-position capital concentration (matches live bot behavior)")
    parser.add_argument("--partial-tp", action="store_true", default=True,
                        help="Enable partial take-profits in single-position mode (default: True)")
    parser.add_argument("--tp-first", type=float, default=0.04,
                        help="First partial TP level (default: 0.04 = 4%%)")
    parser.add_argument("--tp-second", type=float, default=0.08,
                        help="Second partial TP level (default: 0.08 = 8%%)")
    parser.add_argument("--tsl-mult", type=float, default=2.0,
                        help="ATR multiplier for trailing stop (default: 2.0)")
    parser.add_argument("--max-hold", type=int, default=48,
                        help="Max hold time in 1h bars (default: 48)")
    parser.add_argument("--min-confidence", type=str, default="B", choices=["A", "B"],
                        help="Minimum signal confidence to trade (default: B)")
    parser.add_argument("--scalp", action="store_true",
                        help="Run scalping backtest (1m timeframe, 50-100x leverage)")
    parser.add_argument("--scalp-leverage", type=int, default=50,
                        help="Leverage for scalping backtest (default: 50)")
    parser.add_argument("--scalp-risk", type=float, default=3.0,
                        help="Risk per trade in USD (default: 3.0)")
    parser.add_argument("--scalp-max-trades", type=int, default=10,
                        help="Max trades per day (default: 10)")
    parser.add_argument("--scalp-sl", type=float, default=0.002,
                        help="Stop loss %% from entry (default: 0.002 = 0.2%%)")
    parser.add_argument("--scalp-tp", type=float, default=0.006,
                        help="Take profit %% from entry (default: 0.006 = 0.6%%)")
    # Single-config knobs (non-sweep). Used to validate a chosen combo over a
    # long window with the full per-symbol breakdown. Defaults match the best
    # momentum combo from the conviction sweep.
    parser.add_argument("--mom-lookback", type=int, default=20)
    parser.add_argument("--mom-threshold", type=float, default=0.02)
    parser.add_argument("--vol-mult", type=float, default=2.0)
    parser.add_argument("--tsl", type=float, default=3.5)
    parser.add_argument("--tp", type=float, default=0.08)
    parser.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=args.log_level,
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%H:%M:%S",
    )

    exchange = ccxt.binanceusdm({"enableRateLimit": True})
    exchange.load_markets()

    if args.top_n > 0:
        log.info("Selecting top %d pairs by current 24h USDT volume ...", args.top_n)
        symbols = _top_n_by_volume(exchange, args.top_n)
        if not symbols:
            log.error("No pairs returned from top-N selection — check connectivity.")
            return 1
    else:
        symbols = [s.strip() for s in args.symbols.split(",") if s.strip()]
    now_ms = _floor_day_ms(int(time.time() * 1000))
    since_ms = now_ms - args.months * 30 * 24 * 60 * 60 * 1000

    log.info("Backtest window: %s → %s  (%d months)",
             pd.to_datetime(since_ms, unit="ms", utc=True).strftime("%Y-%m-%d"),
             pd.to_datetime(now_ms, unit="ms", utc=True).strftime("%Y-%m-%d"),
             args.months)
    log.info("Symbols: %s", symbols)
    log.info("Start balance per symbol: %.2f USDT", args.start_balance)

    if args.sweep:
        sweep_walk_forward(exchange, symbols, since_ms, now_ms, args.start_balance,
                           args.tune_frac, variant=args.variant)
        return 0

    # ── Single-position mode (matches live bot) ──────────────────────────────
    if args.single_position:
        sp_params = SinglePositionParams(
            capital=args.start_balance,
            partial_tp=args.partial_tp,
            tp_first_pct=args.tp_first,
            tp_second_pct=args.tp_second,
            tsl_mult=args.tsl_mult,
            max_hold_bars=args.max_hold,
            min_confidence=args.min_confidence,
        )
        log.info("=" * 64)
        log.info("SINGLE-POSITION MODE (matches live bot behavior)")
        log.info("Capital: %.2f USDT | Partial TP: %s | TP1: %.1f%% | TP2: %.1f%%",
                 sp_params.capital, sp_params.partial_tp,
                 sp_params.tp_first_pct * 100, sp_params.tp_second_pct * 100)
        log.info("TSL mult: %.1fx ATR | Max hold: %d bars | Min confidence: %s",
                 sp_params.tsl_mult, sp_params.max_hold_bars, sp_params.min_confidence)
        log.info("=" * 64)

        trades, eq_df = simulate_single_position(
            exchange, symbols, since_ms, now_ms, sp_params,
        )
        print(_format_summary(
            f"SINGLE-POSITION (capital={args.start_balance:.0f}, all symbols)",
            trades, eq_df, args.start_balance,
        ))
        return 0

    # ── Scalping backtest ────────────────────────────────────────────────────
    if args.scalp:
        log.info("=" * 64)
        log.info("SCALPING BACKTEST")
        log.info("Leverage: %dx | Risk/trade: $%.0f | Max trades/day: %d | SL: %.2f%% | TP: %.2f%%",
                 args.scalp_leverage, args.scalp_risk, args.scalp_max_trades,
                 args.scalp_sl * 100, args.scalp_tp * 100)
        log.info("=" * 64)

        trades, eq_df = backtest_scalp(
            exchange, symbols, since_ms, now_ms,
            leverage=args.scalp_leverage,
            risk_usd=args.scalp_risk,
            max_trades_per_day=args.scalp_max_trades,
            sl_pct=args.scalp_sl,
            tp_pct=args.scalp_tp,
            start_balance=args.start_balance,
        )
        print(_format_summary(
            f"SCALPING (lev={args.scalp_leverage}x, risk=${args.scalp_risk}, SL={args.scalp_sl*100:.2f}%, TP={args.scalp_tp*100:.2f}%)",
            trades, eq_df, args.start_balance,
        ))
        return 0

    # Build the strategy params for this single (non-sweep) run.
    if args.variant == "momentum":
        run_params = StratParams(
            strategy_mode="momentum", mom_lookback=args.mom_lookback,
            mom_threshold=args.mom_threshold, vol_mult=args.vol_mult,
            tsl_pct=args.tsl, tp_pct=args.tp, min_score=1, min_adx=0,
        )
        run_use_mtf = False
        log.info("Single-config run: %s", run_params.label())
    else:
        run_params = StratParams()
        run_use_mtf = True

    all_trades: list[Trade] = []
    per_symbol_summaries: list[str] = []
    aggregate_equity_frames: list[pd.DataFrame] = []

    for sym in symbols:
        log.info("─── %s ───", sym)
        try:
            df_1h = _load_or_fetch(exchange, sym, "ohlcv", "1h", since_ms, now_ms)
            df_4h = _load_or_fetch(exchange, sym, "ohlcv", "4h", since_ms, now_ms)
            df_15m = _load_or_fetch(exchange, sym, "ohlcv", "15m", since_ms, now_ms)
            df_funding = _load_or_fetch(exchange, sym, "funding", "8h", since_ms, now_ms)
            df_oi = _load_or_fetch(exchange, sym, "oi", "1h", since_ms, now_ms)
        except Exception as e:
            log.error("Data fetch failed for %s: %s", sym, e)
            continue

        log.info("  candles 1h=%d 4h=%d 15m=%d  funding=%d  oi=%d",
                 len(df_1h), len(df_4h), len(df_15m), len(df_funding), len(df_oi))
        if len(df_1h) < 300:
            log.warning("  insufficient 1h history (%d) — skipping", len(df_1h))
            continue

        trades, eq_df, rejects = simulate_symbol(
            sym, df_1h, df_4h, df_15m, df_funding, df_oi, args.start_balance,
            params=run_params, use_mtf=run_use_mtf,
        )
        log.info("  → %d trades", len(trades))

        all_trades.extend(trades)
        if not eq_df.empty:
            eq_renamed = eq_df.rename(columns={"equity": sym}).set_index("timestamp")
            # The equity curve can repeat a timestamp (e.g. the final-bar close
            # is appended on top of that bar's in-loop row). Collapse duplicates
            # so the cross-symbol concat below has a unique index.
            eq_renamed = eq_renamed[~eq_renamed.index.duplicated(keep="last")]
            aggregate_equity_frames.append(eq_renamed)
        per_symbol_summaries.append(_format_summary(
            f"PER-SYMBOL: {sym}", trades, eq_df, args.start_balance, rejects,
        ))

    print()
    for s in per_symbol_summaries:
        print(s)
        print()

    if aggregate_equity_frames:
        combined = pd.concat(aggregate_equity_frames, axis=1).sort_index().ffill().bfill()
        combined["portfolio"] = combined.sum(axis=1)
        portfolio_start = args.start_balance * len(aggregate_equity_frames)
        agg_eq_df = combined[["portfolio"]].rename(columns={"portfolio": "equity"}).reset_index()
        print(_format_summary(
            f"AGGREGATE (all symbols, ${portfolio_start:.0f} pooled, each traded independently)",
            all_trades, agg_eq_df, portfolio_start,
        ))
    else:
        print(_format_summary("AGGREGATE", [], pd.DataFrame(), args.start_balance))

    return 0


if __name__ == "__main__":
    sys.exit(main())
