import MetaTrader5 as mt5
import pandas as pd
import pandas_ta as ta
import time
from datetime import datetime, timezone
import config
import tkinter as tk
import threading

# ===================== GLOBAL =====================
running            = False
bot_thread         = None
last_signal_candle = {}   # symbol → last M30 candle time that fired a signal
daily_loss_tracker = {"date": None, "loss": 0.0, "manually_reset": False}
filling_mode_cache = {}   # symbol → confirmed working filling mode
partial_close_done = {}   # ticket → bool; prevents double partial-close


# ===================== LOGGING =====================

def log(msg):
    """Thread-safe GUI log routed through main thread."""
    root.after(0, lambda m=msg: (
        status_text.insert(tk.END, m + "\n"),
        status_text.see(tk.END)
    ))


# ===================== DATA =====================

def get_data(symbol, tf="H1", bars=500):
    try:
        timeframe = getattr(mt5, f"TIMEFRAME_{tf}")
        rates = mt5.copy_rates_from_pos(symbol, timeframe, 0, bars)
        if rates is None or len(rates) == 0:
            return None
        df = pd.DataFrame(rates)
        df['time'] = pd.to_datetime(df['time'], unit='s')
        df.set_index('time', inplace=True)
        return df
    except Exception as e:
        print(f"Data error {symbol} {tf}: {e}")
        return None


# ===================== SESSION & SAFETY =====================

def is_high_impact_period():
    """Block weekends, Friday close, and Asian gap open."""
    now     = datetime.now(timezone.utc)
    hour    = now.hour
    minute  = now.minute
    weekday = now.weekday()   # 0=Mon … 6=Sun

    if weekday >= 5:                       # Saturday / Sunday
        return True
    if weekday == 4 and hour >= 20:        # Friday NY close
        return True
    if hour == 21 and minute >= 55:        # Asian gap open
        return True
    if hour == 22 and minute <= 5:
        return True
    return False


def is_active_session():
    """
    London + NY overlap (07:00–21:00 UTC) — liquid enough for swing entries.
    Swing traders are less session-sensitive; we mainly skip the dead-of-night window.
    Can be disabled via config.ENFORCE_SESSION = False.
    """
    if not config.ENFORCE_SESSION:
        return True
    hour = datetime.now(timezone.utc).hour
    return config.SESSION_START_UTC <= hour < config.SESSION_END_UTC


# ===================== CAPITAL-ADAPTIVE HELPERS =====================

def get_risk_pct():
    """Risk % per trade, scales down automatically as balance grows."""
    info = mt5.account_info()
    if info is None:
        return config.RISK_PCT
    bal = info.balance
    for threshold, pct in config.RISK_TIERS:
        if bal <= threshold:
            return pct
    return config.RISK_PCT


def get_daily_loss_pct():
    """Max allowed daily loss %, scales down as balance grows."""
    info = mt5.account_info()
    if info is None:
        return 3.0   # safe default
    bal = info.balance
    for threshold, pct in config.DAILY_LOSS_TIERS:
        if bal <= threshold:
            return pct
    return 1.5


# ===================== POSITION HELPERS =====================

def get_open_trades(symbol=None):
    pos = mt5.positions_get(symbol=symbol) if symbol else mt5.positions_get()
    return pos if pos else []


def has_open_trade(symbol):
    return len(get_open_trades(symbol)) > 0


def count_open_trades():
    return len(get_open_trades())


# ===================== DAILY LOSS TRACKING =====================

def sync_daily_loss():
    today = datetime.now().date()
    if daily_loss_tracker["date"] != today:
        daily_loss_tracker["date"] = today
        daily_loss_tracker["loss"] = 0.0
        daily_loss_tracker["manually_reset"] = False
    if daily_loss_tracker.get("manually_reset"):
        return  # Skip MT5 history refill — manual reset is in effect
    from_dt = datetime.combine(today, datetime.min.time())
    deals   = mt5.history_deals_get(from_dt, datetime.now())
    if deals:
        daily_loss_tracker["loss"] = sum(
            abs(d.profit) for d in deals
            if d.profit < 0 and d.entry == mt5.DEAL_ENTRY_OUT
        )


def check_daily_loss_limit():
    sync_daily_loss()
    info = mt5.account_info()
    if info is None:
        return False
    if info.balance < config.MIN_BALANCE:
        log(f"🛑 Balance ${info.balance:.2f} below minimum ${config.MIN_BALANCE}. Halted.")
        return True
    allowed_pct  = get_daily_loss_pct()
    max_loss     = info.balance * (allowed_pct / 100.0)
    return daily_loss_tracker["loss"] >= max_loss


