"""Streamlit signal dashboard.

This is the *non-trading* mode of the bot. It connects read-only to Binance
(testnet or mainnet), scans the top USDT-M futures pairs, and shows you what
trades it would suggest — with chart, indicator breakdown, leverage, and
position-size recommendation.

Run with:
    streamlit run app.py

The app does NOT place any orders. To execute a suggestion you would do it
yourself on the Binance website (or you can switch back to the autonomous
bot via `python run.py`).
"""

from __future__ import annotations
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

import ccxt
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

import config
import filters
import indicators
import marketcap
import risk
import scanner
import signal_tracker
import signals as sig_module

LATEST_SCAN_FILE = Path(__file__).parent / "latest_scan.json"
BACKGROUND_FRESH_SECONDS = 30 * 60   # treat scanner output as "fresh" for 30 min

logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

st.set_page_config(
    page_title="Binance Futures Signal Dashboard",
    layout="wide",
    initial_sidebar_state="expanded",
)


# ── Exchange connection ──────────────────────────────────────────────────────

@st.cache_resource(show_spinner=False)
def get_exchange() -> ccxt.binanceusdm:
    if not config.API_KEY or not config.API_SECRET:
        return None  # type: ignore
    ex = ccxt.binanceusdm({
        "apiKey": config.API_KEY,
        "secret": config.API_SECRET,
        "enableRateLimit": True,
        "options": {"defaultType": "future", "adjustForTimeDifference": True},
    })
    if config.TESTNET:
        ex.set_sandbox_mode(True)
    ex.load_markets()
    return ex


@st.cache_data(ttl=60, show_spinner=False)
def get_balance(_ex) -> dict:
    try:
        bal = _ex.fetch_balance({"type": "future"})
        usdt = bal.get("USDT", {})
        return {
            "total": float(usdt.get("total") or 0),
            "free": float(usdt.get("free") or 0),
            "used": float(usdt.get("used") or 0),
        }
    except Exception as e:
        return {"total": 0.0, "free": 0.0, "used": 0.0, "error": str(e)}


@dataclass
class _LightSignal:
    """Lightweight Signal-shaped object reconstituted from latest_scan.json."""
    symbol: str
    direction: str
    score: int
    atr: float
    atr_pct: float
    price: float
    details: dict


def _load_background_scan() -> tuple[list, list[str], str | None]:
    """Try to read latest_scan.json. Returns ([], [], None) if missing/stale."""
    if not LATEST_SCAN_FILE.exists():
        return [], [], None
    try:
        data = json.loads(LATEST_SCAN_FILE.read_text())
        ts = data.get("ts")
        ts_dt = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - ts_dt).total_seconds()
        if age > BACKGROUND_FRESH_SECONDS:
            return [], [], ts  # stale — caller decides to do a live scan instead
        sigs = [_LightSignal(**s) for s in data.get("signals", [])]
        return sigs, data.get("scanned_pairs", []), ts
    except Exception:
        return [], [], None


@st.cache_data(ttl=900, show_spinner="Scanning market…")
def run_live_scan(_ex) -> tuple[list, list[str]]:
    pairs = scanner.fetch_top_pairs(_ex)
    if not pairs:
        return [], []
    sigs = sig_module.analyse(_ex, pairs)
    return sigs, pairs


def get_signals(_ex) -> tuple[list, list[str], str]:
    """Prefer the background scanner's latest output. Fall back to live.

    Returns (signals, scanned_pairs, source_label) where source_label is one
    of 'background' or 'live'.
    """
    sigs, pairs, ts = _load_background_scan()
    if sigs:
        return sigs, pairs, f"background scanner @ {ts}"
    sigs, pairs = run_live_scan(_ex)
    return sigs, pairs, "live (run on page load)"


@st.cache_data(ttl=300, show_spinner=False)
def fetch_price(_ex, symbol: str) -> float | None:
    try:
        t = _ex.fetch_ticker(symbol)
        return float(t.get("last") or t.get("close") or 0)
    except Exception:
        return None


