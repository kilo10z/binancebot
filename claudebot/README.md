# Binance Futures Autonomous Trading Bot

Autonomous USDT-M futures bot that picks coins, sets leverage, chooses long/short, and manages risk on its own. Built to run on **testnet first** so you can see how it behaves before risking real money.

> **Two modes available:**
> - **Signal dashboard** (`streamlit run app.py`) — local website showing signals + charts, no execution. **Recommended for first-time testing.** See `WEBSITE.md`.
> - **Autonomous bot** (`python run.py`) — fully automated, executes trades. The rest of this README covers this mode.
>
> If you're just starting, use the dashboard mode for 2–4 weeks before considering the autonomous bot. It's safer, simpler, and a better way to learn what the strategy actually does.

## Honest expectations before you start

- No trading bot guarantees profit. This one doesn't either.
- Most retail leveraged futures traders **lose money**. That's the base rate.
- Run this on **testnet for at least 2–4 weeks** before even thinking about mainnet.
- If you go to mainnet, only risk money you can afford to lose completely.
- $10 is below Binance's comfortable minimum. Realistic minimum for this bot on mainnet is ~$100–$200.

If those things are OK with you, continue.

## Quick Start (testnet)

### 1. Get testnet API keys

1. Go to https://testnet.binancefuture.com
2. Sign in with GitHub (that's how Binance testnet auth works)
3. Scroll down to the API key section at the bottom of the page and create a key
4. You start with 15,000 fake USDT automatically — great for testing

**Testnet keys are separate from mainnet keys. They don't work on the real exchange.**

### 2. Put your keys in `.env`

Edit `.env` in this folder and paste your testnet API key / secret:

```
BINANCE_API_KEY=your_testnet_key_here
BINANCE_API_SECRET=your_testnet_secret_here
TESTNET=true
```

Never share this file or paste these values into chats or websites.

### 3. Run it

```bash
cd ~/Desktop/binance-futures-bot
source venv/bin/activate
python run.py            # runs forever, one cycle every 15 min
python run.py --once     # run a single cycle, then exit (good for first test)
python run.py --status   # show wallet and open positions
python run.py --close-all   # panic button: close every open position
```

The first recommended command is `python run.py --status` to confirm the API keys work and show your testnet balance.

### 4. Switching to mainnet (only after weeks of successful testnet)

1. Create a mainnet API key at https://www.binance.com/en/my/settings/api-management
2. Restrict it to: **Enable Futures = YES**, **Enable Withdrawals = NO**, **IP-restrict it to your own IP**
3. Paste the mainnet key/secret into `.env`
4. Set `TESTNET=false`
5. Fund your Binance Futures wallet with an amount you can afford to lose entirely
6. Run `python run.py --status` first to verify, then `python run.py`

## How it decides to trade

Every 15 minutes:

1. **Scans** the top 20 USDT-margined perpetual pairs by 24h volume
2. For each, pulls 1h and 4h candles and runs a multi-indicator score:
   - 4h EMA50 slope → trend direction (±1)
   - 1h EMA 9/21 crossover (±2)
   - RSI (±1 or ±2 depending on extremity)
   - MACD histogram cross (±2)
   - Bollinger Band position (±1)
   - Volume-spike confirmation (±1)
3. If |score| ≥ 4, it's a candidate. Positive = long, negative = short.
4. Calculates leverage inversely to ATR% (more volatile = lower leverage, capped at 5x)
5. Position sized so a stop-loss hit = 2% of total wallet loss
6. Opens market entry, then places `STOP_MARKET` and `TAKE_PROFIT_MARKET` orders
7. Skips pair if minimum notional can't be met (logs clearly when this happens)

## Safety rails

| Rail | Default | What it does |
|---|---|---|
| Risk per trade | 2% of wallet | Hard cap on loss if stop-loss hits |
| Leverage | 2x–5x | Never exceeds 5x, adjusted by volatility |
| Stop-loss | 1.5× ATR | Every position gets one |
| Take-profit | 2.5× ATR | ~1:1.67 risk/reward |
| Max concurrent positions | 1 | Keeps things simple on a small wallet |
| Max drawdown (from peak) | 15% | Halts cycle if wallet down 15% from peak |
| Daily loss limit | 5% | Halts for the day after 5% loss since UTC midnight |
| Profit skim | 50% of profit when +20% | Auto-transfers to spot wallet (mainnet only; testnet doesn't support transfer) |

Raise `MAX_OPEN_POSITIONS` in `config.py` only after your wallet is comfortably past $100.

## What to watch on testnet

Run it for 2+ weeks and look at:
- Did it actually place trades, or did it skip everything? (check logs)
- Win rate across 20+ trades (not 2 or 3 — that's noise)
- Is profit > fees + funding? This is not automatic.
- Does it behave in both trending and choppy markets?

If net P&L is negative after a month of testnet, **don't take it to mainnet.** Adjust `MIN_SCORE_THRESHOLD` (higher = fewer, stricter trades), `TP_ATR_MULTIPLIER`, or the strategy itself.

## Disclaimer

This software is educational. It makes real or simulated trading decisions you are fully responsible for. Losses are possible, likely, and in many cases inevitable. The author and the AI that generated this code accept zero liability for trading outcomes. Do not trade money you cannot afford to lose.
