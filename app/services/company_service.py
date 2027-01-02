# ============================================================================
# company_service.py
# Handles finding / resolving companies and keeping the `companies` table
# up to date. The route handlers should stay thin and call functions here.
# ============================================================================

import re
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import case, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.providers.market_data.base import ProviderError
from app.providers.market_data.yfinance_provider import YFinanceProvider
from database.playground import Company

_provider = YFinanceProvider()


# ----------------------------------------------------------------------------
# 1. normalize_query(query: str) -> str
# ----------------------------------------------------------------------------
def normalize_query(query: str) -> str:
    query = query.strip()
    query = " ".join(query.split())
    pattern = r"[A-Z0-9.&-]{1,30}"

    if re.fullmatch(pattern, query.upper()):
        query = query.upper()

    return query


# ----------------------------------------------------------------------------
# 2. get_by_symbol(db: Session, symbol: str) -> Company | None
# ----------------------------------------------------------------------------
def get_by_symbol(db: Session, symbol: str) -> Company | None:
    symbol = symbol.strip().upper()
    return db.query(Company).filter(Company.symbol == symbol).first()


# ----------------------------------------------------------------------------
# 3. find_by_name(db: Session, query: str) -> list[Company]
# ----------------------------------------------------------------------------
def find_by_name(db: Session, query: str) -> list[Company]:
    query = query.strip()
    if not query:
        return []

    # Escape LIKE wildcards so a user typing "%" or "_" doesn't match everything.
    escaped = (
        query.replace("\\", "\\\\")
        .replace("%", r"\%")
        .replace("_", r"\_")
    )
    contains_pattern = f"%{escaped}%"
    prefix_pattern = f"{escaped}%"

    return (
        db.query(Company)
        .filter(
            or_(
                Company.name.ilike(contains_pattern, escape="\\"),
                Company.symbol.ilike(contains_pattern, escape="\\"),
            )
        )
        .order_by(
            # Prefix matches first, then alphabetical.
            case(
                (Company.name.ilike(prefix_pattern, escape="\\"), 0),
                (Company.symbol.ilike(prefix_pattern, escape="\\"), 0),
                else_=1,
            ),
            Company.name,
        )
        .limit(10)
        .all()
    )


# ----------------------------------------------------------------------------
# 4. resolve_company(db: Session, query: str) -> Company
# ----------------------------------------------------------------------------
def resolve_company(db: Session, query: str) -> Company:
    query = normalize_query(query)
    if not query:
        raise HTTPException(status_code=422, detail="Company name or symbol is required")

    # 1) Exact symbol match (e.g. "TCS.NS")
    company = get_by_symbol(db, query)
    if company:
        return company

    # 2) Local name / symbol partial search
    matches = find_by_name(db, query)

    if len(matches) == 1:
        return matches[0]

    if len(matches) > 1:
        candidates = [
            {"name": match.name, "symbol": match.symbol}
            for match in matches
        ]
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Multiple companies found. Please select one.",
                "candidates": candidates,
            },
        )

    # 3) Not in local DB -> resolve with provider, then store it
    data = fetch_profile_from_provider(query)
    if not data:
        raise HTTPException(status_code=404, detail="Company not found")

    return upsert_company(db, data)


# ----------------------------------------------------------------------------
# 5. fetch_profile_from_provider(query: str) -> dict[str, Any] | None
# ----------------------------------------------------------------------------
def fetch_profile_from_provider(query: str) -> dict[str, Any] | None:
    try:
        return _provider.resolve_company(query)
    except ProviderError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Market data provider unavailable: {exc}",
        ) from exc


# ----------------------------------------------------------------------------
# 6. upsert_company(db: Session, data: dict[str, Any]) -> Company
# ----------------------------------------------------------------------------
def upsert_company(db: Session, data: dict[str, Any]) -> Company:
    symbol = data["symbol"].strip().upper()
    company = get_by_symbol(db, symbol)
    now = datetime.now(timezone.utc)

    if company:
        for field in ("name", "exchange", "sector", "industry", "currency"):
            if data.get(field):
                setattr(company, field, data[field])
        company.source = data.get("source") or "yfinance"
        company.fetched_at = now
        db.commit()
        db.refresh(company)
        return company

    company = Company(
        symbol=symbol,
        name=data["name"],
        exchange=data.get("exchange"),
        sector=data.get("sector"),
        industry=data.get("industry"),
        currency=data.get("currency") or "INR",
        source=data.get("source") or "yfinance",
        fetched_at=now,
    )
    db.add(company)
    try:
        db.commit()
    except IntegrityError:
        # Another request inserted the same symbol concurrently.
        db.rollback()
        company = get_by_symbol(db, symbol)
        if company is None:
            raise
        return company

    db.refresh(company)
    return company


# ----------------------------------------------------------------------------
# 7. search_companies(db: Session, query: str, limit: int = 10)
# ----------------------------------------------------------------------------
def search_companies(db: Session, query: str, limit: int = 10) -> list[Company]:
    query = normalize_query(query)
    if not query:
        return []
    return find_by_name(db, query)[:limit]


def search_companies_with_fallback(
    db: Session,
    query: str,
    limit: int = 10,
) -> tuple[list[Company], str]:
    """
    Search local DB first; if nothing matches, try the market data provider.

    Returns (companies, source_name):
      - source_name is "local_db" when results came from PostgreSQL.
      - source_name is "provider" when a company was resolved from yfinance.
    Provider failures bubble up as HTTPException(502) from
    fetch_profile_from_provider, same as resolve_company.
    """
    local_matches = search_companies(db, query, limit)
    if local_matches:
        return local_matches, "local_db"

    data = fetch_profile_from_provider(query)
    if not data:
        return [], "none"

    company = upsert_company(db, data)
    return [company], "provider"


# ----------------------------------------------------------------------------
# 8. refresh_if_stale(db: Session, company: Company, max_age_days: int = 7)
# ----------------------------------------------------------------------------
def refresh_if_stale(
    db: Session, company: Company, max_age_days: int = 7
) -> Company:
    if company.fetched_at is not None:
        fetched_at = company.fetched_at
        if fetched_at.tzinfo is None:
            fetched_at = fetched_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - fetched_at < timedelta(days=max_age_days):
            return company

    try:
        data = fetch_profile_from_provider(company.symbol)
    except HTTPException:
        # Profile refresh is best-effort; keep serving the cached row.
        return company

    if not data:
        return company

    return upsert_company(db, data)
