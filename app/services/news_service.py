# ============================================================================
# news_service.py
# Handles company news for a selected date range.
#
# Provider strategy:
#   1. Recent news (selected range starts within the last 14 days):
#      CurrentsAPI first, APITube as fallback.
#   2. Historical news (selected range starts older than 14 days):
#      APITube only (its archive covers the last 365 days).
#
# Database cache:
#   - Articles are stored in `news_articles`.
#   - Unique constraint (provider, provider_id) prevents duplicates.
#   - Repeated requests are served from PostgreSQL so we protect API quotas
#     (APITube 100 req/day, CurrentsAPI 250 req/day).
# ============================================================================

import re
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.providers.news.apitube_provider import APITubeProvider
from app.providers.news.base import ProviderError
from app.providers.news.currents_provider import CurrentsAPIProvider
from app.services import company_service
from database.playground import Company, NewsArticle

# One shared provider instance per provider, same pattern as other services.
_apitube = APITubeProvider()
_currents = CurrentsAPIProvider()

# Include a couple of days around the selected chart period so relevant news
# just before/after the movement is not missed. The response returns the exact
# window used so the UI can display it.
NEWS_WINDOW_BUFFER_DAYS = 2

# If the selected range starts within this many days of today, treat it as
# recent news and use CurrentsAPI. Older ranges are historical -> APITube.
RECENT_NEWS_DAYS = 14

# Recent news windows can change, so refresh from providers after this TTL.
NEWS_CACHE_TTL = timedelta(minutes=30)

# Free provider plans return limited pages; keep the response bounded.
MAX_NEWS_LIMIT = 10


# ----------------------------------------------------------------------------
# 1. Date window helper
# ----------------------------------------------------------------------------
def build_news_window(start: date, end: date) -> tuple[datetime, datetime]:
    """
    Expand the selected chart dates by NEWS_WINDOW_BUFFER_DAYS on both sides
    and return timezone-aware UTC start/end datetimes.

    Example:
      selected 2026-06-02 .. 2026-06-02
      window   2026-05-31 00:00:00 UTC .. 2026-06-04 23:59:59.999999 UTC
    """
    start_day = start - timedelta(days=NEWS_WINDOW_BUFFER_DAYS)
    end_day = end + timedelta(days=NEWS_WINDOW_BUFFER_DAYS)

    start_dt = datetime.combine(start_day, time.min, tzinfo=timezone.utc)
    end_dt = datetime.combine(end_day, time.max, tzinfo=timezone.utc)
    return start_dt, end_dt