@st.cache_data(ttl=600, show_spinner="Loading candles…")
def fetch_candles(_ex, symbol: str, timeframe: str = "1h", limit: int = 200) -> pd.DataFrame:
    raw = _ex.fetch_ohlcv(symbol, timeframe, limit=limit)
    df = pd.DataFrame(raw, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms")
    df = indicators.compute_all(df)
    return df


# ── Helpers ──────────────────────────────────────────────────────────────────

def _signal_emoji(direction: str) -> str:
    return {"long": "🟢 LONG", "short": "🔴 SHORT", "neutral": "⚪ NEUTRAL"}.get(direction, direction)


def _build_chart(df: pd.DataFrame, symbol: str, timeframe: str) -> go.Figure:
    fig = make_subplots(
        rows=3, cols=1, shared_xaxes=True,
        row_heights=[0.6, 0.2, 0.2],
        vertical_spacing=0.03,
        subplot_titles=(f"{symbol} — {timeframe}", "RSI (14)", "MACD"),
    )

    fig.add_trace(go.Candlestick(
        x=df["timestamp"], open=df["open"], high=df["high"],
        low=df["low"], close=df["close"], name="price",
        increasing_line_color="#26a69a", decreasing_line_color="#ef5350",
    ), row=1, col=1)

    for col, color in [("ema9", "#42a5f5"), ("ema21", "#fdd835"), ("ema50", "#ab47bc")]:
        if col in df.columns:
            fig.add_trace(
                go.Scatter(x=df["timestamp"], y=df[col], name=col.upper(),
                           line=dict(color=color, width=1)),
                row=1, col=1,
            )

    if "bb_upper" in df.columns:
        fig.add_trace(go.Scatter(
            x=df["timestamp"], y=df["bb_upper"], name="BB upper",
            line=dict(color="rgba(150,150,150,0.4)", width=1, dash="dot"),
        ), row=1, col=1)
        fig.add_trace(go.Scatter(
            x=df["timestamp"], y=df["bb_lower"], name="BB lower",
            line=dict(color="rgba(150,150,150,0.4)", width=1, dash="dot"),
            fill="tonexty", fillcolor="rgba(150,150,150,0.05)",
        ), row=1, col=1)

    if "rsi" in df.columns:
        fig.add_trace(go.Scatter(x=df["timestamp"], y=df["rsi"], name="RSI",
                                 line=dict(color="#ffb74d")), row=2, col=1)
        fig.add_hline(y=70, line=dict(color="rgba(239,83,80,0.4)", dash="dot"), row=2, col=1)
        fig.add_hline(y=30, line=dict(color="rgba(38,166,154,0.4)", dash="dot"), row=2, col=1)

    if {"macd", "macd_signal", "macd_hist"}.issubset(df.columns):
        fig.add_trace(go.Bar(x=df["timestamp"], y=df["macd_hist"], name="MACD hist",
                             marker_color="rgba(120,144,156,0.6)"), row=3, col=1)
        fig.add_trace(go.Scatter(x=df["timestamp"], y=df["macd"], name="MACD",
                                 line=dict(color="#42a5f5", width=1)), row=3, col=1)
        fig.add_trace(go.Scatter(x=df["timestamp"], y=df["macd_signal"], name="signal",
                                 line=dict(color="#ef5350", width=1)), row=3, col=1)

    fig.update_layout(
        height=720, showlegend=True,
        xaxis_rangeslider_visible=False,
        margin=dict(l=10, r=10, t=40, b=10),
        legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0),
    )
    return fig


def _suggested_position_size(balance: float, leverage: int, atr_pct: float, price: float) -> tuple[float, float]:
    """Return (margin_usdt, notional_usdt) suggestion for the user to consider.

    Uses the same logic as the autonomous bot: smaller of (risk-sized, margin-%-sized).
    """
    if balance <= 0 or price <= 0:
        return 0.0, 0.0
    sl_distance = price * (config.TSL_CALLBACK_PCT / 100.0) if config.SL_MODE == "trailing" else atr_pct * price * config.SL_ATR_MULTIPLIER
    risk_notional = (balance * config.RISK_PER_TRADE) / (sl_distance / price) if sl_distance > 0 else 0
    margin_notional = balance * config.POSITION_MARGIN_PCT * leverage
    notional = min(risk_notional, margin_notional) if risk_notional > 0 else margin_notional
    margin = notional / max(leverage, 1)
    return round(margin, 2), round(notional, 2)


# ── Sidebar ──────────────────────────────────────────────────────────────────

st.sidebar.title("Signal Dashboard")
st.sidebar.markdown(
    f"**Mode:** `{'TESTNET' if config.TESTNET else 'MAINNET'}`  \n"
    f"**Strategies:** Trend + Momentum + Mean-Reversion + Vol-Breakout  \n"
    f"**Regime-aware:** Yes | **Kelly sizing:** Yes | **Partial TP:** Yes"
)

