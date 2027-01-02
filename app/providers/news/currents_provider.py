# ============================================================================
# currents_provider.py
# Fallback news provider: CurrentsAPI /v1/search
#
# - Uses CURRENTS_API_KEY in .env.
# - Good for recent news (free 250 requests/day).
# - Date filters must be RFC 3339 strings like 2026-06-01T00:00:00Z.
# - Historical coverage on the free tier is limited, so this is mainly a
#   fallback when APITube fails or returns nothing.
# ============================================================================

import os
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlparse

import httpx

from app.providers.news.base import NewsProvider, ProviderError

CURRENTS_URL = "https://api.currentsapi.services/v1/search"


def _parse_published(value: Any) -> datetime | None:
    """CurrentsAPI usually returns 'YYYY-MM-DD HH:MM:SS +0000'."""
    if not isinstance(value, str) or not value.strip():
        return None

    text = value.strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m-%d %H:%M:%S %z")
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None

    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _publisher_from_url(url: str) -> str | None:
    netloc = urlparse(url).netloc
    return netloc or None


class CurrentsAPIProvider(NewsProvider):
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

        api_key = os.getenv("CURRENTS_API_KEY")
        if not api_key:
            raise ProviderError("CURRENTS_API_KEY is not configured")

        params = {
            "apiKey": api_key,
            "keywords": query,
            "language": "en",
            "start_date": start.astimezone(timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_date": end.astimezone(timezone.utc)
            .strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

        try:
            response = httpx.get(
                CURRENTS_URL,
                params=params,
                timeout=25,
            )
        except httpx.HTTPError as exc:
            raise ProviderError(f"CurrentsAPI request failed: {exc}") from exc

        if response.status_code == 429:
            raise ProviderError("CurrentsAPI rate limit / daily quota reached")
        if response.status_code != 200:
            raise ProviderError(
                f"CurrentsAPI returned HTTP {response.status_code}: "
                f"{response.text[:200]}"
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise ProviderError("CurrentsAPI returned invalid JSON") from exc

        news = data.get("news") if isinstance(data, dict) else None
        if not isinstance(news, list):
            return []

        articles: list[dict[str, Any]] = []
        for item in news:
            if not isinstance(item, dict):
                continue

            provider_id = item.get("id")
            title = item.get("title")
            url = item.get("url")
            published_at = _parse_published(item.get("published"))

            if provider_id is None or not title or not url or published_at is None:
                continue

            if published_at < start or published_at > end:
                continue

            description = item.get("description")
            summary = (
                str(description).strip()
                if isinstance(description, str) and description.strip()
                else None
            )

            articles.append(
                {
                    "provider_id": str(provider_id),
                    "title": str(title).strip(),
                    "publisher": _publisher_from_url(str(url)),
                    "summary": summary,
                    "url": str(url).strip(),
                    "published_at": published_at,
                }
            )

        return articles[:limit]
