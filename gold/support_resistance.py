def detect_support_resistance(df, window=20, tolerance=0.001):
    """Simple fractal-based S/R detection"""
    supports = []
    resistances = []
    
    for i in range(window, len(df) - window):
        # Local min (support)
        if df['low'].iloc[i] == df['low'].iloc[i-window:i+window+1].min():
            supports.append(df['low'].iloc[i])
        # Local max (resistance)
        if df['high'].iloc[i] == df['high'].iloc[i-window:i+window+1].max():
            resistances.append(df['high'].iloc[i])
    
    # Cluster similar levels
    def cluster_levels(levels, tol=tolerance):
        clustered = []
        for level in sorted(levels):
            if not clustered or abs(level - clustered[-1]) / clustered[-1] > tol:
                clustered.append(level)
        return clustered[-5:]  # Last 5 relevant levels
    
    return cluster_levels(supports), cluster_levels(resistances)