from abc import ABC, abstractmethod
from typing import Any


class ProviderError(Exception):
    """Raised when an external data provider cannot be reached or returns bad data."""


class MarketDataProvider(ABC):
    @abstractmethod
    def resolve_company(self, query: str) -> dict[str, Any] | None:
        """Resolve a company name or symbol to a normalized profile dict.

        Returns keys: symbol, name, exchange, sector, industry, currency, source.
        Returns None when no matching Indian-listed company is found.
        Raises ProviderError on network/provider failures.
        """