# ===================== SPREAD =====================

def get_spread_pips(symbol):
    tick = mt5.symbol_info_tick(symbol)
    info = mt5.symbol_info(symbol)
    if tick is None or info is None:
        return 999
    return (tick.ask - tick.bid) / info.point


# ===================== LOT SIZING =====================

def dynamic_lot_size(symbol, sl_distance, atr_value=None, atr_median=None):
    """
    Risk-based lot size using the capital-tier risk %.
    Optionally applies a volatility scalar (up to VOL_LOT_SCALE_MAX)
    when ATR is above its historical median — ride strong trending moves harder.
    """
    info = mt5.account_info()
    sym  = mt5.symbol_info(symbol)
    if info is None or sym is None:
        return config.LOT_SIZE

    risk_amount = info.balance * (get_risk_pct() / 100.0)
    pip_value   = sym.trade_tick_value / sym.trade_tick_size * sym.point

    if pip_value == 0 or sl_distance == 0:
        return config.LOT_SIZE

    lot = risk_amount / (sl_distance / sym.point * pip_value)

    # Volatility scalar
    if (config.VOL_LOT_SCALE_ENABLE
            and atr_value is not None
            and atr_median is not None
            and atr_median > 0):
        ratio = atr_value / atr_median
        scale = 1.0 + (ratio - 1.0) * (config.VOL_LOT_SCALE_MAX - 1.0)
        scale = max(1.0, min(scale, config.VOL_LOT_SCALE_MAX))
        lot  *= scale
        if scale > 1.01:
            log(f"📊 Vol scalar {scale:.2f}× ({symbol} ATR {atr_value:.5f} vs median {atr_median:.5f})")

    lot = max(sym.volume_min, min(lot, sym.volume_max))
    lot = round(lot / sym.volume_step) * sym.volume_step
    return round(lot, 2)


# ===================== SL / TP =====================

def capital_scaled_sl(symbol, atr_value, broker_min):
    """
    SL distance satisfying:
      1. Capital-tier risk % limit
      2. At least 1.8× ATR (swing trades need room; 1.5× was for scalping)
      3. At least 1.5× broker minimum stop level
    """
    acc = mt5.account_info()
    sym = mt5.symbol_info(symbol)
    if acc is None or sym is None:
        return max(atr_value * 1.8, broker_min * 1.5)

    risk_amount = acc.balance * (get_risk_pct() / 100.0)
    pip_value   = sym.trade_tick_value / sym.trade_tick_size * sym.point

    if pip_value > 0:
        max_sl = risk_amount / (sym.volume_min * pip_value / sym.point)
    else:
        max_sl = atr_value * 3.5

    sl_floor    = max(atr_value * 1.8, broker_min * 1.5)
    sl_distance = max(min(sl_floor, max_sl), sl_floor)
    return sl_distance


def market_adaptive_tp(symbol, signal, price, sl_distance, df, broker_min):
    """
    TP at nearest swing S/R in trade direction, buffered 15% of ATR.
    Minimum RR: config.MIN_RR_RATIO (2.0 for swing).
    Maximum RR cap: config.MAX_RR_RATIO (6.0).
    Fallback: config.FALLBACK_RR × sl_distance.
    """
    atr_value = df['atr'].iloc[-1] if 'atr' in df.columns else sl_distance / 1.8
    min_tp    = sl_distance * config.MIN_RR_RATIO
    max_tp    = sl_distance * config.MAX_RR_RATIO
    fallback  = sl_distance * config.FALLBACK_RR

    highs = df['high'].values
    lows  = df['low'].values
    n     = len(df)

    swing_highs, swing_lows = [], []
    for i in range(3, n - 3):   # wider fractal window for swing TF
        if (highs[i] > highs[i-1] and highs[i] > highs[i-2] and highs[i] > highs[i-3]
                and highs[i] > highs[i+1] and highs[i] > highs[i+2] and highs[i] > highs[i+3]):
            swing_highs.append(highs[i])
        if (lows[i] < lows[i-1] and lows[i] < lows[i-2] and lows[i] < lows[i-3]
                and lows[i] < lows[i+1] and lows[i] < lows[i+2] and lows[i] < lows[i+3]):
            swing_lows.append(lows[i])

    tp_distance = fallback

    if signal == "BUY":
        candidates = [h for h in swing_highs if h > price + min_tp and h <= price + max_tp]
        if candidates:
            nearest     = min(candidates)
            tp_distance = max((nearest - price) - atr_value * 0.15, min_tp)
    elif signal == "SELL":
        candidates = [l for l in swing_lows if l < price - min_tp and l >= price - max_tp]
        if candidates:
            nearest     = max(candidates)
            tp_distance = max((price - nearest) - atr_value * 0.15, min_tp)

    return max(tp_distance, broker_min * 2.5)


