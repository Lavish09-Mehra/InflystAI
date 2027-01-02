from abc import ABC, abstractmethod
from datetime import datetime
from typing import Any


class ProviderError(Exception):
    """Raised when a news provider is unreachable, rejected, or returns bad data."""


class NewsProvider(ABC):
    @abstractmethod
    def search_news(
        self,
        query: str,
        start: datetime,
        end: datetime,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """Search news articles for a query between start and end (UTC).

        Returns normalized records with keys:
          provider_id (str), title (str), publisher (str | None),
          summary (str | None), url (str), published_at (datetime UTC).

        Returns an empty list when no articles match.
        Raises ProviderError on network/provider failures.
        """