if st.sidebar.button("🔄 Refresh now (clear cache)", use_container_width=True):
    st.cache_data.clear()
    st.rerun()

st.sidebar.markdown("---")
st.sidebar.markdown(
    "**This dashboard does not trade.** It only reads market data and shows "
    "you what the strategy would suggest. You decide whether to act on it."
)
st.sidebar.markdown("---")
with st.sidebar.expander("How the bot picks LONG vs SHORT", expanded=True):
    st.markdown(
        "**The bot runs 4 strategies and picks the best signal.**\n\n"
        "- 🟢 **LONG** — uptrend confirmed (price rising). You profit if price goes up.\n"
        "- 🔴 **SHORT** — downtrend confirmed (price falling). You profit if price goes down.\n"
        "- ⚪ **NEUTRAL** — choppy or unclear. Skip.\n\n"
        "**Strategies:**\n"
        "- *Trend Following* — EMA/RSI/MACD/BB scoring\n"
        "- *Momentum Breakout* — price clearing recent highs with volume\n"
        "- *Mean Reversion* — counter-trend on extreme StochRSI/BB readings\n"
        "- *Volatility Breakout* — expanding volatility + volume surge\n\n"
        "**Signal Grading:** 🔥 A-grade = full size | ⚡ B-grade = reduced size | ❄️ C = skip\n\n"
        "The market *regime* (strong trend, ranging, etc.) guides which strategy is favored."
    )

with st.sidebar.expander("How the bot decides when to sell"):
    st.markdown(
        "Every tracked signal has dynamic exit triggers:\n\n"
        f"1. **Dynamic trailing stop** — ATR-based, regime-adjusted (tighter in trends, wider in volatility)\n"
        f"2. **Partial take-profit** — A-grade signals: 50% at {config.TP_FIRST_PCT*100:.0f}%, remaining 50% at {config.TP_SECOND_PCT*100:.0f}%\n"
        "3. **Momentum exhaustion** — exits early if momentum fades while profitable\n"
        "4. **Time exit** — closes if held > 48h with minimal profit\n"
        "5. **Signal reversal** — exits if next scan flips direction\n\n"
        "The background scanner checks these every 15 min and "
        "sends you a Telegram alert when a signal closes — that's your sell cue."
    )

with st.sidebar.expander("Why the suggestion is just a suggestion"):
    st.markdown(
        "- No bot — including this one — guarantees profit.\n"
        "- Treat the test like watching a sports match: see what would have happened.\n"
        "- Run it for **at least 2–4 weeks** before drawing conclusions.\n"
        "- A good strategy still has losing trades. A losing strategy still has wins."
    )


# ── Connect ──────────────────────────────────────────────────────────────────

exchange = get_exchange()
if exchange is None:
    st.error(
        "API keys missing. Set `BINANCE_API_KEY` and `BINANCE_API_SECRET` in `.env` "
        "(testnet keys recommended for first runs). Then refresh this page."
    )
    st.stop()

bal = get_balance(exchange)
if "error" in bal:
    st.error(f"Could not connect to Binance: {bal['error']}")
    st.stop()


# ── Header ───────────────────────────────────────────────────────────────────

c1, c2, c3, c4 = st.columns(4)
c1.metric("Account", "TESTNET" if config.TESTNET else "MAINNET")
c2.metric("Total balance", f"{bal['total']:.2f} USDT")
c3.metric("Free balance", f"{bal['free']:.2f} USDT")
c4.metric("In open positions", f"{bal['used']:.2f} USDT")


# ── Run scan + signal update ─────────────────────────────────────────────────

sigs, scanned_pairs, source_label = get_signals(exchange)

if "background" in source_label:
    st.info(f"📡 Showing data from **{source_label}**. The background scanner is alive and updating.", icon="🛰")
else:
    st.warning(
        "⚠️ No fresh background scan found. Doing a one-shot live scan now. "
        "For continuous 24/7 analysis, run the background scanner: `python run.py --signals-only`",
    )

# Update open recommendations against latest prices + current signals
prices = {s.symbol: s.price for s in sigs}
current_dirs = {s.symbol: s.direction for s in sigs}
closed = signal_tracker.update_open_against_prices(prices, current_dirs)
if closed:
    st.toast(f"Closed {len(closed)} recommendation(s) against new prices", icon="📉")


# ── Tabs ─────────────────────────────────────────────────────────────────────

tab_scan, tab_chart, tab_open, tab_history = st.tabs(
    ["📊 Scan results", "📈 Chart", "🟢 Open suggestions", "📜 History"]
)