# ===================== SUPPORT / RESISTANCE =====================

def get_support_resistance(df):
    highs = df['high'].values
    lows  = df['low'].values
    n     = len(df)
    swing_highs, swing_lows = [], []
    for i in range(3, n - 3):
        if (highs[i] > highs[i-1] and highs[i] > highs[i-2] and highs[i] > highs[i-3]
                and highs[i] > highs[i+1] and highs[i] > highs[i+2] and highs[i] > highs[i+3]):
            swing_highs.append(highs[i])
        if (lows[i] < lows[i-1] and lows[i] < lows[i-2] and lows[i] < lows[i-3]
                and lows[i] < lows[i+1] and lows[i] < lows[i+2] and lows[i] < lows[i+3]):
            swing_lows.append(lows[i])
    resistance = swing_highs[-1] if swing_highs else df['high'].rolling(config.SR_PERIOD).max().iloc[-1]
    support    = swing_lows[-1]  if swing_lows  else df['low'].rolling(config.SR_PERIOD).min().iloc[-1]
    return support, resistance


# ===================== SIGNAL GENERATION =====================

def generate_signal(symbol):
    """
    Multi-timeframe swing strategy — 9-point confluence:

      M30 (entry trigger):
        1. EMA(20/50) regime aligned
        2. Recent EMA crossover within last 3 candles
        3. RSI in directional zone (45–72 bull / 28–55 bear)
        4. ADX > threshold (trend has strength)
        5. MACD histogram direction confirmed
        6. Price vs BB midline

      H1 (intermediate trend):
        7. EMA(21/55) aligned with trade direction

      H4 (swing bias):
        8. Price vs EMA(100)

      D1 (macro direction):
        9. Price vs EMA(200)

    Signal fires when score >= MIN_CONFLUENCE_SCORE (5/9).
    When ADX is strong (> ADX_STRONG), threshold drops to 4/9.
    S/R proximity filter: blocks entries trapped against an opposing level.
    """
    global last_signal_candle

    if is_high_impact_period():
        log(f"⏸ {symbol} — high-impact period, skipping")
        return None
    if not is_active_session():
        return None
    if has_open_trade(symbol):
        return None
    if count_open_trades() >= config.MAX_OPEN_TRADES:
        return None
    if check_daily_loss_limit():
        log(f"🛑 {symbol} — daily loss limit reached")
        return None


    # ── Fetch all four timeframes ────────────────────────────────
    df_m30 = get_data(symbol, config.TIMEFRAME_ENTRY,  300)
    df_h1  = get_data(symbol, config.TIMEFRAME_TREND,  200)
    df_h4  = get_data(symbol, config.TIMEFRAME_SWING,  200)
    df_d1  = get_data(symbol, config.TIMEFRAME_MACRO,  200)

    if any(d is None for d in [df_m30, df_h1, df_h4, df_d1]):
        log(f"⚠️ {symbol} — data fetch failed on one or more timeframes")
        return None

    # ── M30 indicators ───────────────────────────────────────────
    df_m30['fast_ma'] = ta.ema(df_m30['close'], length=config.FAST_MA)
    df_m30['slow_ma'] = ta.ema(df_m30['close'], length=config.SLOW_MA)
    df_m30['rsi']     = ta.rsi(df_m30['close'], length=config.RSI_PERIOD)
    df_m30['atr']     = ta.atr(df_m30['high'], df_m30['low'], df_m30['close'], length=14)

    adx_df = ta.adx(df_m30['high'], df_m30['low'], df_m30['close'], length=14)
    if adx_df is not None and not adx_df.empty:
        df_m30 = pd.concat([df_m30, adx_df], axis=1)

    bb_df = ta.bbands(df_m30['close'], length=20)
    if bb_df is not None and not bb_df.empty:
        df_m30 = pd.concat([df_m30, bb_df], axis=1)

    macd_df = ta.macd(df_m30['close'], fast=12, slow=26, signal=9)
    if macd_df is not None and not macd_df.empty:
        df_m30 = pd.concat([df_m30, macd_df], axis=1)

    df_m30.dropna(inplace=True)
    if len(df_m30) < 60:
        log(f"⚠️ {symbol} — insufficient M30 candles ({len(df_m30)})")
        return None

    # Deduplication: one signal per closed M30 candle
    candle_time = df_m30.index[-2]
    if last_signal_candle.get(symbol) == candle_time:
        return None

    # ── Volume filter on M30 ────────────────────────────────────
    avg_vol = df_m30['tick_volume'].rolling(20).mean().iloc[-2]
    cur_vol = df_m30['tick_volume'].iloc[-2]
    if cur_vol < avg_vol * config.MIN_VOLUME_FACTOR:
        log(f"📉 {symbol} — low M30 volume: {cur_vol:.0f} vs avg {avg_vol:.0f}")
        return None

    curr      = df_m30.iloc[-2]
    adx_value = curr.get('ADX_14', 0)

    # EMA regime
    ema_bull = curr['fast_ma'] > curr['slow_ma']
    ema_bear = curr['fast_ma'] < curr['slow_ma']

    # EMA crossover (last 3 M30 candles — swing entries don't need hair-trigger crosses)
    recent_cross_up = any(
        df_m30['fast_ma'].iloc[i-1] < df_m30['slow_ma'].iloc[i-1]
        and df_m30['fast_ma'].iloc[i] > df_m30['slow_ma'].iloc[i]
        for i in range(-3, -1)
    )
    recent_cross_down = any(
        df_m30['fast_ma'].iloc[i-1] > df_m30['slow_ma'].iloc[i-1]
        and df_m30['fast_ma'].iloc[i] < df_m30['slow_ma'].iloc[i]
        for i in range(-3, -1)
    )

    macd_col  = [c for c in df_m30.columns if 'MACDh' in c]
    macd_bull = macd_bear = False
    if macd_col:
        hist      = df_m30[macd_col[0]]
        macd_bull = hist.iloc[-2] > 0 and hist.iloc[-2] > hist.iloc[-3]
        macd_bear = hist.iloc[-2] < 0 and hist.iloc[-2] < hist.iloc[-3]

    bb_mid_col    = [c for c in df_m30.columns if 'BBM' in c]
    bb_filter_buy = bb_filter_sell = True
    if bb_mid_col:
        bb_mid         = df_m30[bb_mid_col[0]].iloc[-2]
        bb_filter_buy  = curr['close'] > bb_mid
        bb_filter_sell = curr['close'] < bb_mid

    rsi_buy  = config.RSI_BUY_LOW  < curr['rsi'] < config.RSI_BUY_HIGH
    rsi_sell = config.RSI_SELL_LOW < curr['rsi'] < config.RSI_SELL_HIGH
    adx_ok   = adx_value > config.ADX_THRESHOLD

    # ── H1 trend ────────────────────────────────────────────────
    df_h1['h1_fast'] = ta.ema(df_h1['close'], length=config.H1_FAST)
    df_h1['h1_slow'] = ta.ema(df_h1['close'], length=config.H1_SLOW)
    df_h1.dropna(inplace=True)
    h1_bull = df_h1['h1_fast'].iloc[-1] > df_h1['h1_slow'].iloc[-1]
    h1_bear = df_h1['h1_fast'].iloc[-1] < df_h1['h1_slow'].iloc[-1]

    # ── H4 swing bias ───────────────────────────────────────────
    df_h4['h4_ema'] = ta.ema(df_h4['close'], length=config.H4_EMA)
    df_h4.dropna(inplace=True)
    h4_bull = df_h4['close'].iloc[-1] > df_h4['h4_ema'].iloc[-1]
    h4_bear = df_h4['close'].iloc[-1] < df_h4['h4_ema'].iloc[-1]

    # ── D1 macro direction ──────────────────────────────────────
    df_d1['d1_ema'] = ta.ema(df_d1['close'], length=config.D1_EMA)
    df_d1.dropna(inplace=True)
    d1_bull = df_d1['close'].iloc[-1] > df_d1['d1_ema'].iloc[-1]
    d1_bear = df_d1['close'].iloc[-1] < df_d1['d1_ema'].iloc[-1]

    # ── 9-point Confluence ──────────────────────────────────────
    buy_score = sum([
        ema_bull,           # 1 — M30 EMA regime bullish
        recent_cross_up,    # 1 — M30 fresh bullish cross
        rsi_buy,            # 1 — RSI in buy zone
        adx_ok,             # 1 — trend strength confirmed
        macd_bull,          # 1 — MACD momentum positive
        bb_filter_buy,      # 1 — price above BB midline
        h1_bull,            # 1 — H1 trend aligned
        h4_bull,            # 1 — H4 swing bias aligned
        d1_bull,            # 1 — D1 macro direction aligned
    ])
    sell_score = sum([
        ema_bear,
        recent_cross_down,
        rsi_sell,
        adx_ok,
        macd_bear,
        bb_filter_sell,
        h1_bear,
        h4_bear,
        d1_bear,
    ])

    # Dynamic threshold: strong trend allows one fewer condition
    threshold = (config.MIN_CONFLUENCE_STRONG
                 if adx_value > config.ADX_STRONG
                 else config.MIN_CONFLUENCE_SCORE)

    log(
        f"🔍 {symbol} | ADX={adx_value:.1f} | RSI={curr['rsi']:.1f} | "
        f"EMA={ema_bull}/{ema_bear} cross={recent_cross_up}/{recent_cross_down} | "
        f"MACD={macd_bull}/{macd_bear} | BB={bb_filter_buy}/{bb_filter_sell} | "
        f"H1={h1_bull}/{h1_bear} | H4={h4_bull}/{h4_bear} | D1={d1_bull}/{d1_bear} | "
        f"BUY={buy_score}/9  SELL={sell_score}/9  (need {threshold})"
    )

    if buy_score >= threshold:
        signal = "BUY"
    elif sell_score >= threshold:
        signal = "SELL"
    else:
        log(f"⛔ {symbol} — no signal (BUY={buy_score} SELL={sell_score} < {threshold})")
        return None

    last_signal_candle[symbol] = candle_time
    return signal


