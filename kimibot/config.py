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

# ── Hybrid mode ──────────────────────────────────────────────────────────────
HYBRID_TOP_N = 20                   # scan the top N pairs by 24h volume
HYBRID_POLL_SECONDS = 15            # how often to poll positions when active
HYBRID_SELL_GRACE_SECONDS = 60      # seconds after a SELL alert before auto-close
HYBRID_ENTRY_TIMEOUT_SECONDS = 600  # cancel a BUY signal if unfilled within this
IST_OFFSET_MINUTES = 330            # IST = UTC+5:30

# ═══════════════════════════════════════════════════════════════════════════════
#  NEW CONSTANTS — Regime-aware trading system
# ═══════════════════════════════════════════════════════════════════════════════

# ── Regime-aware leverage ────────────────────────────────────────────────────
LEVERAGE_BY_REGIME = {
    "strong_trend": 5,
    "momentum": 5,
    "weak_trend": 3,
    "ranging": 2,
    "volatile_breakout": 3,
}

# ── Confidence-based position sizing ─────────────────────────────────────────
POSITION_MARGIN_PCT_A = 0.25   # 25% of wallet for A-grade signals
POSITION_MARGIN_PCT_B = 0.15   # 15% of wallet for B-grade signals

# ── Kelly criterion sizing ───────────────────────────────────────────────────
KELLY_FRACTION = 0.25          # quarter-Kelly for safety
DEFAULT_WIN_RATE = 0.45        # conservative default
DEFAULT_AVG_WIN_PCT = 0.04     # 4% average win
DEFAULT_AVG_LOSS_PCT = 0.02    # 2% average loss

# ── Streak protection ────────────────────────────────────────────────────────
MAX_CONSECUTIVE_LOSSES = 3
SIZE_REDUCTION_AFTER_STREAK = 0.5  # halve size after streak

# ── Dynamic trailing stop ────────────────────────────────────────────────────
TSL_ATR_MULTIPLIER = 2.0       # ATR-based trailing stop multiplier
TSL_MIN_PCT = 0.8              # never tighter than 0.8%
TSL_MAX_PCT = 4.0              # never wider than 4%
TSL_REGIME_MULT = {            # regime-specific multipliers
    "strong_trend": 0.8,
    "momentum": 0.9,
    "volatile_breakout": 1.3,
    "ranging": 1.0,
    "weak_trend": 1.0,
}

# ── Partial take-profits ─────────────────────────────────────────────────────
TP_SCALE_OUT = True
TP_FIRST_PCT = 0.04            # first 50% at 4%
TP_SECOND_PCT = 0.08           # remaining 50% at 8% or trail

# ── Time-based exit ──────────────────────────────────────────────────────────
MAX_HOLD_BARS = 48             # 48 hours max (in 1h bars)
TIME_EXIT_MIN_PROFIT = 0.005   # exit if held > max and P&L < 0.5%

# ── Momentum exhaustion ──────────────────────────────────────────────────────
ENABLE_EXHAUSTION_EXIT = True
EXHAUSTION_MIN_PROFIT = 0.005  # only exit if profitable

# ═══════════════════════════════════════════════════════════════════════════════
#  SCALPING MODE CONSTANTS (v3 — high-frequency scalping)
# ═══════════════════════════════════════════════════════════════════════════════

# Enable scalping mode in the bot
SCALPING_MODE = True          # Set to False to use original swing-trading mode

# ── Scalping leverage ────────────────────────────────────────────────────────
# WARNING: 50-100x leverage is extremely dangerous. A 1% move against you at 100x
# = 100% loss (liquidation). The bot uses tight stops (0.1-0.3%) to manage this.
MAX_LEVERAGE_SCALP = 100       # cap (100x for BTC/ETH, 50x for others)
DEFAULT_LEVERAGE_SCALP = 50    # default if not specified

# ── Scalping risk ────────────────────────────────────────────────────────────
# These scale AUTOMATICALLY with your wallet size. The bot uses the MINIMUM of:
#   1) The fixed dollar amount below
#   2) 8% of your wallet balance (so a $10 wallet risks $0.80, a $500 wallet risks $3)
#   3) After 3 losses in a row: halve the above
RISK_PER_TRADE_USD = 2.0       # base risk per trade (scales down for small wallets)
MAX_DAILY_LOSS_USD = 10.0      # stop trading after $10 daily loss (scales with wallet)
MAX_TRADES_PER_DAY = 10        # max 10 scalp trades per day
MAX_CONSECUTIVE_LOSSES_SCALP = 3  # halve risk after 3 losses

# ── Scalping exit parameters ─────────────────────────────────────────────────
SCALP_STOP_PCT = 0.002         # 0.2% stop from entry (adjustable)
SCALP_TARGET_PCT = 0.006       # 0.6% target from entry (3:1 R:R)
SCALP_MAX_HOLD_SECONDS = 300   # 5 minutes max hold time
SCALP_RR_MIN = 2.0             # minimum risk:reward ratio to take a trade

# ── Scalping scanner ─────────────────────────────────────────────────────────
# Scans the TOP N most liquid USDT-M perpetuals by 24h volume.
# NOT a fixed list — dynamically picks the hottest coins every scan.
SCALP_TOP_N = 15               # scan top 15 by volume (was fixed 6 symbols)
SCALP_SCAN_INTERVAL_SECONDS = 15  # how often to scan for new setups
SCALP_TICK_INTERVAL_SECONDS = 5   # how often to check open positions

# ── Scalping fees ────────────────────────────────────────────────────────────
# Binance futures taker fee: 0.04% per side. At 50x leverage, 0.08% roundtrip
# on notional = 4% of margin. This is SIGNIFICANT at high leverage.
SCALP_TAKER_FEE = 0.0004
SCALP_SLIPPAGE = 0.0003        # 0.03% slippage estimate for market orders

# ── Scalping volume filter ───────────────────────────────────────────────────
SCALP_MIN_VOLUME_24H = 50_000_000  # $50M minimum 24h volume
SCALP_VOL_SURGE_MULT = 2.0         # need 2x average volume for entry
