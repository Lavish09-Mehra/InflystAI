# ============================================================================
# market_watch_service.py
# This file builds the "Market Watch" panel:
#   - Top 5 gainers and top 5 losers for the selected period.
#   - Uses only a small declared list of stocks (our universe).
#   - Stores results in `market_watch_snapshots` so other users can reuse them.
# ============================================================================

import os
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.services import stock_service
from app.services.company_service import resolve_company
from database.playground import Company, MarketWatchSnapshot

# Default universe name. We save this name with each snapshot so we always
# know which list of stocks was used for the ranking.
DEFAULT_UNIVERSE = "NSE_WATCHLIST"

# Our declared stock universes.
# These are small fixed lists for now, NOT the entire market of each region.
WATCHLISTS: dict[str, list[str]] = {
    "NSE_WATCHLIST": [
        "RELIANCE.NS",
        "TCS.NS",
        "INFY.NS",
        "HDFCBANK.NS",
        "ICICIBANK.NS",
        "SBIN.NS",
        "BHARTIARTL.NS",
        "ITC.NS",
        "LT.NS",
        "HINDUNILVR.NS",
    ],
    "US_WATCHLIST": [
        "AAPL",
        "MSFT",
        "NVDA",
        "AMZN",
        "GOOGL",
        "META",
        "TSLA",
    ],
    "EU_WATCHLIST": [
        "SAP.DE",
        "ASML.AS",
        "MC.PA",
        "SIE.DE",
        "NESN.SW",
    ],
}

# Env variable name for each universe (optional comma-separated override).
UNIVERSE_ENV_VARS = {
    "NSE_WATCHLIST": "MARKET_WATCH_UNIVERSE",
    "US_WATCHLIST": "MARKET_WATCH_US_UNIVERSE",
    "EU_WATCHLIST": "MARKET_WATCH_EU_UNIVERSE",
}

# Cache lifetime for recent snapshots (prices can change during market hours).
# Old historical snapshots do not expire because past prices do not change.
SNAPSHOT_TTL = timedelta(minutes=15)

IST = ZoneInfo("Asia/Kolkata")


# ----------------------------------------------------------------------------
# 1. Define the declared universe
# ----------------------------------------------------------------------------
def get_universe(db: Session, universe: str = DEFAULT_UNIVERSE) -> list[str]:
    """
    Return the list of stock symbols we are allowed to rank.

    Supported universes: NSE_WATCHLIST, US_WATCHLIST, EU_WATCHLIST.
    Each list can be overridden with its env variable, for example:
        MARKET_WATCH_UNIVERSE="TCS.NS,INFY.NS,RELIANCE.NS"
        MARKET_WATCH_US_UNIVERSE="AAPL,MSFT,NVDA"
        MARKET_WATCH_EU_UNIVERSE="SAP.DE,ASML.AS,MC.PA"
    """
    base_list = WATCHLISTS.get(universe)
    if base_list is None:
        # Unknown universe name -> no symbols.
        return []

    env_name = UNIVERSE_ENV_VARS[universe]
    env_value = os.getenv(env_name)
    if env_value:
        raw_symbols = env_value.split(",")
    else:
        raw_symbols = base_list

    # Clean and remove duplicates while keeping the original order.
    seen: set[str] = set()
    symbols: list[str] = []
    for symbol in raw_symbols:
        cleaned = symbol.strip().upper()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            symbols.append(cleaned)

    return symbols