# ===================== FILLING MODE =====================

def get_filling_mode(symbol, symbol_info):
    global filling_mode_cache
    if symbol in filling_mode_cache:
        return filling_mode_cache[symbol]

    candidates = []
    fm = symbol_info.filling_mode
    if fm & 1: candidates.append(mt5.ORDER_FILLING_FOK)
    if fm & 2: candidates.append(mt5.ORDER_FILLING_IOC)
    if fm & 4: candidates.append(mt5.ORDER_FILLING_RETURN)
    if not candidates:
        candidates = [mt5.ORDER_FILLING_RETURN, mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK]

    tick  = mt5.symbol_info_tick(symbol)
    price = tick.ask if tick else 0.0

    for mode in candidates:
        req = {
            "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol,
            "volume": symbol_info.volume_min, "type": mt5.ORDER_TYPE_BUY,
            "price": price, "sl": 0.0, "tp": 0.0, "deviation": 30,
            "magic": 987654, "comment": "probe",
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": mode,
        }
        chk = mt5.order_check(req)
        if chk and chk.retcode != 10030:
            filling_mode_cache[symbol] = mode
            return mode

    filling_mode_cache[symbol] = mt5.ORDER_FILLING_RETURN
    return mt5.ORDER_FILLING_RETURN


# ===================== ORDER PLACEMENT =====================