# ── Scan tab ─────────────────────────────────────────────────────────────────

with tab_scan:
    if not sigs:
        st.warning(
            "No symbols passed the filters in this scan. This is normal in choppy "
            "markets. The bot is waiting for a strong, trending setup."
        )
    else:
        st.markdown(
            f"**Scanned {len(scanned_pairs)} pairs** — showing all signals (not just actionable). "
            f"Threshold for an actionable trade is `|score| ≥ {config.MIN_SCORE_THRESHOLD}`."
        )

        rows = []
        for s in sigs:
            lev = risk.calculate_leverage(s.atr_pct, bal["total"] or 100)
            margin, notional = _suggested_position_size(bal["total"], lev, s.atr_pct, s.price)
            conf = getattr(s, "confidence", "C")
            actionable = abs(s.score) >= config.MIN_SCORE_THRESHOLD and s.direction != "neutral" and conf != "C"
            conf_emoji = "🔥" if conf == "A" else "⚡" if conf == "B" else "❄️"
            rows.append({
                "Signal": _signal_emoji(s.direction),
                "Symbol": s.symbol,
                "Score": s.score,
                "Conf": f"{conf_emoji} {conf}",
                "Strategy": getattr(s, "strategy", "?"),
                "Regime": getattr(s, "regime", "?"),
                "Price": s.price,
                "ATR %": round(s.atr_pct * 100, 2),
                "Sugg. lev": f"{lev}x",
                "Sugg. margin (USDT)": margin if actionable else "—",
                "Notional (USDT)": notional if actionable else "—",
                "Actionable": "✅" if actionable else "—",
            })
        df_scan = pd.DataFrame(rows).sort_values("Score", key=lambda c: c.abs(), ascending=False)
        st.dataframe(df_scan, use_container_width=True, hide_index=True)

        st.markdown("### Track an actionable signal")
        actionable_sigs = [
            s for s in sigs
            if abs(s.score) >= config.MIN_SCORE_THRESHOLD
            and s.direction != "neutral"
            and getattr(s, "confidence", "C") != "C"
        ]
        if not actionable_sigs:
            st.info("Nothing actionable right now — that's OK. Refresh later.")
        else:
            options = {f"{_signal_emoji(s.direction)}  {s.symbol}  (score {s.score:+d}, {getattr(s, 'confidence', '?')})": s for s in actionable_sigs}
            label = st.selectbox("Pick a signal to track:", options=list(options.keys()))
            chosen = options[label]
            lev = risk.calculate_leverage(chosen.atr_pct, bal["total"] or 100)
            margin, notional = _suggested_position_size(bal["total"], lev, chosen.atr_pct, chosen.price)
            sl_dist = chosen.price * (config.TSL_CALLBACK_PCT / 100.0)
            tp_dist = chosen.price * config.TP_FIXED_PCT
            if chosen.direction == "long":
                sl, tp = chosen.price - sl_dist, chosen.price + tp_dist
            else:
                sl, tp = chosen.price + sl_dist, chosen.price - tp_dist
            conf = getattr(chosen, "confidence", "?")
            strat = getattr(chosen, "strategy", "?")
            reg = getattr(chosen, "regime", "?")

            st.write(
                f"**Suggestion:** {_signal_emoji(chosen.direction)} `{chosen.symbol}` "
                f"at **{chosen.price:.4f}** with **{lev}x** leverage.  \n"
                f"Grade: **{conf}** | Strategy: **{strat}** | Regime: **{reg}**  \n"
                f"Margin ~ **{margin} USDT** → notional ~ **{notional} USDT**.  \n"
                f"Stop-loss: **{sl:.4f}** ({config.TSL_CALLBACK_PCT}% trail).  \n"
                f"Take-profit: **{tp:.4f}** ({config.TP_FIXED_PCT*100:.1f}% target)."
            )
            disabled = signal_tracker.already_open(chosen.symbol)
            if disabled:
                st.caption("Already tracking an open recommendation for this symbol.")
            if st.button("Track this signal", disabled=disabled, type="primary"):
                signal_tracker.add(
                    symbol=chosen.symbol,
                    direction=chosen.direction,
                    entry=chosen.price,
                    stop_loss=sl,
                    take_profit=tp,
                    leverage=lev,
                    suggested_margin_usdt=margin,
                    score=chosen.score,
                )
                st.success("Tracked. Switch to the 'Open suggestions' tab to follow it.")
                st.rerun()


