# ============================================================================
# market_service.py
# Orchestrator for POST /market.
# It does not talk to providers or do heavy calculations itself.
# It calls company_service, stock_service and market_watch_service in order
# and combines their results into one dashboard response.
# ============================================================================

from datetime import date
from typing import Any

from fastapi import HTTPException
from sqlalchemy.orm import Session

from Models.market import MarketRequest
from app.services import company_service, market_watch_service, stock_service
from database.playground import Company

# ----------------------------------------------------------------------------
# Exchange groups: used to pick the correct Market Watch universe.
# These are display names stored in companies.exchange (see yfinance_provider).
# ----------------------------------------------------------------------------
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


# ----------------------------------------------------------------------------
# Helper: choose which Market Watch universe matches the company's exchange
# ----------------------------------------------------------------------------
def choose_universe(company: Company) -> str:
    """
    Pick the Market Watch watchlist that matches the company's exchange.

    - NSE / BSE -> NSE_WATCHLIST
    - NYSE / NASDAQ / NYSE American / NYSE Arca -> US_WATCHLIST
    - Known European exchanges -> EU_WATCHLIST
    - Any unknown/missing exchange falls back to DEFAULT_UNIVERSE (NSE) so the
      response always has a valid declared universe. We return the name in the
      response, so the UI never claims it is the "whole market".
    """
    # Normalize the exchange string so small spelling/case differences still match.
    exchange = (company.exchange or "").strip()

    if exchange.upper() in {name.upper() for name in INDIA_EXCHANGES}:
        return "NSE_WATCHLIST"
    if exchange.upper() in {name.upper() for name in US_EXCHANGES}:
        return "US_WATCHLIST"
    if exchange.upper() in {name.upper() for name in EUROPE_EXCHANGES}:
        return "EU_WATCHLIST"

    # Unknown or missing exchange: use the default declared universe.
    return market_watch_service.DEFAULT_UNIVERSE


# ----------------------------------------------------------------------------
# Helper: convert a Company DB row into a response dict
# ----------------------------------------------------------------------------
def company_to_dict(company: Company) -> dict[str, Any]:
    """Return only the company fields the frontend needs (no internal DB fields)."""
    return {
        "symbol": company.symbol,
        "name": company.name,
        "exchange": company.exchange,
        "sector": company.sector,
        "industry": company.industry,
        "currency": company.currency,
        "source": company.source,
    }


# ----------------------------------------------------------------------------
# Helper: convert history rows (from stock_service.get_history) for the chart
# ----------------------------------------------------------------------------
def serialize_candles(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Convert candle dicts into JSON-friendly dicts.

    stock_service returns `date` as a datetime.date object. JSON cannot encode
    that directly, so we convert it to an ISO string like "2026-01-02".
    """
    candles: list[dict[str, Any]] = []
    for item in history:
        candle_date = item["date"]

        # Be defensive: stock_service already returns date objects, but if a
        # caller passes a datetime or string, handle it too.
        if isinstance(candle_date, date):
            date_value = candle_date.isoformat()
        else:
            date_value = str(candle_date)

        candles.append(
            {
                "date": date_value,
                "open": item["open"],
                "high": item["high"],
                "low": item["low"],
                "close": item["close"],
                "volume": item.get("volume"),
            }
        )
    return candles


# ----------------------------------------------------------------------------
# Main function: build_market_dashboard(db, payload)
# ----------------------------------------------------------------------------
def build_market_dashboard(
    db: Session,
    payload: MarketRequest,
) -> dict[str, Any]:
    """
    Build the combined dashboard response for POST /market.

    Step by step:
      1. Resolve the company from the query (local DB first, provider fallback).
      2. Turn the timeline / custom dates into a start and end date.
      3. Load candles from cache or provider via stock_service.
      4. Build the latest quote from those same candles.
      5. Pick the Market Watch universe for the company's exchange.
      6. Load Market Watch gainers/losers for the same date range.
      7. Return one JSON-friendly dictionary for the frontend.
    """
    # 1. Company resolution.
    # This may raise HTTPException 404/409/422/502; let FastAPI return those.
    company = company_service.resolve_company(db, payload.query)

    # 2. Timeline -> (start_date, end_date). Defaults to "1d" when None.
    start_date, end_date = stock_service.resolve_date_range(
        payload.timeline, payload.start, payload.end
    )

    # 3. Historical candles (oldest -> newest). Raises 404/502/422 on failure.
    history = stock_service.get_history(
        db, company.symbol, start_date, end_date
    )

    # 4. Latest quote built from the same candles.
    # build_quote returns None if history is empty. get_history raises 404
    # instead of returning an empty list, so this is mostly a safety guard.
    quote = stock_service.build_quote(db, company, history)

    # 5. Choose which declared watchlist matches this company's exchange.
    universe = choose_universe(company)

    # 6. Market Watch for the same period. If it fails (for example provider
    # limits while computing every watchlist stock), we keep the chart and
    # quote working and report the failure in `market_watch_error`.
    market_watch: dict[str, Any] | None
    market_watch_error: str | None = None
    try:
        market_watch = market_watch_service.get_market_watch(
            db, start_date, end_date, universe
        )
    except HTTPException as exc:
        market_watch = None
        market_watch_error = str(exc.detail)

    # 7. Combined response.
    return {
        "query": payload.query,
        "company": company_to_dict(company),
        "timeline": {
            "preset": payload.timeline,  # None for a custom start/end range
            "start": start_date.isoformat(),
            "end": end_date.isoformat(),
        },
        "quote": quote,
        "chart": serialize_candles(history),
        "market_watch": market_watch,
        "market_watch_error": market_watch_error,
        "data_mode": "delayed",  # yfinance is delayed, not real-time
        "source": company.source or "yfinance",
        "as_of": quote["as_of"] if quote else None,
    }


# ----------------------------------------------------------------------------
# Optional future helper: get_dashboard_context(...)
# ----------------------------------------------------------------------------
# If later you want to reuse the same data for another endpoint or AI analysis,
# you can make a helper that returns a typed result object containing
# company, timeline, history and quote. For now a plain dict is enough and
# matches the current response shape you will add a Pydantic model for later.
