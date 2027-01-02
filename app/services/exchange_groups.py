# ============================================================================
# exchange_groups.py
# Shared exchange groupings used by Market Watch and benchmark selection.
# Kept in a small module so services can import these without circular imports.
# ============================================================================

INDIA_EXCHANGES = {"NSE", "BSE"}

US_EXCHANGES = {
    "NYSE",
    "NASDAQ",
    "NYSE American",
    "NYSE Arca",
}

EUROPE_EXCHANGES = {
    "LSE",
    "XETRA",
    "Frankfurt",
    "Euronext Paris",
    "Euronext Amsterdam",
    "Euronext Brussels",
    "Euronext Lisbon",
    "Borsa Italiana",
    "BME Madrid",
    "Nasdaq Stockholm",
    "Oslo Bors",
    "Nasdaq Copenhagen",
    "Nasdaq Helsinki",
    "SIX Swiss",
    "Wiener Borse",
    "Warsaw",
    "Athens",
}
