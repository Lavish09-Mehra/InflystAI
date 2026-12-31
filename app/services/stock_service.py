# ============================================================================
# stock_service.py
# This file handles:
#   1. Turning a user timeline (1d, 7d, ...) into real dates.
#   2. Getting historical price candles from our DB or from the provider.
#   3. Saving provider candles into the `stock_prices` table (cache).
#   4. Building the latest quote (price, change, day open/high/low, etc.).
# ============================================================================

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.providers.market_data.base import ProviderError
from app.providers.market_data.yfinance_provider import YFinanceProvider
from database.playground import Company, StockPrice
from Models.market import TimelinePreset

# One shared provider object, same pattern as company_service.py.
_provider = YFinanceProvider()

# India market timezone (used to know "today" and market open/closed).
IST = ZoneInfo("Asia/Kolkata")

# How long we trust cached candles before asking the provider again.
CACHE_TTL = timedelta(minutes=15)

# Approximate normal market hours for some exchanges.
# Format: exchange name -> (timezone, open time, close time).
# Holiday calendars are NOT included here, so this is only an approximation.
MARKET_HOURS: dict[str, tuple[str, time, time]] = {
    "NSE": ("Asia/Kolkata", time(9, 15), time(15, 30)),
    "BSE": ("Asia/Kolkata", time(9, 15), time(15, 30)),
    "NYSE": ("America/New_York", time(9, 30), time(16, 0)),
    "NASDAQ": ("America/New_York", time(9, 30), time(16, 0)),
    "NYSE American": ("America/New_York", time(9, 30), time(16, 0)),
    "NYSE Arca": ("America/New_York", time(9, 30), time(16, 0)),
    "LSE": ("Europe/London", time(8, 0), time(16, 30)),
    "XETRA": ("Europe/Berlin", time(9, 0), time(17, 30)),
    "Frankfurt": ("Europe/Berlin", time(9, 0), time(17, 30)),
    "Euronext Paris": ("Europe/Paris", time(9, 0), time(17, 30)),
    "Euronext Amsterdam": ("Europe/Paris", time(9, 0), time(17, 30)),
    "Euronext Brussels": ("Europe/Paris", time(9, 0), time(17, 30)),
    "Euronext Lisbon": ("Europe/Lisbon", time(8, 0), time(16, 30)),
    "Borsa Italiana": ("Europe/Rome", time(9, 0), time(17, 30)),
    "BME Madrid": ("Europe/Madrid", time(9, 0), time(17, 30)),
    "Nasdaq Stockholm": ("Europe/Stockholm", time(9, 0), time(17, 30)),
    "Oslo Bors": ("Europe/Oslo", time(9, 0), time(16, 30)),
    "Nasdaq Copenhagen": ("Europe/Copenhagen", time(9, 0), time(17, 0)),
    "Nasdaq Helsinki": ("Europe/Helsinki", time(9, 0), time(17, 30)),
    "SIX Swiss": ("Europe/Zurich", time(9, 0), time(17, 30)),
    "Wiener Borse": ("Europe/Vienna", time(9, 0), time(17, 30)),
    "Warsaw": ("Europe/Warsaw", time(9, 0), time(17, 0)),
    "Athens": ("Europe/Athens", time(10, 15), time(17, 20)),
}


# ----------------------------------------------------------------------------
# 1. Timeline / date helpers
# ----------------------------------------------------------------------------
def resolve_date_range(
    timeline: TimelinePreset | None,
    start: date | None,
    end: date | None,
) -> tuple[date, date]:
    """
    Turn the user's timeline into a (start_date, end_date) pair.
    Both dates are inclusive.
    """
    # Custom range: both dates must be present.
    if start is not None or end is not None:
        if start is None or end is None:
            raise HTTPException(
                status_code=422,
                detail="Both 'start' and 'end' are required for a custom range",
            )
        if start > end:
            raise HTTPException(
                status_code=422,
                detail="'start' must be on or before 'end'",
            )
        return start, end

    # No timeline given -> default to 1 day.
    if timeline is None:
        timeline = "1d"

    # "Today" according to Indian market time.
    today = datetime.now(IST).date()

    if timeline == "1d":
        start_date = today
    elif timeline == "7d":
        # 7 days including today -> 6 days back.
        start_date = today - timedelta(days=6)
    elif timeline == "1m":
        start_date = today - relativedelta(months=1)
    elif timeline == "3m":
        start_date = today - relativedelta(months=3)
    elif timeline == "1y":
        start_date = today - relativedelta(years=1)
    elif timeline == "max":
        # Old enough to cover all normal market history.
        start_date = date(1990, 1, 1)
    else:
        raise HTTPException(
            status_code=422,
            detail=f"Unsupported timeline: {timeline}",
        )

    return start_date, today


