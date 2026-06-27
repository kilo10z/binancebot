# Signal Dashboard (no-trade web mode)

A local website that shows you what the bot's strategy *would* trade — without actually placing orders. Best way to evaluate the bot before trusting it with real money.

You open it in your browser, see scan results with charts and signal scores, and decide whether to manually execute on Binance. The dashboard tracks every signal you "follow" and tells you when its exit conditions hit, so you can see win-rate stats over time.

## How analysis happens 24/7 (important)

A web page only computes when somebody loads it. By itself, the Streamlit app does not analyze markets while you're not looking — that's how every web app on Earth works.

To get **continuous, 24/7 analysis** with alerts to your phone, you run **two processes** side by side:

```
┌─────────────────────────────────────────────────────────┐
│   1. Background scanner   (runs forever)                │
│      python run.py --signals-only                       │
│                                                         │
│      Scans every 15 min, alerts you on Telegram,        │
│      writes latest_scan.json + actionable_signals.csv.  │
│      NEVER places trades.                               │
│                                                         │
│   2. Web dashboard   (run when you want to look)        │
│      streamlit run app.py                               │
│                                                         │
│      Reads the files written by the background scanner  │
│      and shows them with interactive charts.            │
└─────────────────────────────────────────────────────────┘
```

The dashboard automatically prefers the background scanner's most recent output (within 30 minutes) over running its own scan. So **you get the same signals on Telegram and on the website**, computed once.

If only the dashboard is running and there's no background scanner, the dashboard just runs a fresh scan when you load it. That works, but stops the moment you close the browser.

> **GitHub Pages doesn't work for this.** GitHub Pages serves static files only — no Python, no Binance API. You need a small always-on machine (cloud VM, Pi). See `HOSTING.md`.

## What it shows

- **📊 Scan results** — top 5 strongly-trending pairs with signal direction, score, suggested leverage, suggested margin, suggested notional. Click a row to track it.
- **📈 Chart** — interactive candlestick with EMA(9/21/50), Bollinger Bands, RSI subplot, MACD subplot. Per-symbol indicator score breakdown.
- **🟢 Open suggestions** — every signal you chose to follow, with live price, leveraged P&L %, distance to stop / target. One-click manual close.
- **📜 History** — closed paper trades with hypothetical P&L %, win rate, average return, exit reasons.

## Why this is the safer way to test the strategy

- Use a **read-only** Binance API key (no trading permission). Even a leaked key cannot move your money.
- No 24/7 hosting required. Open the app when you want to check; it pulls fresh data on demand.
- You stay in control of every entry. No autonomous execution.
- If the strategy doesn't have edge, the History tab will show that within 2–4 weeks. No real money lost figuring it out.

## Setup (5 minutes)

### 1. Get a Binance testnet API key

Go to https://testnet.binancefuture.com → log in with GitHub → scroll to the API section at the bottom → create a key. You start with 15,000 fake USDT.

### 2. Put the keys in `.env`

```
BINANCE_API_KEY=your_testnet_key
BINANCE_API_SECRET=your_testnet_secret
TESTNET=true
```

### 3. Install the web dependencies (one-time)

```bash
cd ~/Desktop/binance-futures-bot
source venv/bin/activate
pip install streamlit plotly
```

### 4. Launch the dashboard

```bash
streamlit run app.py
```

Your browser opens automatically to `http://localhost:8501`. Leave the terminal open (closing it stops the server).

## Recommended testing protocol

1. **Run the dashboard daily for at least 2 weeks**, ideally 4. Glance at it once or twice a day.
2. **Track every actionable signal it surfaces** by clicking "Track this signal". Don't cherry-pick — that creates survivor bias and inflates your sense of the strategy.
3. **Don't manually execute anything on real Binance during the test.** This is purely paper observation.
4. After 2–4 weeks, look at the History tab:
   - **Win rate < 45%** with average win not significantly larger than average loss → strategy doesn't work right now. **Do not move to mainnet.**
   - **Win rate 45–55% with positive average P&L** → strategy is roughly break-even after fees. Borderline. Probably not worth real money.
   - **Win rate > 55% with positive average P&L across 20+ trades and varied market conditions** → it has some edge. *Then* you might consider a small live test.

These thresholds are realistic, not optimistic. Most retail strategies, including ones built by professionals, fall in the first or second bucket. That's why testing matters.

## Mainnet (only later, only if results justify it)

If — and only if — testnet results clear the bar above:

