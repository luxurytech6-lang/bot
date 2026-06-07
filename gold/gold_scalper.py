import MetaTrader5 as mt5
import time
from datetime import datetime
import pandas as pd

from config import *
from indicators import *
from support_resistance import *
from news_filter import *
# from risk_manager import *   # We'll create this next

def is_near_level(price, levels, tolerance=0.0015):  # 0.15% tolerance
    """Check if price is near any support or resistance level"""
    if not levels:
        return False
    return any(abs(price - level) / level <= tolerance for level in levels)

def get_signal(data):
    m1 = data['m1'].copy()
    m5 = data['m5'].copy()
    m15 = data['m15'].copy()
    
    # Analyze indicators
    for df in [m1, m5, m15]:
        analyze_indicators(df)
    
    h4_trend, d1_bias = get_trend_bias(data)
    price = m1['close'].iloc[-1]
    
    s_levels, r_levels = detect_support_resistance(m15)
    
    # === BUY SIGNAL ===
    bullish_conditions = [
        h4_trend == "bullish" and d1_bias == "bullish",                    # Higher TF alignment
        m5['ema_fast'].iloc[-1] > m5['ema_slow'].iloc[-1],                 # Trend on M5
        m1['ema_fast'].iloc[-1] > m1['ema_slow'].iloc[-1],                 # Short-term momentum
        m1['rsi'].iloc[-1] < 68 and m1['rsi'].iloc[-1] > 42,               # Healthy RSI
        m1['adx'].iloc[-1] > 22,                                            # Strong trend
        is_near_level(price, s_levels),                                     # At support
        price > m15['bb_lower'].iloc[-1]                                    # Not below Bollinger lower band
    ]
    
    if all(bullish_conditions):
        news_impact, event = is_high_impact_news()
        if not news_impact:
            return "BUY", 0.82
    
    # === SELL SIGNAL ===
    bearish_conditions = [
        h4_trend == "bearish" and d1_bias == "bearish",
        m5['ema_fast'].iloc[-1] < m5['ema_slow'].iloc[-1],
        m1['ema_fast'].iloc[-1] < m1['ema_slow'].iloc[-1],
        m1['rsi'].iloc[-1] > 32 and m1['rsi'].iloc[-1] < 58,
        m1['adx'].iloc[-1] > 22,
        is_near_level(price, r_levels),
        price < m15['bb_upper'].iloc[-1]
    ]
    
    if all(bearish_conditions):
        news_impact, event = is_high_impact_news()
        if not news_impact:
            return "SELL", 0.82
    
    return None, 0.0


def main():
    if not mt5.initialize():
        print("❌ MT5 initialization failed")
        return

    print("🚀 Gold Scalper Bot Started - Multi Timeframe")
    print(f"Symbol: {SYMBOL} | Risk: {RISK_PER_TRADE*100}% per trade")

    while True:
        try:
            current_time = datetime.now()
            print(f"[{current_time.strftime('%H:%M:%S')}] Checking signals...")

            data = get_multi_tf_data(mt5, SYMBOL, bars=400)
            signal, confidence = get_signal(data)

            if signal and confidence >= MIN_CONFIDENCE:
                account = mt5.account_info()
                if account is None:
                    print("❌ Could not get account info")
                    time.sleep(10)
                    continue

                # Simple lot size calculation (you can improve this)
                lot_size = round((account.balance * RISK_PER_TRADE) / (STOP_LOSS_PIPS * 10), 2)
                lot_size = max(0.01, min(lot_size, 5.0))  # Safety bounds

                tick = mt5.symbol_info_tick(SYMBOL)
                if tick is None:
                    time.sleep(5)
                    continue

                price = tick.ask if signal == "BUY" else tick.bid

                request = {
                    "action": mt5.TRADE_ACTION_DEAL,
                    "symbol": SYMBOL,
                    "volume": lot_size,
                    "type": mt5.ORDER_TYPE_BUY if signal == "BUY" else mt5.ORDER_TYPE_SELL,
                    "price": price,
                    "sl": price - STOP_LOSS_PIPS * 0.01 if signal == "BUY" else price + STOP_LOSS_PIPS * 0.01,
                    "tp": price + TAKE_PROFIT_PIPS * 0.01 if signal == "BUY" else price - TAKE_PROFIT_PIPS * 0.01,
                    "deviation": 15,
                    "magic": 987654,
                    "comment": "GoldScalper_MTF",
                    "type_time": mt5.ORDER_TIME_GTC,
                    "type_filling": mt5.ORDER_FILLING_IOC,
                }

                result = mt5.order_send(request)
                print(f"✅ {signal} ORDER SENT | Lots: {lot_size} | Confidence: {confidence:.2f}")

            time.sleep(60)  # Check every 60 seconds

        except Exception as e:
            print(f"❌ Error: {e}")
            time.sleep(10)


if __name__ == "__main__":
    main()