def is_market_open(
    exchange: str | None = "NSE",
    now: datetime | None = None,
) -> bool | None:
    """
    Check if the market is probably open right now.
    Returns True/False, or None if we don't know this exchange's hours.
    Holidays are not handled yet.
    """
    if exchange is None:
        return None

    hours = MARKET_HOURS.get(exchange)
    if hours is None:
        return None

    tz_name, open_time, close_time = hours
    tz = ZoneInfo(tz_name)

    if now is None:
        current = datetime.now(tz)
    elif now.tzinfo is None:
        # If caller gives a naive datetime, assume it is in exchange time.
        current = now.replace(tzinfo=tz)
    else:
        current = now.astimezone(tz)

    # Markets are normally closed on Saturday (5) and Sunday (6).
    if current.weekday() >= 5:
        return False

    return open_time <= current.time() <= close_time


# ----------------------------------------------------------------------------
# 2. Read cached prices from our database
# ----------------------------------------------------------------------------
def get_cached_prices(
    db: Session,
    symbol: str,
    start: date,
    end: date,
) -> list[StockPrice]:
    """Return saved price rows for this symbol and date range (oldest first)."""
    symbol = symbol.strip().upper()
    return (
        db.query(StockPrice)
        .filter(
            StockPrice.symbol == symbol,
            StockPrice.date >= start,
            StockPrice.date <= end,
        )
        .order_by(StockPrice.date.asc())
        .all()
    )


# ----------------------------------------------------------------------------
# 3. Ask the provider for candles and clean them up
# ----------------------------------------------------------------------------
def fetch_history_from_provider(
    symbol: str,
    start: date,
    end: date,
    interval: str = "1d",
) -> list[dict[str, Any]]:
    """
    Get candles from yfinance and return only valid ones.
    Bad candles are skipped instead of failing the whole request.
    """
    try:
        raw_candles = _provider.get_history(symbol, start, end, interval)
    except ProviderError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Market data provider unavailable: {exc}",
        ) from exc

    clean_candles: list[dict[str, Any]] = []

    for candle in raw_candles:
        try:
            candle_date = candle["date"]
            if isinstance(candle_date, datetime):
                candle_date = candle_date.date()
            elif isinstance(candle_date, str):
                candle_date = date.fromisoformat(candle_date[:10])

            open_price = float(candle["open"])
            high_price = float(candle["high"])
            low_price = float(candle["low"])
            close_price = float(candle["close"])

            # Prices must be positive numbers.
            if min(open_price, high_price, low_price, close_price) <= 0:
                continue

            # Basic OHLC sanity checks.
            if high_price < max(open_price, low_price, close_price):
                continue
            if low_price > min(open_price, high_price, close_price):
                continue

            volume_value = candle.get("volume")
            volume = None if volume_value is None else int(volume_value)
            if volume is not None and volume < 0:
                continue

            clean_candles.append(
                {
                    "date": candle_date,
                    "open": open_price,
                    "high": high_price,
                    "low": low_price,
                    "close": close_price,
                    "volume": volume,
                }
            )
        except (KeyError, TypeError, ValueError):
            # Skip a broken candle; keep the rest.
            continue

    clean_candles.sort(key=lambda item: item["date"])
    return clean_candles


# ----------------------------------------------------------------------------
# 4. Save candles into the database (insert or update)
# ----------------------------------------------------------------------------
def save_prices(
    db: Session,
    symbol: str,
    candles: list[dict[str, Any]],
    _retry: bool = True,
) -> int:
    """
    Save candles into `stock_prices`.
    If a (symbol, date) row already exists, update it instead of adding a duplicate.
    Returns how many candles were saved.
    """
    if not candles:
        return 0

    symbol = symbol.strip().upper()
    dates = [candle["date"] for candle in candles]

    existing_rows = (
        db.query(StockPrice)
        .filter(StockPrice.symbol == symbol, StockPrice.date.in_(dates))
        .all()
    )
    rows_by_date = {row.date: row for row in existing_rows}

    now = datetime.now(timezone.utc)

    for candle in candles:
        row = rows_by_date.get(candle["date"])
        if row is None:
            row = StockPrice(symbol=symbol, date=candle["date"])
            db.add(row)

        row.open = candle["open"]
        row.high = candle["high"]
        row.low = candle["low"]
        row.close = candle["close"]
        row.volume = candle["volume"]
        row.source = "yfinance"
        row.fetched_at = now

    try:
        db.commit()
    except IntegrityError:
        # Another request may have inserted the same rows at the same time.
        db.rollback()
        if _retry:
            return save_prices(db, symbol, candles, _retry=False)
        raise HTTPException(status_code=500, detail="Could not save price data")

    return len(candles)


def _price_row_to_dict(row: StockPrice) -> dict[str, Any]:
    """Convert a StockPrice DB row into a plain dict for the API."""
    return {
        "date": row.date,
        "open": float(row.open),
        "high": float(row.high),
        "low": float(row.low),
        "close": float(row.close),
        "volume": int(row.volume) if row.volume is not None else 0,
    }