1. Create a mainnet Binance API key with **Enable Futures = Read-only** (you don't need trading permission for the dashboard).
2. Edit `.env`: paste mainnet keys, set `TESTNET=false`.
3. Restart the app.
4. The dashboard now shows live mainnet data and your real balance, but still doesn't trade.
5. To actually take a position, you'd execute it manually on Binance.com using the dashboard's suggestion as a guide.

## Important things to know

- **The dashboard is read-only by design.** It calls `fetch_balance`, `fetch_ohlcv`, `fetch_funding_rate`, etc. It does not call any order-placing endpoint. You can grep `app.py` for `create_order` and confirm — it's not there.
- **Cached data refreshes automatically** every 15 minutes (scans) and 5 minutes (prices). Click "Refresh now" in the sidebar to force a fresh pull immediately.
- **Hypothetical P&L is leveraged**. A "+4%" trade row at 5x leverage means the underlying coin moved +0.8%, the leveraged P&L is +4%. This matches what you'd actually see on Binance.
- **Tracked recommendations live in `signal_recommendations.json`** in the project folder. Delete that file to start fresh.
- **Closing the terminal stops the server.** If you want it persistent, look at `HOSTING.md` for the Oracle/Pi setup — same applies, just run `streamlit run app.py --server.address 0.0.0.0` and access it via `http://<vm-ip>:8501`.

## Frequently asked questions

### Does the bot only trade in long (rising) markets?

**No.** The bot trades both directions:

- 🟢 **LONG** — when EMAs, MACD, RSI, and the 4h trend all confirm an uptrend. You profit if price rises.
- 🔴 **SHORT** — when those same indicators confirm a downtrend. You profit if price falls.
- ⚪ **NEUTRAL** — when the indicators disagree or the market is choppy. Bot skips it.

A falling Bitcoin market is just as tradable as a rising one. What the bot avoids is **sideways/choppy markets** (the ADX filter forces it to wait for a real trend). That's intentional — most retail losses happen in choppy markets where neither direction has edge.

### How does the bot tell me when to sell?

Every signal you track has three exit triggers, all checked every 15 minutes by the background scanner:

1. **Trailing stop (1.5%)** — if price reverses 1.5% from its best point since entry, exit. Locks in profit on a winning trade and limits loss on a losing one.
2. **Take profit (4%)** — close at the +4% leveraged target.
3. **Signal reversal** — if a long signal flips to short on the next scan (or vice versa), exit immediately.

When any of these trigger, you get a **Telegram alert** that says "EXIT — LONG BTC, reason: take_profit, paper P&L: +4.0%". That's your "now sell" cue. You'd execute the sell on Binance at that moment.

The signal also closes in the dashboard automatically — you'll see it move from the **Open suggestions** tab to the **History** tab.

### What if I can't act on every signal? I don't have time / money for all of them.

That's normal. **Only click "Track this signal" on the ones you actually plan to act on.** Untracked signals don't appear anywhere — they're just informational alerts you ignored. The dashboard then reflects only the trades you committed to.

If you want a record of *every* signal the bot generated (whether you tracked it or not), look at:
- `actionable_signals.csv` — written by the background scanner
- `latest_scan.json` — the most recent full scan

### What's the difference between paper P&L and real P&L?

- **Paper P&L** (what the dashboard shows by default) = "if you had taken this signal and held until the bot's exit triggered, this is what you would have made or lost."
- **Real P&L** = what actually happened in your Binance account. The dashboard does not show this directly because it doesn't know which signals you executed for real on Binance.

If you also flip the autonomous mode on (`python run.py` without `--signals-only`), then `trades.csv` and `snapshots.csv` track real P&L from the bot's actual orders. For now in pure-signal mode, treat the dashboard's history as paper performance.

### What does the equity curve in the History tab tell me?

It plots **cumulative paper P&L %** across all closed signals over time. It's the single most important chart for evaluating whether the strategy works:

- **Trends upward steadily over weeks** → strategy is paper-profitable, has some edge
- **Flat / oscillating around zero** → break-even, will lose money in real trading after fees
- **Trends downward** → strategy is losing, do not move to mainnet

Look at it after at least 20 closed trades. Fewer than that and you're reading noise.

### Why does the dashboard sometimes say "data from background scanner" and sometimes "live"?

If your background scanner (`python run.py --signals-only`) is running, the dashboard reuses its most recent scan output (`latest_scan.json`). If the scanner isn't running or its output is older than 30 minutes, the dashboard falls back to running its own scan when you open the page.

You can run either or both. For continuous Telegram alerts you need the scanner. For looking at charts you only need the dashboard.

---

## Troubleshooting

- **"API keys missing" on the page** — check `.env` exists and has the right vars.
- **"Could not connect to Binance"** — usually wrong key/secret pair, or you used mainnet keys with `TESTNET=true`. Testnet and mainnet keys are completely separate.
- **Page shows "No symbols passed the filters"** — this is normal in choppy markets where no coin is trending strongly with healthy microstructure. Wait a few hours.
- **Charts look empty** — the symbol may not have enough candle history. Pick a more popular symbol from the dropdown.
- **Streamlit fails to start** — make sure you ran `pip install streamlit plotly` inside the same venv you're using.