def send_order(symbol, signal):
    try:
        tick     = mt5.symbol_info_tick(symbol)
        sym_info = mt5.symbol_info(symbol)
        if tick is None or sym_info is None:
            log(f"❌ {symbol} — tick or symbol info unavailable")
            return None

        price = tick.ask if signal == "BUY" else tick.bid
        point = sym_info.point

        # Broker minimum stop level
        if sym_info.trade_stops_level > 0:
            broker_min = sym_info.trade_stops_level * point
        elif "JPY" in symbol.upper():
            broker_min = 200 * point
        else:
            broker_min = 100 * point   # wider floor for swing trades

        # ATR on M30 for SL/TP sizing
        df = get_data(symbol, config.TIMEFRAME_ENTRY, 200)
        if df is None:
            log(f"❌ {symbol} — no M30 data for ATR")
            return None
        df['atr'] = ta.atr(df['high'], df['low'], df['close'], length=14)
        df.dropna(inplace=True)
        if len(df) == 0:
            return None
        atr_value  = df['atr'].iloc[-1]
        atr_window = min(config.VOL_LOT_SCALE_WINDOW, len(df))
        atr_median = df['atr'].iloc[-atr_window:].median() if config.VOL_LOT_SCALE_ENABLE else None

        sl_distance = capital_scaled_sl(symbol, atr_value, broker_min)
        tp_distance = market_adaptive_tp(symbol, signal, price, sl_distance, df, broker_min)

        sl = price - sl_distance if signal == "BUY" else price + sl_distance
        tp = price + tp_distance if signal == "BUY" else price - tp_distance

        filling = get_filling_mode(symbol, sym_info)

        # Pre-flight check — widen stops if broker rejects
        chk = mt5.order_check({
            "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol,
            "volume": sym_info.volume_min,
            "type": mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL,
            "price": price, "sl": round(sl, sym_info.digits), "tp": round(tp, sym_info.digits),
            "deviation": 30, "magic": 987654, "comment": "check",
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling,
        })
        if chk and chk.retcode == 10016:
            required    = chk.margin if chk.margin > 0 else broker_min * 2
            sl_distance = max(sl_distance, required * 1.2)
            tp_distance = max(sl_distance * config.MIN_RR_RATIO, tp_distance)
            sl = price - sl_distance if signal == "BUY" else price + sl_distance
            tp = price + tp_distance if signal == "BUY" else price - tp_distance
            log(f"🔧 {symbol} — stops widened to satisfy broker minimum")

        volume   = dynamic_lot_size(symbol, sl_distance, atr_value, atr_median)
        rr       = round(tp_distance / sl_distance, 2)
        risk_pct = get_risk_pct()

        log(
            f"📐 {symbol} {signal} | Balance: ${mt5.account_info().balance:.2f} | "
            f"Risk: {risk_pct}% | SL: {sl_distance/point:.0f} pts | "
            f"TP: {tp_distance/point:.0f} pts | RR: 1:{rr} | Lot: {volume}"
        )

        result = mt5.order_send({
            "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": volume,
            "type": mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL,
            "price": price, "sl": round(sl, sym_info.digits), "tp": round(tp, sym_info.digits),
            "deviation": 30, "magic": 987654, "comment": "SwingBot_v1",
            "type_time": mt5.ORDER_TIME_GTC, "type_filling": filling,
        })
        if result and result.retcode == mt5.TRADE_RETCODE_DONE:
            log(f"✅ TRADE OPENED → {symbol} {signal} | Lot: {volume} | RR: 1:{rr} | Ticket: {result.order}")
            return result.retcode
        else:
            code = result.retcode if result else "?"
            msg  = result.comment if result else "unknown"
            log(f"❌ Order failed {symbol}: {msg} (Code: {code})")
            return None

    except Exception as e:
        log(f"❌ Exception send_order {symbol}: {e}")
        return None


