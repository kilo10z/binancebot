import os
from dotenv import load_dotenv

load_dotenv()

# ── API ──────────────────────────────────────────────────────────────────────
API_KEY = os.getenv("BINANCE_API_KEY", "")
API_SECRET = os.getenv("BINANCE_API_SECRET", "")
TESTNET = os.getenv("TESTNET", "true").lower() == "true"

# ── Trading Limits ───────────────────────────────────────────────────────────
MAX_OPEN_POSITIONS = 1         # keep low for small wallets; raise once funded
RISK_PER_TRADE = 0.02          # risk 2% of futures wallet per trade (ATR-sized)
POSITION_MARGIN_PCT = 0.10     # fallback: 10% of wallet as margin if LEVERAGE_MODE=tiered
MIN_SCORE_THRESHOLD = 4        # minimum signal score to enter a trade

# ── Leverage ─────────────────────────────────────────────────────────────────
# "atr"    = inversely proportional to volatility (min 2x, max below)
# "tiered" = fixed tiers by wallet size (capped at 5x for safety)
LEVERAGE_MODE = "tiered"
MIN_LEVERAGE = 2
MAX_LEVERAGE = 5               # hard cap — higher = gambling, not trading

# Tier thresholds and leverages (only used when LEVERAGE_MODE="tiered")
# Tightened from the "10x for small wallets" suggestion because 10x on tight
# stops + normal market noise = liquidation. 5x is aggressive enough.
LEVERAGE_TIERS = [
    (50, 5),      # wallet <  $50   → 5x
    (200, 4),     # wallet <  $200  → 4x
    (float("inf"), 3),  # wallet >= $200  → 3x
]

# ── Exit Strategy ────────────────────────────────────────────────────────────
# "trailing" uses Binance's native TRAILING_STOP_MARKET (callback rate %)
# "atr"      uses a static STOP_MARKET at entry ± SL_ATR_MULTIPLIER × ATR
SL_MODE = "trailing"
TSL_CALLBACK_PCT = 1.5         # 1.5% trailing stop
SL_ATR_MULTIPLIER = 1.5        # used only when SL_MODE="atr"

# "fixed" uses a hard TP at entry ± TP_FIXED_PCT
# "atr"   uses entry ± TP_ATR_MULTIPLIER × ATR
TP_MODE = "fixed"
TP_FIXED_PCT = 0.04            # 4% hard take-profit
TP_ATR_MULTIPLIER = 2.5        # used only when TP_MODE="atr"

# ── Profit Protection ────────────────────────────────────────────────────────
PROFIT_TRANSFER_THRESHOLD = 0.15   # 15% profit triggers a transfer
PROFIT_TRANSFER_PERCENT = 0.05     # move 5% of total wallet to spot
MIN_TRADING_BALANCE_USDT = 5.0     # stop trading below this

# ── Scanner ──────────────────────────────────────────────────────────────────
TOP_PAIRS_COUNT = 5             # top 5 after ADX filter
TOP_PAIRS_PREFILTER = 30        # consider top 30 by volume before ADX screen
MIN_24H_VOLUME_USDT = 1_000_000
MIN_ADX = 25                    # only trade pairs with strong trend

# ── Quality filters ──────────────────────────────────────────────────────────
# These filters cut out the most common sources of "lottery ticket" trades.
# Set any threshold to 0 to disable that filter.

MIN_MARKET_CAP_USD = 500_000_000  # $500M — filters out micro-cap pump targets
MIN_LISTING_DAYS = 90              # skip coins listed < 90 days on Binance

MAX_FUNDING_RATE = 0.0005          # |rate| > 0.05% per 8h = overcrowded, skip
FUNDING_BIAS_THRESHOLD = 0.0003    # above this we add a directional nudge

OI_TREND_LOOKBACK = 6              # compare latest OI vs 6 candles ago
OI_TREND_MIN_CHANGE = 0.03         # 3% change counts as "trending"
REQUIRE_OI_CONFIRMATION = True     # long needs OI rising; short needs OI rising or flat

# ── Analysis ─────────────────────────────────────────────────────────────────
ANALYSIS_TIMEFRAME = "1h"
TREND_TIMEFRAME = "4h"
MTF_TIMEFRAME = "15m"           # multi-timeframe alignment filter
CANDLE_LIMIT = 250              # enough for EMA200 on 15m

# ── Risk ─────────────────────────────────────────────────────────────────────
MAX_DRAWDOWN_PERCENT = 0.15     # pause trading after 15% drawdown from peak
DAILY_LOSS_LIMIT = 0.05         # halt for the day after 5% loss since UTC midnight
LIQUIDATION_DANGER_PCT = 0.05   # if liq price within 5% of mark → emergency close

# ── Bot Loop ─────────────────────────────────────────────────────────────────
SCAN_INTERVAL_SECONDS = 60 * 15     # run full scan every 15 minutes
HEARTBEAT_SECONDS = 60 * 10         # log "alive" every 10 minutes

# ── Hybrid mode ────────────────────────────────────────────────────────────────
# Hybrid = bot sends BUY signals (you place them manually) but manages exits
# automatically on the exchange. One position at a time. On a "time to sell"
# signal the bot alerts you and, if you don't act within the grace window,
# closes the position for you.
HYBRID_TOP_N = 20                   # scan the top N pairs by 24h volume
HYBRID_POLL_SECONDS = 15            # how often to poll positions when active
HYBRID_SELL_GRACE_SECONDS = 60      # seconds after a SELL alert before auto-close
HYBRID_ENTRY_TIMEOUT_SECONDS = 600  # cancel a BUY signal if unfilled within this
IST_OFFSET_MINUTES = 330            # IST = UTC+5:30 — used for the daily P&L clock