# ── Chart tab ────────────────────────────────────────────────────────────────

with tab_chart:
    sym_options = scanned_pairs or ["BTC/USDT:USDT", "ETH/USDT:USDT"]
    cols_top = st.columns([3, 1])
    with cols_top[0]:
        chart_sym = st.selectbox("Symbol", sym_options, key="chart_sym")
    with cols_top[1]:
        tf = st.selectbox("Timeframe", ["15m", "1h", "4h"], index=1, key="chart_tf")

    if chart_sym:
        try:
            df_c = fetch_candles(exchange, chart_sym, tf, limit=200)
            if df_c.empty:
                st.warning("No candle data returned.")
            else:
                st.plotly_chart(_build_chart(df_c, chart_sym, tf), use_container_width=True)
                latest = df_c.iloc[-1]
                m1, m2, m3, m4 = st.columns(4)
                m1.metric("Last price", f"{latest['close']:.4f}")
                m2.metric("RSI", f"{latest['rsi']:.1f}" if pd.notna(latest['rsi']) else "—")
                m3.metric("ADX", f"{latest['adx']:.1f}" if pd.notna(latest['adx']) else "—")
                m4.metric("ATR %", f"{(latest['atr_pct']*100):.2f}%" if pd.notna(latest['atr_pct']) else "—")

                this_sig = next((s for s in sigs if s.symbol == chart_sym), None)
                if this_sig:
                    with st.expander("Signal breakdown for this symbol", expanded=True):
                        st.write(f"**Direction:** {_signal_emoji(this_sig.direction)} (score {this_sig.score:+d})")
                        st.json(this_sig.details)
        except Exception as e:
            st.error(f"Chart load failed: {e}")


# ── Open suggestions tab ─────────────────────────────────────────────────────

with tab_open:
    open_recs = signal_tracker.list_open()
    if not open_recs:
        st.info("No open recommendations being tracked. Track one from the **Scan results** tab.")
    else:
        for rec in open_recs:
            sym = rec["symbol"]
            cur = prices.get(sym) or fetch_price(exchange, sym)
            entry = rec["entry"]
            lev = rec["leverage"]
            if rec["direction"] == "long":
                pnl_pct_unlev = (cur - entry) / entry * 100 if cur else 0
            else:
                pnl_pct_unlev = (entry - cur) / entry * 100 if cur else 0
            pnl_pct_lev = pnl_pct_unlev * lev

            with st.container(border=True):
                cols = st.columns([2, 1, 1, 1, 1, 1, 1])
                cols[0].markdown(
                    f"**{_signal_emoji(rec['direction'])}  {sym}**  "
                    f"(opened {rec['ts_opened']}, score {rec['score']:+d})"
                )
                cols[1].metric("Entry", f"{entry:.4f}")
                cols[2].metric("Now", f"{cur:.4f}" if cur else "—")
                cols[3].metric("Lev PnL %", f"{pnl_pct_lev:+.2f}%")
                cols[4].metric("Stop", f"{rec['stop_loss']:.4f}")
                cols[5].metric("Target", f"{rec['take_profit']:.4f}")
                if cols[6].button("Close manually", key=f"close_{rec['id']}"):
                    signal_tracker.close_manually(rec["id"], cur or entry, "manual")
                    st.rerun()


# ── History tab ──────────────────────────────────────────────────────────────

