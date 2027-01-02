# ============================================================================
# financial_service.py
# Handles company financial statements:
#   - income statement / earnings
#   - cash flow statement
#   - balance sheet
#
# Financial statements are reported periodically (quarterly or annual), not
# every day. This service:
#   1. Resolves the company.
#   2. Checks `financial_statements` table for cached data.
#   3. Fetches from the provider if missing or stale.
#   4. Saves normalized statements into PostgreSQL for reuse.
#   5. Returns a clean JSON-friendly response.
#
# The route handlers should stay thin and call functions from this file.
# ============================================================================

import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.providers.market_data.base import ProviderError
from app.providers.market_data.yfinance_provider import YFinanceProvider
from app.services import company_service
from database.playground import Company, FinancialStatement

# One shared provider object, same pattern as the other service files.
_provider = YFinanceProvider()

# Supported values for FinancialStatement.statement_type
# (also enforced by the database CheckConstraint):
#   "income" | "cash_flow" | "balance_sheet"
StatementType = Literal["income", "cash_flow", "balance_sheet"]

# Supported values for FinancialStatement.period_type
# (also enforced by the database CheckConstraint):
#   "quarterly" | "annual"
PeriodType = Literal["quarterly", "annual"]

VALID_STATEMENT_TYPES = {"income", "cash_flow", "balance_sheet"}
VALID_PERIOD_TYPES = {"quarterly", "annual"}

# Financial reports change rarely, so cached rows can be trusted for 7 days.
# If older than this, we try to refresh from the provider.
CACHE_MAX_AGE_DAYS = 7

# Never return an unbounded list of periods to the API.
MAX_STATEMENTS_LIMIT = 20


# ----------------------------------------------------------------------------
# 1. Cache freshness helper
# ----------------------------------------------------------------------------
def is_statement_stale(
    row: FinancialStatement,
    max_age_days: int = CACHE_MAX_AGE_DAYS,
) -> bool:
    """
    Return True if this cached statement row is old enough to refresh.
    We compare `fetched_at` with the current UTC time.
    """
    fetched_at = row.fetched_at
    if fetched_at is None:
        return True

    # PostgreSQL rows can be timezone-naive depending on the driver/config.
    if fetched_at.tzinfo is None:
        fetched_at = fetched_at.replace(tzinfo=timezone.utc)

    return datetime.now(timezone.utc) - fetched_at > timedelta(
        days=max_age_days
    )


# ----------------------------------------------------------------------------
# 2. Read cached statements from PostgreSQL
# ----------------------------------------------------------------------------
def get_cached_statements(
    db: Session,
    symbol: str,
    statement_type: StatementType,
    period_type: PeriodType,
    limit: int = 8,
) -> list[FinancialStatement]:
    """
    Return saved financial statements for this symbol/type/period_type,
    newest reporting period first.
    """
    symbol = symbol.strip().upper()

    return (
        db.query(FinancialStatement)
        .filter(
            FinancialStatement.symbol == symbol,
            FinancialStatement.statement_type == statement_type,
            FinancialStatement.period_type == period_type,
        )
        .order_by(FinancialStatement.period_end.desc())
        .limit(limit)
        .all()
    )


# ----------------------------------------------------------------------------
# 3. Fetch statements from provider
# ----------------------------------------------------------------------------
def fetch_statements_from_provider(
    symbol: str,
    statement_type: StatementType,
    period_type: PeriodType,
) -> list[dict[str, Any]]:
    """
    Ask the provider for normalized statements and convert provider errors
    into a clean HTTP 502 error.
    """
    try:
        return _provider.get_financials(
            symbol, statement_type, period_type
        )
    except ProviderError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Financial data provider unavailable: {exc}",
        ) from exc


# ----------------------------------------------------------------------------
# 4. Small normalization helpers
# ----------------------------------------------------------------------------
def _coerce_date(value: Any) -> date | None:
    """Convert date/datetime/ISO string to a plain date (or None if invalid)."""
    try:
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _clean_data(data: Any) -> dict[str, Any]:
    """
    Make statement data safe for JSONB:
    - only keep a plain dict
    - replace NaN/Infinity floats with None (JSON cannot store them)
    """
    if not isinstance(data, dict):
        return {}

    cleaned: dict[str, Any] = {}
    for key, value in data.items():
        if isinstance(value, float) and (
            math.isnan(value) or math.isinf(value)
        ):
            value = None
        cleaned[str(key)] = value
    return cleaned


# ----------------------------------------------------------------------------
# 5. Save statements into PostgreSQL (insert or update)
# ----------------------------------------------------------------------------
def save_statements(
    db: Session,
    symbol: str,
    statement_type: StatementType,
    period_type: PeriodType,
    statements: list[dict[str, Any]],
    source: str = "yfinance",
    _retry: bool = True,
) -> int:
    """
    Save or update statements in `financial_statements`.

    The table has a unique constraint on
    (symbol, statement_type, period_type, period_end), so one period can only
    appear once. Existing rows are updated instead of duplicated because the
    provider may revise reported numbers later.
    """
    symbol = symbol.strip().upper()

    # Normalize incoming records first so invalid records can be skipped.
    normalized: list[dict[str, Any]] = []
    for statement in statements:
        period_end = _coerce_date(statement.get("period_end"))
        if period_end is None:
            continue

        data = _clean_data(statement.get("data"))
        if not data or all(value is None for value in data.values()):
            # This period has no usable metrics; do not store an empty row.
            continue

        normalized.append(
            {
                "period_end": period_end,
                "reported_at": _coerce_date(statement.get("reported_at")),
                "currency": statement.get("currency") or "INR",
                "data": data,
            }
        )

    if not normalized:
        return 0

    period_ends = list({item["period_end"] for item in normalized})

    existing_rows = (
        db.query(FinancialStatement)
        .filter(
            FinancialStatement.symbol == symbol,
            FinancialStatement.statement_type == statement_type,
            FinancialStatement.period_type == period_type,
            FinancialStatement.period_end.in_(period_ends),
        )
        .all()
    )
    rows_by_period = {row.period_end: row for row in existing_rows}

    now = datetime.now(timezone.utc)
    saved_count = 0

    for item in normalized:
        period_end = item["period_end"]
        row = rows_by_period.get(period_end)

        if row is None:
            row = FinancialStatement(
                symbol=symbol,
                statement_type=statement_type,
                period_type=period_type,
                period_end=period_end,
            )
            db.add(row)
            rows_by_period[period_end] = row

        row.reported_at = item["reported_at"]
        row.currency = item["currency"]
        row.data = item["data"]
        row.source = source
        row.fetched_at = now
        saved_count += 1

    try:
        db.commit()
    except IntegrityError:
        # Another request may have inserted the same period at the same time.
        db.rollback()
        if _retry:
            return save_statements(
                db,
                symbol,
                statement_type,
                period_type,
                statements,
                source,
                _retry=False,
            )
        raise HTTPException(
            status_code=500,
            detail="Could not save financial statements",
        )

    return saved_count