# ----------------------------------------------------------------------------
# 2. Cache helpers
# ----------------------------------------------------------------------------
def _as_utc(value: datetime) -> datetime:
    """Ensure a datetime is timezone-aware in UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def get_cached_news(
    db: Session,
    symbol: str,
    start_dt: datetime,
    end_dt: datetime,
    limit: int = MAX_NEWS_LIMIT,
) -> list[NewsArticle]:
    """Return cached articles for this symbol inside the datetime window."""
    symbol = symbol.strip().upper()
    return (
        db.query(NewsArticle)
        .filter(
            NewsArticle.symbol == symbol,
            NewsArticle.published_at >= start_dt,
            NewsArticle.published_at <= end_dt,
        )
        .order_by(NewsArticle.published_at.desc(), NewsArticle.id.desc())
        .limit(limit)
        .all()
    )


def is_news_cache_fresh(
    rows: list[NewsArticle],
    end_dt: datetime,
) -> bool:
    """
    Decide if cached rows are fresh enough to skip provider calls.

    - Old historical windows do not change much, so if rows exist they are
      treated as cached permanently.
    - Recent windows use NEWS_CACHE_TTL (30 minutes).
    """
    if not rows:
        return False

    fetched_times = [
        _as_utc(row.fetched_at)
        for row in rows
        if row.fetched_at is not None
    ]
    if not fetched_times:
        return False

    now = datetime.now(timezone.utc)

    # Window ended more than 3 days ago -> historical, trust existing rows.
    if end_dt < now - timedelta(days=3):
        return True

    latest_fetch = max(fetched_times)
    return now - latest_fetch <= NEWS_CACHE_TTL


# ----------------------------------------------------------------------------
# 3. Save / update articles in PostgreSQL
# ----------------------------------------------------------------------------
def save_news(
    db: Session,
    symbol: str,
    provider_name: str,
    articles: list[dict[str, Any]],
    _retry: bool = True,
) -> int:
    """
    Insert or update normalized articles in `news_articles`.

    Existing rows are matched by (provider, provider_id) because that pair has
    a unique constraint. We update metadata in case the provider improved the
    title/summary/URL.
    """
    symbol = symbol.strip().upper()
    provider_name = provider_name.strip().lower()

    # Filter out unusable records before touching the DB.
    clean_articles: list[dict[str, Any]] = []
    for article in articles:
        published_at = article.get("published_at")
        if not isinstance(published_at, datetime):
            continue
        title = article.get("title")
        url = article.get("url")
        provider_id = article.get("provider_id")
        if not title or not url or provider_id is None:
            continue

        clean_articles.append(
            {
                "provider_id": str(provider_id),
                "title": str(title).strip(),
                "publisher": article.get("publisher"),
                "summary": article.get("summary"),
                "url": str(url).strip(),
                "published_at": _as_utc(published_at),
            }
        )

    if not clean_articles:
        return 0

    provider_ids = [item["provider_id"] for item in clean_articles]
    existing_rows = (
        db.query(NewsArticle)
        .filter(
            NewsArticle.provider == provider_name,
            NewsArticle.provider_id.in_(provider_ids),
        )
        .all()
    )
    rows_by_provider_id = {row.provider_id: row for row in existing_rows}

    now = datetime.now(timezone.utc)
    saved_count = 0

    for item in clean_articles:
        row = rows_by_provider_id.get(item["provider_id"])
        if row is None:
            row = NewsArticle(
                provider=provider_name,
                provider_id=item["provider_id"],
            )
            db.add(row)
            rows_by_provider_id[item["provider_id"]] = row

        row.symbol = symbol
        row.title = item["title"]
        row.publisher = item["publisher"]
        row.summary = item["summary"]
        row.url = item["url"]
        row.published_at = item["published_at"]
        row.fetched_at = now
        saved_count += 1

    try:
        db.commit()
    except IntegrityError:
        # Another request may have inserted the same article at the same time.
        db.rollback()
        if _retry:
            return save_news(
                db,
                symbol,
                provider_name,
                articles,
                _retry=False,
            )
        raise HTTPException(status_code=500, detail="Could not save news articles")

    return saved_count


# ----------------------------------------------------------------------------
# 4. Fetch from providers with recency-based selection
# ----------------------------------------------------------------------------
_LEGAL_SUFFIX_RE = re.compile(
    r"(?:\s+(?:limited|ltd\.?|inc\.?|incorporated|corp\.?|corporation|"
    r"plc|pvt\.?|private|n\.v\.|s\.a\.|se|ag|asa))\.?$",
    re.IGNORECASE,
)


def _search_query(company: Company) -> str:
    """
    Build a clean search query from the company name.

    CurrentsAPI is strict about exact names: "Tata Consultancy Services
    Limited" returned 0 results while "Tata Consultancy Services" returned 9.
    So remove trailing legal forms like Limited/Inc/PLC before searching.
    """
    name = (company.name or company.symbol or "").strip()
    cleaned = _LEGAL_SUFFIX_RE.sub("", name).strip(" ,.")
    return cleaned or name or company.symbol


def _provider_order(selected_start: date) -> list[tuple[str, Any]]:
    """
    Choose provider order based on how old the selected range is.

    - Start date within the last 14 days -> CurrentsAPI, then APITube fallback.
    - Older range -> APITube only (CurrentsAPI does not cover old history).
    """
    today = datetime.now(timezone.utc).date()
    recent_cutoff = today - timedelta(days=RECENT_NEWS_DAYS)

    if selected_start >= recent_cutoff:
        return [
            ("currentsapi", _currents),
            ("apitube", _apitube),
        ]

    return [("apitube", _apitube)]


def _fetch_with_fallback(
    company: Company,
    selected_start: date,
    start_dt: datetime,
    end_dt: datetime,
    limit: int,
) -> tuple[str | None, list[dict[str, Any]], list[str]]:
    """
    Fetch news using the provider order chosen by _provider_order.

    Returns: (provider_name_used, articles, warnings)
    - If no provider returns articles, provider_name_used is None.
    - If every provider errors, raise HTTPException 502.
    """
    query = _search_query(company)
    providers = _provider_order(selected_start)

    warnings: list[str] = []
    any_success = False

    for provider_name, provider in providers:
        try:
            articles = provider.search_news(
                query, start_dt, end_dt, limit
            )
            any_success = True
        except ProviderError as exc:
            warnings.append(f"{provider_name}: {exc}")
            continue

        if articles:
            return provider_name, articles, warnings

    # Only return 502 when every provider actually failed. If a provider
    # succeeded but found no articles, an empty list is a valid answer.
    if not any_success and warnings:
        raise HTTPException(
            status_code=502,
            detail="News providers unavailable: " + "; ".join(warnings),
        )

    return None, [], warnings


# ----------------------------------------------------------------------------
# 5. Convert DB row to response dict
# ----------------------------------------------------------------------------
def _row_to_dict(row: NewsArticle) -> dict[str, Any]:
    published_at = (
        _as_utc(row.published_at).isoformat()
        if row.published_at is not None
        else None
    )
    return {
        "provider": row.provider,
        "provider_id": row.provider_id,
        "title": row.title,
        "publisher": row.publisher,
        "summary": row.summary,
        "url": row.url,
        "published_at": published_at,
    }


# ----------------------------------------------------------------------------
# 6. Main function: get_news(...)
# ----------------------------------------------------------------------------
def get_news(
    db: Session,
    query: str,
    start: date,
    end: date,
    limit: int = MAX_NEWS_LIMIT,
) -> dict[str, Any]:
    """
    Get news for a company and selected date range.

    Flow:
      1. Validate dates/limit.
      2. Resolve the company.
      3. Expand selected dates into a news window (±2 days).
      4. Return fresh cached articles if available.
      5. Otherwise fetch using recency routing:
         - recent (start within 14 days) -> CurrentsAPI then APITube
         - historical -> APITube
         Save results and return them.
    """
    if start > end:
        raise HTTPException(
            status_code=422,
            detail="'start' must be on or before 'end'",
        )
    if limit < 1:
        raise HTTPException(
            status_code=422,
            detail="limit must be at least 1",
        )
    limit = min(limit, MAX_NEWS_LIMIT)

    # Resolve company (local DB first, provider fallback if needed).
    company = company_service.resolve_company(db, query)

    start_dt, end_dt = build_news_window(start, end)
    cached = get_cached_news(
        db, company.symbol, start_dt, end_dt, limit
    )

    used_cache = is_news_cache_fresh(cached, end_dt)
    provider_used: str | None = None
    warnings: list[str] = []

    if not used_cache:
        try:
            provider_used, fetched, warnings = _fetch_with_fallback(
                company, start, start_dt, end_dt, limit
            )
        except HTTPException:
            # If refresh fails but older cached rows exist, keep serving them.
            if not cached:
                raise
            fetched = []
            provider_used = None

        if fetched and provider_used:
            save_news(
                db,
                company.symbol,
                provider_used,
                fetched,
            )
            cached = get_cached_news(
                db, company.symbol, start_dt, end_dt, limit
            )
            used_cache = False
        elif cached:
            # Provider had no fresh data; fall back to stale cache.
            used_cache = True

    articles = [_row_to_dict(row) for row in cached]
    sources = sorted({row.provider for row in cached})

    if provider_used:
        source = provider_used
    elif len(sources) == 1:
        source = sources[0]
    elif sources:
        source = ",".join(sources)
    else:
        source = "none"

    fetched_times = [
        _as_utc(row.fetched_at)
        for row in cached
        if row.fetched_at is not None
    ]
    as_of = (
        max(fetched_times).isoformat()
        if fetched_times
        else datetime.now(timezone.utc).isoformat()
    )

    return {
        "symbol": company.symbol,
        "company_name": company.name,
        "window": {
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
        },
        "articles": articles,
        "from_cache": used_cache,
        "source": source,
        "sources": sources,
        "warnings": warnings,
        "data_mode": "historical",
        "as_of": as_of,
    }