# ===================== PARTIAL CLOSE =====================

def try_partial_close(pos, sl_distance, info):
    """
    Closes PARTIAL_CLOSE_PCT of the position once profit reaches
    PARTIAL_CLOSE_RR × SL distance — banks early, lets the rest run.
    """
    if not config.PARTIAL_CLOSE_ENABLE:
        return
    if partial_close_done.get(pos.ticket, False):
        return

    tick = mt5.symbol_info_tick(pos.symbol)
    if not tick or not info:
        return

    cur   = tick.bid if pos.type == 0 else tick.ask
    dist  = (cur - pos.price_open) if pos.type == 0 else (pos.price_open - cur)
    if dist < sl_distance * config.PARTIAL_CLOSE_RR:
        return

    close_vol = round(pos.volume * config.PARTIAL_CLOSE_PCT / info.volume_step) * info.volume_step
    close_vol = max(info.volume_min, close_vol)
    if close_vol >= pos.volume:
        return

    result = mt5.order_send({
        "action": mt5.TRADE_ACTION_DEAL, "symbol": pos.symbol, "volume": close_vol,
        "type": mt5.ORDER_TYPE_SELL if pos.type == 0 else mt5.ORDER_TYPE_BUY,
        "price": tick.bid if pos.type == 0 else tick.ask, "position": pos.ticket,
        "deviation": 30, "magic": 987654, "comment": "partial_close",
        "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": filling_mode_cache.get(pos.symbol, mt5.ORDER_FILLING_RETURN),
    })
    if result and result.retcode == mt5.TRADE_RETCODE_DONE:
        partial_close_done[pos.ticket] = True
        log(f"💰 PARTIAL CLOSE {pos.symbol} | {close_vol} lots @ {config.PARTIAL_CLOSE_RR:.1f}:1 RR | "
            f"Remaining: {round(pos.volume - close_vol, 2)} lots")


# ===================== TRADE MONITOR =====================