# ----------------------------------------------------------------------------
# 5. Get history using cache first, provider only when needed
# ----------------------------------------------------------------------------
def get_history(
    db: Session,
    symbol: str,
    start: date,
    end: date,
    interval: str = "1d",
) -> list[dict[str, Any]]:
    """
    Return historical candles for symbol between start and end (both inclusive).
    First checks the database; fetches from the provider if data is missing or old.
    """
    if interval != "1d":
        raise HTTPException(
            status_code=422,
            detail="Only daily interval ('1d') is supported for now",
        )

    symbol = symbol.strip().upper()
    now_utc = datetime.now(timezone.utc)
    today_ist = datetime.now(IST).date()

    cached = get_cached_prices(db, symbol, start, end)

    # Decide if we need to call the provider.
    needs_fetch = not cached

    # For recent or future ranges, cached data can become stale, so refresh it
    # if the last fetch was longer than CACHE_TTL ago.
    if cached and end >= today_ist - timedelta(days=3):
        fetched_times = [
            row.fetched_at for row in cached if row.fetched_at is not None
        ]
        if not fetched_times:
            needs_fetch = True
        else:
            latest_fetch = max(fetched_times)
            if latest_fetch.tzinfo is None:
                latest_fetch = latest_fetch.replace(tzinfo=timezone.utc)
            if now_utc - latest_fetch > CACHE_TTL:
                needs_fetch = True

    if needs_fetch:
        actual_fetch_start = start
        candles = fetch_history_from_provider(symbol, start, end, interval)

        # Special case: "today" may be a weekend or holiday, so no candle
        # exists for today. Look back a few days and use the latest trading day.
        if not candles and start == end:
            lookback_start = start - timedelta(days=7)
            candles = fetch_history_from_provider(
                symbol, lookback_start, end, interval
            )
            if candles:
                actual_fetch_start = lookback_start

        if candles:
            save_prices(db, symbol, candles)
            cached = get_cached_prices(db, symbol, start, end)

            # If the requested single day had no trading, return the most
            # recent candle found in the lookback window instead of nothing.
            if not cached and actual_fetch_start < start:
                recent = get_cached_prices(db, symbol, actual_fetch_start, end)
                if recent:
                    cached = [recent[-1]]
        elif not cached:
            raise HTTPException(
                status_code=404,
                detail=f"No price data found for {symbol}",
            )

    if not cached:
        raise HTTPException(
            status_code=404,
            detail=f"No price data found for {symbol}",
        )

    return [_price_row_to_dict(row) for row in cached]


# ----------------------------------------------------------------------------
# 6. Build the latest quote from candles
# ----------------------------------------------------------------------------
def build_quote(
    db: Session,
    company: Company,
    history: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """
    Build the latest price/change information from the candle list.
    Returns None if there are no candles.
    """
    if not history:
        return None

    history = sorted(history, key=lambda item: item["date"])
    last = history[-1]

    last_price = float(last["close"])
    day_open = float(last["open"])
    day_high = float(last["high"])
    day_low = float(last["low"])
    volume = int(last["volume"]) if last.get("volume") is not None else 0

    # Previous close: usually the candle before the last one.
    previous_close: float | None = None
    if len(history) >= 2:
        previous_close = float(history[-2]["close"])
    else:
        # For a 1-day range we only have one candle, so fetch the day before
        # to calculate a real previous close.
        try:
            earlier = get_history(
                db,
                company.symbol,
                last["date"] - timedelta(days=10),
                last["date"] - timedelta(days=1),
            )
            if earlier:
                previous_close = float(earlier[-1]["close"])
        except HTTPException:
            # No earlier data available (for example, a newly listed stock).
            previous_close = None

    # Final fallback: use the day's open as previous close.
    if previous_close is None or previous_close <= 0:
        previous_close = day_open

    change_points = last_price - previous_close
    change_percent = (
        (change_points / previous_close) * 100 if previous_close else None
    )

    market_open = is_market_open(company.exchange)
    if market_open is None:
        market_status = "unknown"
    else:
        market_status = "open" if market_open else "closed"

    return {
        "last_price": round(last_price, 4),
        "previous_close": round(previous_close, 4),
        "change_points": round(change_points, 4),
        "change_percent": round(change_percent, 4)
        if change_percent is not None
        else None,
        "day_open": round(day_open, 4),
        "day_high": round(day_high, 4),
        "day_low": round(day_low, 4),
        "volume": volume,
        "currency": company.currency,
        "exchange": company.exchange,
        "as_of": last["date"].isoformat(),
        "source": company.source or "yfinance",
        # yfinance is not real-time, so we label it as delayed.
        "data_mode": "delayed",
        "market_status": market_status,
    }


# ----------------------------------------------------------------------------
# 7. Shared calculation (also used by market_watch_service later)
# ----------------------------------------------------------------------------
def period_return_pct(
    start_price: float | None,
    end_price: float | None,
) -> float | None:
    """Calculate percentage return between two prices."""
    if start_price is None or end_price is None or start_price == 0:
        return None
    return ((end_price - start_price) / start_price) * 100