# ----------------------------------------------------------------------------
# 2. Calculate one stock's return for the selected period
# ----------------------------------------------------------------------------
def calculate_stock_return(
    db: Session,
    company: Company,
    start: date,
    end: date,
) -> dict[str, Any] | None:
    """
    Calculate how much one stock moved between start and end.
    Returns None if price data is missing or invalid.
    """
    try:
        history = stock_service.get_history(db, company.symbol, start, end)
    except HTTPException:
        # Provider timeout / rate limit / missing data for this symbol.
        # Skip this symbol instead of breaking the whole Market Watch panel.
        return None

    if not history:
        return None

    history = sorted(history, key=lambda item: item["date"])
    last_candle = history[-1]
    last_price = float(last_candle["close"])

    # Decide the starting price for the return calculation.
    if len(history) >= 2:
        # Normal multi-day range: compare first close to last close.
        start_price = float(history[0]["close"])
    else:
        # Single-day range has only one candle, so use the previous close.
        try:
            earlier = stock_service.get_history(
                db,
                company.symbol,
                last_candle["date"] - timedelta(days=10),
                last_candle["date"] - timedelta(days=1),
            )
        except HTTPException:
            earlier = []

        if earlier:
            start_price = float(earlier[-1]["close"])
        else:
            # No previous day data (e.g. newly listed stock).
            start_price = float(last_candle["open"])

    return_percent = stock_service.period_return_pct(start_price, last_price)
    if return_percent is None:
        return None

    change_points = last_price - start_price

    return {
        "symbol": company.symbol,
        "name": company.name,
        "exchange": company.exchange,
        "currency": company.currency,
        "start_price": round(start_price, 4),
        "end_price": round(last_price, 4),
        "last_price": round(last_price, 4),
        "change_points": round(change_points, 4),
        "change_percent": round(return_percent, 4),
        "return_percent": round(return_percent, 4),
        "as_of": last_candle["date"].isoformat(),
    }


# ----------------------------------------------------------------------------
# 3. Snapshot cache helpers
# ----------------------------------------------------------------------------
def get_cached_snapshot(
    db: Session,
    start: date,
    end: date,
    universe: str = DEFAULT_UNIVERSE,
) -> MarketWatchSnapshot | None:
    """
    Return a saved snapshot if it exists and is still fresh enough.
    Otherwise return None.
    """
    snapshot = (
        db.query(MarketWatchSnapshot)
        .filter(
            MarketWatchSnapshot.start_date == start,
            MarketWatchSnapshot.end_date == end,
            MarketWatchSnapshot.universe == universe,
        )
        .first()
    )
    if snapshot is None:
        return None

    today_ist = datetime.now(IST).date()

    # Old historical periods never change, so cached data is always fine.
    if end < today_ist - timedelta(days=3):
        return snapshot

    # Recent/today periods can change, so expire the cache after SNAPSHOT_TTL.
    created_at = snapshot.created_at
    if created_at is None:
        return None
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)

    if datetime.now(timezone.utc) - created_at <= SNAPSHOT_TTL:
        return snapshot

    return None


def save_snapshot(
    db: Session,
    start: date,
    end: date,
    universe: str,
    gainers: list[dict[str, Any]],
    losers: list[dict[str, Any]],
    source: str = "yfinance",
    _retry: bool = True,
) -> MarketWatchSnapshot:
    """
    Save or update the rankings for this (start, end, universe).
    One row per period+universe; never creates duplicates.
    """
    now = datetime.now(timezone.utc)

    snapshot = (
        db.query(MarketWatchSnapshot)
        .filter(
            MarketWatchSnapshot.start_date == start,
            MarketWatchSnapshot.end_date == end,
            MarketWatchSnapshot.universe == universe,
        )
        .first()
    )

    if snapshot is None:
        snapshot = MarketWatchSnapshot(
            start_date=start,
            end_date=end,
            universe=universe,
        )
        db.add(snapshot)

    snapshot.gainers = gainers
    snapshot.losers = losers
    snapshot.source = source
    snapshot.created_at = now

    try:
        db.commit()
    except IntegrityError:
        # Another request may have inserted the same snapshot at the same time.
        db.rollback()
        if _retry:
            return save_snapshot(
                db,
                start,
                end,
                universe,
                gainers,
                losers,
                source,
                _retry=False,
            )
        raise HTTPException(status_code=500, detail="Could not save market watch snapshot")

    db.refresh(snapshot)
    return snapshot


