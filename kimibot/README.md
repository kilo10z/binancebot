# Binance Futures Trading Bot — v2 (Enhanced)

Autonomous USDT-M futures bot with **regime-aware multi-strategy signals**, **Kelly-inspired position sizing**, and **dynamic exits**. Built to run on **testnet first**.

> **Three modes available:**
> - **Signal dashboard** (`streamlit run app.py`) — local website showing signals + charts, no execution. **Recommended for first-time testing.** See `WEBSITE.md`.
> - **Autonomous bot** (`python run.py`) — fully automated, executes trades.
> - **Hybrid mode** (`python run.py --hybrid`) — bot sends BUY signals you place manually, auto-manages exits.
>
> If you're just starting, use the dashboard mode for 2-4 weeks before considering the autonomous bot.

## What's new in v2

The original v1 bot used a single trend-following strategy and produced ~+2%/year. v2 is a complete overhaul targeting **15-20%+ annual returns** through:

| Enhancement | v1 | v2 |
|---|---|---|
| **Strategies** | 1 (trend-following) | 4 (trend + momentum breakout + mean-reversion + volatility breakout) |
| **Strategy selection** | Fixed | Regime-aware — market regime picks the best strategy |
| **Signal confidence** | Pass/fail (score >= 4) | Graded A/B/C — A gets full size, B gets reduced, C skipped |
| **Position sizing** | Risk-based only | Risk + Kelly criterion + confidence-based margin + streak protection |
| **Leverage** | Tiered by wallet | Regime-aware (5x in strong trends, 2x in chop) |
| **Take-profit** | Single fixed 4% | Partial scale-out: 50% at 4%, 50% at 8% (A-grade only) |
| **Trailing stop** | Fixed 1.5% | Dynamic — ATR-based, regime-adjusted |
| **Early exits** | None | Momentum exhaustion detection + time-based exit |
| **Backtest** | All symbols independently | Single-position mode (matches live bot behavior) |
| **Scanner** | Volume + ADX only | Volume + ADX + regime boosting (prioritizes trending pairs) |

## How it decides to trade (v2)

Every 15 minutes:

1. **Scans** top 30 USDT-M perpetual pairs by 24h volume, filtered by ADX + regime
2. **Detects market regime** for each pair: strong_trend, momentum, ranging, volatile_breakout, or weak_trend
3. **Runs 4 strategies** on each pair:
   - **Trend Following** — enhanced EMA/RSI/MACD/BB scoring with volume confirmation
   - **Momentum Breakout** — price clearing 20-bar highs with volume surge
   - **Mean Reversion** — counter-trend on extreme StochRSI/Bollinger readings
   - **Volatility Breakout** — ATR expansion + volume surge directional moves
4. **Selects best signal** — regime-matching A-grade signals get priority
5. **Sizes the position** using three-bar minimum: risk-based, Kelly criterion, and confidence-based margin
6. **Applies streak protection** — halves position size after 3 consecutive losses
7. **Opens market entry** with dynamic trailing stop + partial take-profits (A-grade)
8. **Monitors** for momentum exhaustion and time-based exits on every heartbeat

## Quick Start (testnet)

### 1. Get testnet API keys

1. Go to https://testnet.binancefuture.com
2. Sign in with GitHub
3. Create an API key at the bottom of the page
4. You start with 15,000 fake USDT

### 2. Put your keys in `.env`

```
BINANCE_API_KEY=your_testnet_key_here
BINANCE_API_SECRET=your_testnet_secret_here
TESTNET=true
```

### 3. Run it

```bash
python run.py            # fully autonomous mode
python run.py --once     # single cycle then exit
python run.py --status   # show wallet and open positions
python run.py --hybrid   # semi-auto: bot analyzes, you enter, bot manages exits
python run.py --signals-only   # alerts only, no trades

# Backtesting
python backtest.py --top-n 20 --months 12 --single-position   # simulates live bot behavior
python backtest.py --symbols BTC/USDT:USDT --months 6 --sweep --variant momentum  # parameter sweep
```

### 4. Switching to mainnet (only after weeks of successful testnet)

1. Create a mainnet API key at https://www.binance.com/en/my/settings/api-management
2. Restrict to: **Futures = YES**, **Withdrawals = NO**, **IP-restrict**
3. Set `TESTNET=false` in `.env`
4. Fund your futures wallet
5. Run `python run.py --status` first, then `python run.py`

## Safety rails (all preserved from v1)

| Rail | Default | What it does |
|---|---|---|
| Risk per trade | 2% of wallet | Hard cap on loss if stop-loss hits |
| Leverage | 2x-5x (regime-aware) | Higher in trends, lower in chop |
| Stop-loss | Dynamic trailing (ATR-based) | Regime-adjusted, 0.8%-4% range |
| Take-profit | Partial: 4% + 8% | Scale out: 50% at 4%, 50% at 8% |
| Max concurrent positions | 1 | Capital concentrated on best signal |
| Max drawdown (from peak) | 15% | Halts cycle if wallet down 15% |
| Daily loss limit | 5% | Halts for the day after 5% loss |
| Streak protection | Halve after 3 losses | Reduces size during drawdowns |
| Profit skim | 50% of profit when +20% | Auto-transfers to spot wallet |

## What to watch on testnet

Run it for 2+ weeks and look at:
- Did it actually place trades, or did it skip everything?
- **Which strategies are firing?** Check `strategy_performance.json`
- Win rate across 20+ trades per strategy
- Is profit > fees + funding?
- Does regime detection match market conditions?

If net P&L is negative after a month, adjust `MIN_SCORE_THRESHOLD` (raise for fewer trades), or run the parameter sweep to find better TP/SL levels.

## Backtesting — the honest way

The original backtest traded all symbols simultaneously with separate capital pools. That's NOT what the live bot does. Use the new single-position mode:

```bash
# This simulates what the bot ACTUALLY does: concentrate capital on the #1 signal
python backtest.py --top-n 20 --months 12 --single-position --start-balance 1000

# With partial take-profits
python backtest.py --top-n 20 --months 12 --single-position --partial-tp --tp-first 0.04 --tp-second 0.08

# Parameter sweep for best momentum settings
python backtest.py --months 6 --sweep --variant momentum
```

## Key files

| File | Purpose |
|---|---|
| `regime.py` | NEW — Market regime detection (strong_trend, momentum, ranging, etc.) |
| `signals.py` | REWRITTEN — Multi-strategy engine with confidence grading |
| `indicators.py` | ENHANCED — 15 new indicators + 3 strategy helpers |
| `risk.py` | ENHANCED — Kelly sizing, regime leverage, streak protection |
| `trader.py` | ENHANCED — Partial TP, exhaustion exit, time exit |
| `scanner.py` | ENHANCED — Regime-aware pair filtering |
| `bot.py` | ENHANCED — Full v2 integration, per-strategy tracking |
| `backtest.py` | ENHANCED — Single-position capital concentration mode |

## Disclaimer

This software is educational. No trading bot guarantees profit. The author and contributors accept zero liability for trading outcomes. Do not trade money you cannot afford to lose entirely.
