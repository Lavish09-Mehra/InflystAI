# ============================================================================
# apitube_provider.py
# Primary news provider: APITube /v1/news/everything
#
# - Uses X-API-Key authentication (APITUBE_API_KEY in .env).
# - Searches by organization.name so one request can cover the full 365-day
#   archive (title/query searches are limited to 31-day windows).
# - APITube keeps general news for 365 days; older articles are not available.
# - Free plan returns at most 10 results per page.
# ============================================================================

import os
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.providers.news.base import NewsProvider, ProviderError

APITUBE_URL = "https://api.apitube.io/v1/news/everything"


def _parse_datetime(value: Any) -> datetime | None:
    """Parse an ISO timestamp and return a UTC-aware datetime."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _publisher_from_article(article: dict[str, Any], url: str) -> str | None:
    """Get the publisher domain from source.domain, falling back to the URL."""
    source = article.get("source")
    if isinstance(source, dict):
        domain = source.get("domain")
        if domain:
            return str(domain)
    elif isinstance(source, str) and source.strip():
        return source.strip()

    netloc = urlparse(url).netloc
    return netloc or None


def _summary_from_article(article: dict[str, Any]) -> str | None:
    """Use description; if missing, join the summary sentence list."""
    description = article.get("description")
    if isinstance(description, str) and description.strip():
        return description.strip()

    summary = article.get("summary")
    if isinstance(summary, list):
        sentences = []
        for item in summary:
            if isinstance(item, dict):
                sentence = item.get("sentence")
                if sentence:
                    sentences.append(str(sentence))
        if sentences:
            return " ".join(sentences)

    return None


class APITubeProvider(NewsProvider):
    def search_news(
        self,
        query: str,
        start: datetime,
        end: datetime,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        query = query.strip()
        if not query:
            raise ProviderError("News search query is required")

        api_key = os.getenv("APITUBE_API_KEY")
        if not api_key:
            raise ProviderError("APITUBE_API_KEY is not configured")

        # Free plan caps per_page at 10, so never request more than that.
        per_page = max(1, min(limit, 10))

        params = {
            "organization.name": query,
            "language.code": "en",
            "published_at.start": start.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "published_at.end": end.astimezone(timezone.utc)
            .isoformat()
            .replace("+00:00", "Z"),
            "per_page": per_page,
            "sort.by": "published_at",
            "sort.order": "desc",
        }

        try:
            response = httpx.get(
                APITUBE_URL,
                params=params,
                headers={"X-API-Key": api_key},
                timeout=25,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"APITube request failed: {exc}") from exc

        if response.status_code == 429:
            raise ProviderError("APITube rate limit / daily quota reached")
        if response.status_code != 200:
            raise ProviderError(
                f"APITube returned HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError("APITube returned invalid JSON") from exc

        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            return []

        articles: list[dict[str, Any]] = []
        for item in results:
            if not isinstance(item, dict):
                continue

            provider_id = item.get("id")
            title = item.get("title")
            url = item.get("href")
            published_at = _parse_datetime(item.get("published_at"))

            if provider_id is None or not title or not url or published_at is None:
                continue

            # Defensive date filter in case the provider returns extra items.
            if published_at < start or published_at > end:
                continue

            articles.append(
                {
                    "provider_id": str(provider_id),
                    "title": str(title).strip(),
                    "publisher": _publisher_from_article(item, str(url)),
                    "summary": _summary_from_article(item),
                    "url": str(url).strip(),
                    "published_at": published_at,
                }
            )

        return articles[:per_page]