# ----------------------------------------------------------------------------
# 4. Compute gainers and losers for a period
# ----------------------------------------------------------------------------
def compute_movers(
    db: Session,
    start: date,
    end: date,
    universe: str = DEFAULT_UNIVERSE,
) -> dict[str, Any]:
    """
    Calculate returns for every stock in the universe and return
    the top 5 gainers and top 5 losers.
    """
    symbols = get_universe(db, universe)
    valid_movers: list[dict[str, Any]] = []
    unavailable: list[dict[str, Any]] = []

    for symbol in symbols:
        # Find the company row in our DB.
        company = db.query(Company).filter(Company.symbol == symbol).first()

        if company is None:
            # Company is not in our DB yet -> resolve it from provider.
            try:
                company = resolve_company(db, symbol)
            except HTTPException as exc:
                unavailable.append(
                    {"symbol": symbol, "reason": str(exc.detail)}
                )
                continue

        result = calculate_stock_return(db, company, start, end)
        if result is None:
            unavailable.append(
                {"symbol": symbol, "reason": "No complete price data"}
            )
            continue

        valid_movers.append(result)

    # Only positive movers belong in the gainers list.
    positive_movers = [
        item for item in valid_movers if item["return_percent"] > 0
    ]
    # Only negative movers belong in the losers list.
    negative_movers = [
        item for item in valid_movers if item["return_percent"] < 0
    ]

    # Highest return first for gainers.
    gainers = sorted(
        positive_movers,
        key=lambda item: item["return_percent"],
        reverse=True,
    )[:5]

    # Lowest (most negative) return first for losers.
    losers = sorted(
        negative_movers,
        key=lambda item: item["return_percent"],
    )[:5]

    # Add rank numbers (1..5) so the frontend can show them easily.
    gainers = [
        {**item, "rank": index + 1}
        for index, item in enumerate(gainers)
    ]
    losers = [
        {**item, "rank": index + 1}
        for index, item in enumerate(losers)
    ]

    return {
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "universe": universe,
        "gainers": gainers,
        "losers": losers,
        "unavailable": unavailable,
        "source": "yfinance",
        "as_of": datetime.now(timezone.utc).isoformat(),
    }


# ----------------------------------------------------------------------------
# 5. Main function used by /market
# ----------------------------------------------------------------------------
def _snapshot_to_response(
    snapshot: MarketWatchSnapshot,
    from_cache: bool,
) -> dict[str, Any]:
    """Convert a snapshot DB row into a plain response dict."""
    return {
        "universe": snapshot.universe,
        "start_date": snapshot.start_date.isoformat(),
        "end_date": snapshot.end_date.isoformat(),
        "gainers": snapshot.gainers or [],
        "losers": snapshot.losers or [],
        "unavailable": [],
        "source": snapshot.source or "yfinance",
        "as_of": snapshot.created_at.isoformat()
        if snapshot.created_at
        else None,
        "data_mode": "delayed",
        "from_cache": from_cache,
    }


def get_market_watch(
    db: Session,
    start: date,
    end: date,
    universe: str = DEFAULT_UNIVERSE,
) -> dict[str, Any]:
    """
    Get Market Watch data for a period.
    First checks the snapshot cache, then computes and saves if needed.
    """
    cached = get_cached_snapshot(db, start, end, universe)
    if cached is not None:
        return _snapshot_to_response(cached, from_cache=True)

    result = compute_movers(db, start, end, universe)

    # If every symbol failed and we have no movers at all, report a clean error
    # instead of pretending there were no gainers or losers.
    if (
        not result["gainers"]
        and not result["losers"]
        and result["unavailable"]
    ):
        raise HTTPException(
            status_code=502,
            detail="Could not fetch market data for the selected universe",
        )

    snapshot = save_snapshot(
        db,
        start,
        end,
        universe,
        result["gainers"],
        result["losers"],
        source=result["source"],
    )

    response = _snapshot_to_response(snapshot, from_cache=False)
    response["unavailable"] = result["unavailable"]
    return response
