import math
import re
from datetime import date, datetime, timedelta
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

# yfinance DataFrame attribute to read for each statement/period combination.
# Annual and quarterly statements are separate pandas DataFrames in yfinance.
STATEMENT_ATTRS: dict[tuple[str, str], str] = {
    ("income", "annual"): "income_stmt",
    ("income", "quarterly"): "quarterly_income_stmt",
    ("cash_flow", "annual"): "cashflow",
    ("cash_flow", "quarterly"): "quarterly_cashflow",
    ("balance_sheet", "annual"): "balance_sheet",
    ("balance_sheet", "quarterly"): "quarterly_balance_sheet",
}

# Our response field name -> possible yfinance row names (first match wins).
# yfinance row names vary slightly between companies and versions, so we keep
# a fallback list for fields that may be named differently.
STATEMENT_FIELDS: dict[str, dict[str, tuple[str, ...]]] = {
    "income": {
        "revenue": ("Total Revenue", "Operating Revenue"),
        "gross_profit": ("Gross Profit",),
        "operating_income": ("Operating Income",),
        "net_income": ("Net Income", "Net Income Common Stockholders"),
        "eps": ("Diluted EPS", "Basic EPS"),
    },
    "cash_flow": {
        "operating_cash_flow": ("Operating Cash Flow",),
        "investing_cash_flow": ("Investing Cash Flow",),
        "financing_cash_flow": ("Financing Cash Flow",),
        "free_cash_flow": ("Free Cash Flow",),
        "capital_expenditure": ("Capital Expenditure",),
    },
    "balance_sheet": {
        "total_assets": ("Total Assets",),
        "total_liabilities": (
            "Total Liabilities Net Minority Interest",
            "Total Liabilities",
        ),
        "shareholders_equity": ("Stockholders Equity", "Common Stock Equity"),
        "cash_and_equivalents": (
            "Cash And Cash Equivalents",
            "Cash Cash Equivalents And Short Term Investments",
        ),
        "total_debt": ("Total Debt",),
    },
}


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

    def get_history(
        self,
        symbol: str,
        start: date,
        end: date,
        interval: str = "1d",
    ) -> list[dict[str, Any]]:
        # Download candles from Yahoo Finance for the given date range.
        try:
            ticker = yf.Ticker(symbol)
            # yfinance treats `end` as exclusive, so add one day to include it.
            frame = ticker.history(
                start=start.isoformat(),
                end=(end + timedelta(days=1)).isoformat(),
                interval=interval,
                auto_adjust=True,  # adjusted prices for splits/dividends
            )
        except Exception as exc:
            raise ProviderError(
                f"yfinance history failed for {symbol}: {exc}"
            ) from exc

        if frame is None or frame.empty:
            return []

        candles: list[dict[str, Any]] = []
        for index, row in frame.iterrows():
            try:
                # The DataFrame index is a timezone-aware timestamp.
                candle_date = index.date() if hasattr(index, "date") else index
                open_price = float(row["Open"])
                high_price = float(row["High"])
                low_price = float(row["Low"])
                close_price = float(row["Close"])

                # Skip rows where any required price is missing/NaN.
                prices = (open_price, high_price, low_price, close_price)
                if any(math.isnan(value) for value in prices):
                    continue

                raw_volume = row["Volume"]
                if raw_volume is None:
                    volume = None
                else:
                    volume_value = float(raw_volume)
                    volume = None if math.isnan(volume_value) else int(volume_value)

                candles.append(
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
                # Ignore a bad row instead of failing the whole request.
                continue

        candles.sort(key=lambda candle: candle["date"])
        return candles

    def get_financials(
        self,
        symbol: str,
        statement_type: str,
        period_type: str,
    ) -> list[dict[str, Any]]:
        """Fetch annual or quarterly financial statements from yfinance.

        yfinance returns each statement as a pandas DataFrame:
          - rows are metric names (for example "Total Revenue")
          - columns are reporting period end dates
        We convert that into a list of simple dicts that can be stored in
        our `financial_statements` table (JSONB `data` column).
        """
        attr = STATEMENT_ATTRS.get((statement_type, period_type))
        if attr is None:
            raise ProviderError(
                f"Unsupported financial statement type: {statement_type}/{period_type}"
            )

        fields = STATEMENT_FIELDS[statement_type]

        try:
            ticker = yf.Ticker(symbol)
            # Accessing the attribute triggers yfinance's lazy download.
            frame = getattr(ticker, attr)
        except Exception as exc:
            raise ProviderError(
                f"yfinance financials failed for {symbol}: {exc}"
            ) from exc

        if frame is None or frame.empty:
            return []

        # Currency is best-effort; if info fails, the service falls back to
        # the company's stored currency (or INR).
        currency: str | None = None
        try:
            info = ticker.info or {}
            currency = info.get("financialCurrency") or info.get("currency")
        except Exception:
            currency = None

        # Build a lowercase row-name lookup once, so matching metric aliases
        # is fast and case-insensitive.
        index_lookup = {
            str(index).strip().lower(): index for index in frame.index
        }

        statements: list[dict[str, Any]] = []
        for column in frame.columns:
            period_end = self._coerce_date(column)
            if period_end is None:
                continue

            data: dict[str, float | None] = {}
            for field_name, candidates in fields.items():
                data[field_name] = self._statement_value(
                    frame, index_lookup, column, candidates
                )

            # Do not keep a period that has no usable metrics at all.
            if all(value is None for value in data.values()):
                continue

            statements.append(
                {
                    "period_end": period_end,
                    "reported_at": None,  # yfinance does not expose filing date
                    "currency": currency,
                    "data": data,
                }
            )

        # Newest period first.
        statements.sort(key=lambda item: item["period_end"], reverse=True)
        return statements

    @staticmethod
    def _statement_value(
        frame: Any,
        index_lookup: dict[str, Any],
        column: Any,
        candidates: tuple[str, ...],
    ) -> float | None:
        """Return the first valid numeric value for a metric, or None."""
        for candidate in candidates:
            actual_index = index_lookup.get(candidate.strip().lower())
            if actual_index is None:
                continue

            try:
                raw_value = frame.at[actual_index, column]
                if raw_value is None:
                    continue
                value = float(raw_value)
            except (TypeError, ValueError):
                continue

            # yfinance often uses NaN for missing values.
            if math.isnan(value) or math.isinf(value):
                continue
            return value

        return None

    @staticmethod
    def _coerce_date(value: Any) -> date | None:
        """Convert a DataFrame column label (Timestamp/string) to a date."""
        try:
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, date):
                return value
            return date.fromisoformat(str(value)[:10])
        except (TypeError, ValueError):
            return None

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