# ----------------------------------------------------------------------------
# 6. Convert a DB row into a response dict
# ----------------------------------------------------------------------------
def _row_to_dict(row: FinancialStatement) -> dict[str, Any]:
    return {
        "period_end": row.period_end.isoformat(),
        "reported_at": row.reported_at.isoformat()
        if row.reported_at
        else None,
        "currency": row.currency,
        "data": row.data or {},
        "source": row.source,
        "fetched_at": row.fetched_at.isoformat()
        if row.fetched_at
        else None,
    }


# ----------------------------------------------------------------------------
# 7. Main function: get_financials(...)
# ----------------------------------------------------------------------------
def get_financials(
    db: Session,
    query: str,
    statement_type: StatementType = "income",
    period_type: PeriodType = "annual",
    limit: int = 8,
) -> dict[str, Any]:
    """
    Get financial statements for a company by name or symbol.

    Flow:
      1. Validate statement_type / period_type / limit.
      2. Resolve the company.
      3. Return fresh cached rows if available.
      4. Otherwise fetch from provider, save to DB, and return stored rows.
    """
    # Validate runtime input even though Pydantic also checks it at the route.
    if statement_type not in VALID_STATEMENT_TYPES:
        raise HTTPException(
            status_code=422,
            detail=(
                "statement_type must be one of: "
                "income, cash_flow, balance_sheet"
            ),
        )

    if period_type not in VALID_PERIOD_TYPES:
        raise HTTPException(
            status_code=422,
            detail="period_type must be one of: quarterly, annual",
        )

    if limit < 1:
        raise HTTPException(
            status_code=422,
            detail="limit must be at least 1",
        )
    limit = min(limit, MAX_STATEMENTS_LIMIT)

    # Resolve company (local DB first, provider fallback).
    # Let its 404/409/422/502 errors bubble up.
    company: Company = company_service.resolve_company(db, query)

    cached = get_cached_statements(
        db, company.symbol, statement_type, period_type, limit
    )

    # Use cache when rows exist and the newest one is still fresh.
    used_cache = bool(cached) and not is_statement_stale(cached[0])

    if not used_cache:
        try:
            fetched = fetch_statements_from_provider(
                company.symbol, statement_type, period_type
            )
        except HTTPException:
            # If refresh fails but we have older cached rows, keep serving
            # them instead of failing the whole financials panel.
            if not cached:
                raise
            fetched = []

        if fetched:
            # Provider may omit currency; fall back to the company currency.
            for record in fetched:
                if not record.get("currency"):
                    record["currency"] = company.currency or "INR"

            save_statements(
                db,
                company.symbol,
                statement_type,
                period_type,
                fetched,
                source="yfinance",
            )

            # Re-read from DB so the response always reflects stored data.
            cached = get_cached_statements(
                db, company.symbol, statement_type, period_type, limit
            )
        elif cached:
            # Provider returned nothing, but stale cached data still exists.
            used_cache = True
        else:
            raise HTTPException(
                status_code=404,
                detail=f"No financial data found for {company.symbol}",
            )

    statements = [_row_to_dict(row) for row in cached]

    # `as_of` shows when the displayed statements were last fetched.
    fetched_times = [
        row.fetched_at for row in cached if row.fetched_at is not None
    ]
    if fetched_times:
        latest_fetch = max(fetched_times)
        if latest_fetch.tzinfo is None:
            latest_fetch = latest_fetch.replace(tzinfo=timezone.utc)
        as_of = latest_fetch.isoformat()
    else:
        as_of = datetime.now(timezone.utc).isoformat()

    return {
        "symbol": company.symbol,
        "name": company.name,
        "exchange": company.exchange,
        "statement_type": statement_type,
        "period_type": period_type,
        "statements": statements,
        "from_cache": used_cache,
        "source": company.source or "yfinance",
        # Statements are periodic reports, not live market prices.
        "data_mode": "reported",
        "as_of": as_of,
    }


# ----------------------------------------------------------------------------
# 8. Optional helper: calculate free cash flow from components
# ----------------------------------------------------------------------------
def calculate_free_cash_flow(
    operating_cash_flow: float | None,
    capital_expenditure: float | None,
) -> float | None:
    """
    Free cash flow = operating cash flow - capital expenditure.
    yfinance usually reports capital expenditure as a negative number, so we
    use abs() to subtract the spending amount consistently.
    """
    if operating_cash_flow is None or capital_expenditure is None:
        return None
    return operating_cash_flow - abs(capital_expenditure)