def monitor_open_trades():
    """
    3-stage trailing stop suited for swing trading:

      Stage 1 (1× ATR profit)  → move SL to breakeven
      Stage 2 (2× ATR profit)  → trail SL at 2.0× ATR (gives price room to breathe)
      Stage 3 (3.5× ATR profit)→ tighten trail to 1.2× ATR (lock in most of the move)
    """
    for pos in get_open_trades():
        try:
            info = mt5.symbol_info(pos.symbol)
            tick = mt5.symbol_info_tick(pos.symbol)
            if not info or not tick:
                continue

            df = get_data(pos.symbol, config.TIMEFRAME_ENTRY, 100)
            if df is None:
                continue
            df['atr'] = ta.atr(df['high'], df['low'], df['close'], length=14)
            df.dropna(inplace=True)
            if len(df) == 0:
                continue

            atr           = df['atr'].iloc[-1]
            cur           = tick.bid if pos.type == 0 else tick.ask
            sl_distance   = abs(pos.price_open - pos.sl) if pos.sl != 0 else atr * 1.8

            try_partial_close(pos, sl_distance, info)

            if pos.type == 0:   # BUY
                be_sl         = pos.price_open + info.point * 2
                profit_in_atr = (cur - pos.price_open) / atr if atr > 0 else 0

                if profit_in_atr >= config.TRAIL_STAGE3_ATR:
                    trail = cur - atr * config.TRAIL_STAGE3_DIST
                    if trail > pos.sl:
                        modify_sl(pos, trail, info)
                        log(f"🔒 Stage-3 trail {pos.symbol} BUY | SL→{trail:.5f} ({profit_in_atr:.1f}×ATR)")
                elif profit_in_atr >= config.TRAIL_STAGE2_ATR:
                    trail = cur - atr * config.TRAIL_STAGE2_DIST
                    if trail > pos.sl:
                        modify_sl(pos, trail, info)
                        log(f"📈 Stage-2 trail {pos.symbol} BUY | SL→{trail:.5f} ({profit_in_atr:.1f}×ATR)")
                elif profit_in_atr >= config.TRAIL_BREAKEVEN_ATR and pos.sl < be_sl:
                    modify_sl(pos, be_sl, info)
                    log(f"⚖️ Breakeven {pos.symbol} BUY | SL→{be_sl:.5f}")

            else:               # SELL
                be_sl         = pos.price_open - info.point * 2
                profit_in_atr = (pos.price_open - cur) / atr if atr > 0 else 0

                if profit_in_atr >= config.TRAIL_STAGE3_ATR:
                    trail = cur + atr * config.TRAIL_STAGE3_DIST
                    if trail < pos.sl:
                        modify_sl(pos, trail, info)
                        log(f"🔒 Stage-3 trail {pos.symbol} SELL | SL→{trail:.5f} ({profit_in_atr:.1f}×ATR)")
                elif profit_in_atr >= config.TRAIL_STAGE2_ATR:
                    trail = cur + atr * config.TRAIL_STAGE2_DIST
                    if trail < pos.sl:
                        modify_sl(pos, trail, info)
                        log(f"📉 Stage-2 trail {pos.symbol} SELL | SL→{trail:.5f} ({profit_in_atr:.1f}×ATR)")
                elif profit_in_atr >= config.TRAIL_BREAKEVEN_ATR and pos.sl > be_sl:
                    modify_sl(pos, be_sl, info)
                    log(f"⚖️ Breakeven {pos.symbol} SELL | SL→{be_sl:.5f}")

        except Exception as e:
            print(f"Monitor error {pos.symbol}: {e}")


def modify_sl(pos, new_sl, info):
    result = mt5.order_send({
        "action": mt5.TRADE_ACTION_SLTP, "symbol": pos.symbol,
        "sl": round(new_sl, info.digits), "tp": pos.tp, "position": pos.ticket,
    })
    if result and result.retcode == mt5.TRADE_RETCODE_DONE:
        log(f"🔒 SL modified {pos.symbol} ticket {pos.ticket} → {new_sl:.5f}")


# ===================== BOT LOOP =====================

