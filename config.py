import os
from dotenv import load_dotenv

load_dotenv()

# ================== MT5 CREDENTIALS ==================
MT5_LOGIN    = int(os.getenv("MT5_LOGIN"))
MT5_PASSWORD = os.getenv("MT5_PASSWORD")
MT5_SERVER   = os.getenv("MT5_SERVER")

# ================== TRADING PAIRS ==================
# 7 majors + 3 liquid minors — no gold, no exotic pairs
SYMBOLS = [
    # Majors
    "EURUSD@", "GBPUSD@", "USDJPY@", "USDCHF@",
    "AUDUSD@", "USDCAD@", "NZDUSD@",
    # Minors
    "EURGBP@", "EURJPY@", "GBPJPY@",
]

# ================== TIMEFRAMES ==================
# M30 = entry trigger   (pattern + indicator confirmation on half-hour candles)
# H1  = intermediate trend filter
# H4  = swing bias      (primary directional timeframe)
# D1  = macro direction (daily trend — highest weight)
TIMEFRAME_ENTRY  = "M30"
TIMEFRAME_TREND  = "H1"
TIMEFRAME_SWING  = "H4"
TIMEFRAME_MACRO  = "D1"

# ================== LOT & RISK ==================
LOT_SIZE        = 0.02      # Hard fallback if dynamic sizing fails
MAX_OPEN_TRADES = 7         # Max concurrent positions across all pairs

# ── Capital-adaptive daily loss limit ────────────────────────────────────────
# Smaller accounts can absorb a higher % drawdown before halting.
# Larger accounts need tighter protection to preserve compounded gains.
# get_daily_loss_pct() in bot.py reads these tiers at runtime.
DAILY_LOSS_TIERS = [
    # (max_balance_threshold, max_daily_loss_pct)
    (500,         10.0),   # ≤ $500     → 5%  (growth phase; can absorb bigger swings)
    (2_000,       4.0),   # $500–2k    → 4%
    (10_000,      3.0),   # $2k–10k    → 3%
    (50_000,      2.0),   # $10k–50k   → 2%
    (float('inf'), 1.5),  # > $50k     → 1.5% (capital preservation mode)
]

MIN_BALANCE = 10.0   # Hard stop — never trade if balance drops below this ($)
MAX_TRADES_PER_SYMBOL = 2   # Set to 1 if you want only single trade per pair

# ── Capital-adaptive risk per trade ──────────────────────────────────────────
# Same tiered approach: small accounts grow faster, large accounts stay safe.
RISK_TIERS = [
    # (max_balance_threshold, risk_pct)
    (500,         1.5),
    (2_000,       1.2),
    (10_000,      1.0),
    (50_000,      0.8),
    (float('inf'), 0.6),
]
RISK_PCT = 1.0   # Fallback if MT5 account lookup fails

# ================== STRATEGY SETTINGS (Swing) ==================
# M30 entry EMAs — wider spacing suits swing moves
FAST_MA  = 20
SLOW_MA  = 50

# H1 trend EMAs
H1_FAST  = 21
H1_SLOW  = 55

# H4 swing EMA — price vs this defines swing bias
H4_EMA   = 100

# D1 macro EMA — price vs this defines macro trend direction
D1_EMA   = 200

RSI_PERIOD    = 14
RSI_BUY_LOW   = 45    # RSI above this → bullish momentum (wider than scalp)
RSI_BUY_HIGH  = 72
RSI_SELL_LOW  = 28
RSI_SELL_HIGH = 55

ADX_THRESHOLD      = 22    # Minimum ADX to confirm a trend is worth trading
ADX_STRONG         = 30    # ADX above this → allow slightly reduced confluence score

# ================== S/R SETTINGS ==================
SR_PERIOD          = 100      # More candles on swing TF = more reliable S/R
MIN_DISTANCE_TO_SR = 0.0010   # 10 pip minimum clearance from opposing S/R

# ================== VOLUME FILTER ==================
MIN_VOLUME_FACTOR = 0.70      # Require at least 70% of 20-bar average volume

# ================== SPREAD FILTERS ==================
MAX_SPREAD_FOREX    = 38     # Max spread in pips for standard pairs
MAX_SPREAD_JPY_PAIR = 45      # JPY pairs have naturally wider spreads

# ================== CONFLUENCE SCORING ==================
# 9 points total (6 from M30/H1, 3 from H4+D1).
# Signal fires when score >= MIN_CONFLUENCE_SCORE.
# If ADX_STRONG is met, threshold drops by 1 (strong trend = fewer filters needed).
MIN_CONFLUENCE_SCORE  = 5
MIN_CONFLUENCE_STRONG = 4   # Used when ADX > ADX_STRONG

# ================== SESSION FILTER ==================
# Swing trading is less session-sensitive but we still avoid thin Asian markets
# for JPY-heavy crosses where spreads widen.
# Set ENFORCE_SESSION = False to trade all liquid hours.
ENFORCE_SESSION     = True
SESSION_START_UTC   = 7    # London open
SESSION_END_UTC     = 21   # NY close

# ================== TRADE MANAGEMENT ==================
# Trailing stop stages (ATR multiples) — wider for swing trading
TRAIL_BREAKEVEN_ATR  = 1.0   # Move SL to breakeven at 1× ATR profit
TRAIL_STAGE2_ATR     = 2.0   # Active 2.0× ATR trail starts at 2× ATR profit
TRAIL_STAGE3_ATR     = 3.5   # Tight 1.2× ATR trail starts at 3.5× ATR profit

TRAIL_STAGE2_DIST    = 2.0   # ATR multiplier for stage-2 trail
TRAIL_STAGE3_DIST    = 1.2   # ATR multiplier for stage-3 trail (tighter lock-in)

# Partial close — bank profit at 2:1, let rest run to S/R target
PARTIAL_CLOSE_ENABLE = True
PARTIAL_CLOSE_RR     = 2.0   # Close 50% when profit = 2× SL distance
PARTIAL_CLOSE_PCT    = 0.5

# ================== TP / RR ==================
MIN_RR_RATIO  = 2.0   # Swing trades need at least 2:1 RR (was 1.8 for scalping)
MAX_RR_RATIO  = 6.0   # Swing moves can run far — allow up to 6:1
FALLBACK_RR   = 2.5   # Used when no clean S/R target found

# ================== VOLATILITY LOT SCALING ==================
VOL_LOT_SCALE_ENABLE = True
VOL_LOT_SCALE_MAX    = 1.25   # Max 25% lot boost on high-ATR candles
VOL_LOT_SCALE_WINDOW = 100    # Larger window appropriate for swing ATR median

# ================== MACHINE LEARNING ==================
USE_ML_FILTER = False