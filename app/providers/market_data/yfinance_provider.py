import re
from typing import Any

import yfinance as yf

from app.providers.market_data.base import MarketDataProvider, ProviderError

# yfinance exchange code -> (display name, default currency, priority)
# Lower priority number is preferred when a company has multiple listings.
EXCHANGE_INFO: dict[str, tuple[str, str, int]] = {
    # India
    "NSI": ("NSE", "INR", 0),
    "BSE": ("BSE", "INR", 1),
    # United States
    "NYQ": ("NYSE", "USD", 2),
    "NMS": ("NASDAQ", "USD", 2),
    "NGM": ("NASDAQ", "USD", 2),
    "NCM": ("NASDAQ", "USD", 2),
    "ASE": ("NYSE American", "USD", 2),
    "PCX": ("NYSE Arca", "USD", 2),
    # Europe
    "LSE": ("LSE", "GBP", 3),
    "GER": ("XETRA", "EUR", 3),
    "FRA": ("Frankfurt", "EUR", 3),
    "PAR": ("Euronext Paris", "EUR", 3),
    "AMS": ("Euronext Amsterdam", "EUR", 3),
    "BRU": ("Euronext Brussels", "EUR", 3),
    "LIS": ("Euronext Lisbon", "EUR", 3),
    "MIL": ("Borsa Italiana", "EUR", 3),
    "MCE": ("BME Madrid", "EUR", 3),
    "STO": ("Nasdaq Stockholm", "SEK", 3),
    "OSL": ("Oslo Bors", "NOK", 3),
    "CPH": ("Nasdaq Copenhagen", "DKK", 3),
    "HEL": ("Nasdaq Helsinki", "EUR", 3),
    "SWX": ("SIX Swiss", "CHF", 3),
    "EBS": ("SIX Swiss", "CHF", 3),
    "VIE": ("Wiener Borse", "EUR", 3),
    "WSE": ("Warsaw", "PLN", 3),
    "ATH": ("Athens", "EUR", 3),
}

UNKNOWN_EXCHANGE_PRIORITY = 90


class YFinanceProvider(MarketDataProvider):
    def resolve_company(self, query: str) -> dict[str, Any] | None:
        query = query.strip()
        if not query:
            return None

        try:
            candidates = self._search_equities(query)

            # Ticker-like queries sometimes need an exchange suffix to find
            # the intended listing (e.g. "M&M" -> "M&M.NS").
            if re.fullmatch(r"[A-Za-z0-9&-]{1,20}", query):
                for suffix in (".NS",):
                    candidates.extend(
                        self._search_equities(f"{query.upper()}{suffix}")
                    )

            unique = self._deduplicate(candidates)
            if not unique:
                return None

            best = min(
                enumerate(unique),
                key=lambda item: self._rank(item[1], query, item[0]),
            )[1]
            return self._normalize_quote(best)
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"yfinance search failed: {exc}") from exc

    def _search_equities(self, query: str) -> list[dict[str, Any]]:
        search = yf.Search(query, max_results=10)
        quotes = search.quotes or []
        return [
            q
            for q in quotes
            if q.get("quoteType") == "EQUITY" and q.get("symbol")
        ]

    @staticmethod
    def _deduplicate(quotes: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for quote in quotes:
            symbol = quote["symbol"].upper()
            if symbol in seen:
                continue
            seen.add(symbol)
            unique.append(quote)
        return unique

    @staticmethod
    def _rank(
        quote: dict[str, Any], query: str, index: int
    ) -> tuple[int, int, int, int]:
        query_upper = query.upper()
        query_lower = query.lower()

        symbol = quote["symbol"]
        base_symbol = symbol.split(".")[0].upper()
        exact_symbol = 0 if base_symbol == query_upper else 1

        name = (quote.get("longname") or quote.get("shortname") or "").lower()
        if name == query_lower:
            name_rank = 0
        elif name.startswith(query_lower):
            name_rank = 1
        elif query_lower in name:
            name_rank = 2
        else:
            name_rank = 3

        _, _, priority = EXCHANGE_INFO.get(
            quote.get("exchange"),
            (quote.get("exchange") or "", "", UNKNOWN_EXCHANGE_PRIORITY),
        )

        return (exact_symbol, name_rank, priority, index)

    def _normalize_quote(self, quote: dict[str, Any]) -> dict[str, Any]:
        symbol = quote["symbol"]
        name = quote.get("longname") or quote.get("shortname") or symbol
        code = quote.get("exchange") or ""
        exchange, default_currency, _ = EXCHANGE_INFO.get(
            code, (code or "UNKNOWN", None, UNKNOWN_EXCHANGE_PRIORITY)
        )
        sector = quote.get("sector")
        industry = quote.get("industry")
        currency = quote.get("currency") or default_currency

        # Search results sometimes omit details; fill from quote info.
        if not sector or not industry or not currency:
            try:
                info = yf.Ticker(symbol).info
                name = info.get("longName") or info.get("shortName") or name
                sector = info.get("sector") or sector
                industry = info.get("industry") or industry
                currency = info.get("currency") or currency
            except Exception:
                # Profile enrichment is best-effort; keep search result data.
                pass

        return {
            "symbol": symbol,
            "name": name,
            "exchange": exchange,
            "sector": sector,
            "industry": industry,
            "currency": currency,
            "source": "yfinance",
        }