def bot_loop():
    global running
    acc = mt5.account_info()
    if acc:
        log(f"💰 Balance: ${acc.balance:.2f} | Equity: ${acc.equity:.2f} | "
            f"Risk/trade: {get_risk_pct()}% | Daily loss cap: {get_daily_loss_pct()}%")

    while running:
        try:
            sync_daily_loss()
            acc = mt5.account_info()
            if acc:
                pnl      = -daily_loss_tracker["loss"]
                dlp      = get_daily_loss_pct()
                max_loss = acc.balance * (dlp / 100.0)
                used_pct = round(daily_loss_tracker["loss"] / max_loss * 100 if max_loss > 0 else 0, 1)
                log(
                    f"📊 [{datetime.now().strftime('%H:%M:%S')}] "
                    f"Balance: ${acc.balance:.2f} | Equity: ${acc.equity:.2f} | "
                    f"Risk: {get_risk_pct()}%/trade | Daily P&L: ${pnl:.2f} | "
                    f"Loss cap: {dlp}% ({used_pct}% used)"
                )
        except Exception as e:
            print(f"P&L sync error: {e}")

        for symbol in config.SYMBOLS:
            try:
                signal = generate_signal(symbol)
                if signal:
                    log(f"🔥 [{datetime.now().strftime('%H:%M:%S')}] {symbol} → {signal}")
                    send_order(symbol, signal)
            except Exception as e:
                log(f"❌ Error {symbol}: {e}")

        try:
            monitor_open_trades()
        except Exception as e:
            print(f"Monitor loop error: {e}")

        # Swing trading — check every 5 minutes (M30 candles are 30 min wide)
        time.sleep(300)


# ===================== START / STOP =====================

def start_bot():
    global running, bot_thread
    if running:
        return
    log("Connecting to MT5...")
    if not mt5.initialize(login=config.MT5_LOGIN, password=config.MT5_PASSWORD, server=config.MT5_SERVER):
        log("❌ MT5 Login Failed!")
        return
    running    = True
    bot_thread = threading.Thread(target=bot_loop, daemon=True)
    bot_thread.start()
    start_btn.config(state="disabled")
    stop_btn.config(state="normal")
    log("✅ SwingBot v1.0 STARTED — 10 pairs | M30/H1/H4/D1 | Dynamic risk & loss caps | 3-stage trail\n")


def stop_bot():
    global running
    running = False
    mt5.shutdown()
    start_btn.config(state="normal")
    stop_btn.config(state="disabled")
    log("⛔ BOT STOPPED.")


def reset_daily_loss():
    daily_loss_tracker["date"] = datetime.now().date()
    daily_loss_tracker["loss"] = 0.0
    daily_loss_tracker["manually_reset"] = True
    log("🔄 Daily loss tracker manually reset — bot will resume trading.")


# ===================== GUI =====================
root = tk.Tk()
root.title("Swing Trader v1.0 — 10 Pairs | M30·H1·H4·D1 | Dynamic Risk & Loss Caps")
root.geometry("1050x740")
root.configure(bg="#1e1e1e")

tk.Label(root, text="Multi-Pair Swing Trader v1.0", font=("Arial", 18, "bold"),
         fg="#00ff00", bg="#1e1e1e").pack(pady=10)
tk.Label(
    root,
    text=f"Pairs: {', '.join(config.SYMBOLS)}  |  M30 entry · H1 trend · H4 swing · D1 macro  |  Dynamic risk & daily loss tiers",
    fg="#aaaaaa", bg="#1e1e1e"
).pack()

btn_frame = tk.Frame(root, bg="#1e1e1e")
btn_frame.pack(pady=15)

start_btn = tk.Button(btn_frame, text="▶ START BOT", font=("Arial", 12, "bold"),
                      bg="#00aa00", fg="white", width=20, height=2, command=start_bot)
start_btn.pack(side="left", padx=20)

stop_btn = tk.Button(btn_frame, text="⛔ STOP BOT", font=("Arial", 12, "bold"),
                     bg="#aa0000", fg="white", width=20, height=2, command=stop_bot, state="disabled")
stop_btn.pack(side="left", padx=20)

reset_btn = tk.Button(btn_frame, text="🔄 RESET DAILY LOSS", font=("Arial", 12, "bold"),
                      bg="#aa6600", fg="white", width=20, height=2, command=reset_daily_loss)
reset_btn.pack(side="left", padx=20)

status_text = tk.Text(root, height=34, bg="#0f0f0f", fg="#00ffaa", font=("Consolas", 10))
status_text.pack(padx=15, pady=10, fill="both", expand=True)
status_text.insert(tk.END,
    "SwingBot v1.0 Ready — 10 pairs | M30/H1/H4/D1 confluence | "
    "Dynamic capital-tier risk | 3-stage trailing stop | Partial close @ 2:1.\n\n"
)

root.mainloop()