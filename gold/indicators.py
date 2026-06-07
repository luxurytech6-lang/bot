import pandas as pd
import pandas_ta as ta

def get_multi_tf_data(mt5, symbol, bars=500):
    data = {}
    for tf_name, tf in TIMEFRAMES.items():
        rates = mt5.copy_rates_from_pos(symbol, tf, 0, bars)
        df = pd.DataFrame(rates)
        df['time'] = pd.to_datetime(df['time'], unit='s')
        df.set_index('time', inplace=True)
        data[tf_name] = df
    return data

def analyze_indicators(df):
    # Trend
    df['ema_fast'] = ta.ema(df['close'], length=9)
    df['ema_slow'] = ta.ema(df['close'], length=21)
    df['sma_50'] = ta.sma(df['close'], length=50)
    
    # Momentum
    df['rsi'] = ta.rsi(df['close'], length=14)
    df['macd'] = ta.macd(df['close'])['MACD_12_26_9']
    df['adx'] = ta.adx(df['high'], df['low'], df['close'])['ADX_14']
    
    # Volatility
    df['bb_upper'], df['bb_middle'], df['bb_lower'] = ta.bbands(df['close']).iloc[:, :3].T.values
    
    # Higher TF trend filter (example: use H1 on M5)
    return df

def get_trend_bias(data):
    """Higher TF trend alignment"""
    h4 = data['h4']
    d1 = data['d1']
    
    h4_trend = "bullish" if h4['ema_fast'].iloc[-1] > h4['ema_slow'].iloc[-1] else "bearish"
    d1_bias = "bullish" if d1['close'].iloc[-1] > d1['sma_50'].iloc[-1] else "bearish"
    
    return h4_trend, d1_bias