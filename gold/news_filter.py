import requests

def is_high_impact_news():
    # Example with a public API or placeholder
    try:
        # Replace with actual API (e.g., https://api.tradingeconomics.com/calendar)
        response = requests.get("https://api.example.com/calendar?currency=USD")
        events = response.json()
        for event in events[:10]:  # Next few hours
            if event.get('impact') in ['HIGH', 3] and 'USD' in event.get('country', ''):
                return True, event.get('event')
        return False, None
    except:
        return False, None  # Fail safe: assume no news