with tab_history:
    st.subheader("Closed recommendations — paper P&L")
    s = signal_tracker.stats()
    cols = st.columns(5)
    cols[0].metric("Total trades", s["total"])
    cols[1].metric("Wins", s["wins"])
    cols[2].metric("Losses", s["losses"])
    cols[3].metric("Win rate", f"{s['win_rate']:.1f}%")
    cols[4].metric("Avg P&L %", f"{s['avg_pnl_pct']:+.2f}%")

    closed = signal_tracker.list_closed()
    if not closed:
        st.info(
            "No closed recommendations yet. Track a few signals from the **Scan results** "
            "tab and let them play out. Once 5–10 signals close you'll get a real picture."
        )
    else:
        df_h = pd.DataFrame(closed)

        # Coerce timestamps + add a closing-date column for daily rollup
        df_h["ts_opened_dt"] = pd.to_datetime(df_h["ts_opened"], utc=True, errors="coerce")
        df_h["ts_closed_dt"] = pd.to_datetime(df_h["ts_closed"], utc=True, errors="coerce")
        df_h["close_date"] = df_h["ts_closed_dt"].dt.strftime("%Y-%m-%d")
        df_h["pnl_pct"] = pd.to_numeric(df_h["pnl_pct"], errors="coerce").fillna(0.0)
        df_h = df_h.sort_values("ts_closed_dt")

        # ── Equity curve (cumulative paper P&L %) ────────────────────────────
        st.markdown("### Equity curve (cumulative paper P&L %)")
        equity_df = df_h[["ts_closed_dt", "pnl_pct", "symbol", "direction"]].copy()
        equity_df["cumulative_pct"] = equity_df["pnl_pct"].cumsum()
        fig_eq = go.Figure()
        fig_eq.add_trace(go.Scatter(
            x=equity_df["ts_closed_dt"], y=equity_df["cumulative_pct"],
            mode="lines+markers",
            line=dict(color="#42a5f5", width=2),
            marker=dict(size=6),
            hovertemplate="%{x|%Y-%m-%d %H:%M}<br>Cumulative: %{y:+.2f}%%<extra></extra>",
            name="Cumulative %",
        ))
        fig_eq.add_hline(y=0, line=dict(color="rgba(150,150,150,0.4)", dash="dot"))
        fig_eq.update_layout(
            height=280, showlegend=False,
            margin=dict(l=10, r=10, t=10, b=10),
            yaxis_title="cumulative %", xaxis_title="",
        )
        st.plotly_chart(fig_eq, use_container_width=True)
        st.caption(
            "If the line trends upward over weeks, the strategy is paper-profitable. "
            "Flat or downward over 20+ trades = it's not working in current markets."
        )

        # ── Daily P&L breakdown ──────────────────────────────────────────────
        st.markdown("### Daily P&L breakdown")
        daily = df_h.groupby("close_date").agg(
            trades=("pnl_pct", "count"),
            wins=("pnl_pct", lambda x: int((x > 0).sum())),
            losses=("pnl_pct", lambda x: int((x <= 0).sum())),
            avg_pnl_pct=("pnl_pct", "mean"),
            sum_pnl_pct=("pnl_pct", "sum"),
            best_pct=("pnl_pct", "max"),
            worst_pct=("pnl_pct", "min"),
        ).reset_index().sort_values("close_date", ascending=False)

        c1, c2 = st.columns([1, 1])
        with c1:
            fig_daily = go.Figure()
            colors = ["#26a69a" if v >= 0 else "#ef5350" for v in daily["sum_pnl_pct"]]
            fig_daily.add_trace(go.Bar(
                x=daily["close_date"], y=daily["sum_pnl_pct"],
                marker_color=colors,
                text=[f"{v:+.1f}%" for v in daily["sum_pnl_pct"]],
                textposition="outside",
                hovertemplate="%{x}<br>Sum P&L: %{y:+.2f}%%<extra></extra>",
            ))
            fig_daily.update_layout(
                title="Daily summed P&L %",
                height=320, showlegend=False,
                margin=dict(l=10, r=10, t=40, b=10),
                yaxis_title="P&L %",
            )
            st.plotly_chart(fig_daily, use_container_width=True)

        with c2:
            display_daily = daily.copy()
            display_daily["sum_pnl_pct"] = display_daily["sum_pnl_pct"].map(lambda x: f"{x:+.2f}%")
            display_daily["avg_pnl_pct"] = display_daily["avg_pnl_pct"].map(lambda x: f"{x:+.2f}%")
            display_daily["best_pct"] = display_daily["best_pct"].map(lambda x: f"{x:+.2f}%")
            display_daily["worst_pct"] = display_daily["worst_pct"].map(lambda x: f"{x:+.2f}%")
            display_daily.columns = ["Date", "Trades", "Wins", "Losses",
                                     "Avg %", "Sum %", "Best %", "Worst %"]
            st.dataframe(display_daily, use_container_width=True, hide_index=True, height=320)

        # ── Full trade list ──────────────────────────────────────────────────
        st.markdown("### All closed trades")
        cols_to_show = [
            "ts_opened", "ts_closed", "symbol", "direction", "leverage",
            "entry", "exit_price", "pnl_pct", "exit_reason", "score",
        ]
        show = df_h[[c for c in cols_to_show if c in df_h.columns]].iloc[::-1]
        st.dataframe(show, use_container_width=True, hide_index=True)


st.markdown("---")
st.caption(
    f"Last refresh: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')} UTC. "
    "Data is cached for 15 minutes (scan) and 5 minutes (prices). Click 'Refresh now' "
    "in the sidebar to force a fresh pull."
)
