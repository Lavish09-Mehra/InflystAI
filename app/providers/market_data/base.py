from abc import ABC, abstractmethod
from datetime import date
from typing import Any


class ProviderError(Exception):
    """Raised when an external data provider cannot be reached or returns bad data."""


class MarketDataProvider(ABC):
    @abstractmethod
    def resolve_company(self, query: str) -> dict[str, Any] | None:
        """Resolve a company name or symbol to a normalized profile dict.

        Returns keys: symbol, name, exchange, sector, industry, currency, source.
        Returns None when no matching company is found.
        Raises ProviderError on network/provider failures.
        """

    @abstractmethod
    def get_history(
        self,
        symbol: str,
        start: date,
        end: date,
        interval: str = "1d",
    ) -> list[dict[str, Any]]:
        """Return daily OHLCV candles between start and end (both inclusive).

        Each candle is a dict with keys:
        date (datetime.date), open, high, low, close (float), volume (int | None).
        Returns an empty list when the provider has no data for the range.
        Raises ProviderError on network/provider failures.
        """

