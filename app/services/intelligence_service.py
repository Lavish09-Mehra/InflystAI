# ============================================================================
# intelligence_service.py
# AI-generated explanation for a selected stock price movement.
#
# Flow:
#   1. Resolve the company and validate the date range.
#   2. Return a fresh saved analysis from `analyses` if one exists.
#   3. Collect a bounded evidence package:
#        - observed price movement (stock_service)
#        - benchmark/index movement (yfinance, optional)
#        - relevant financial statements (financial_service)
#        - relevant news articles (news_service)
#        - readable article text fetched from the news source URLs
#   4. Build a strict prompt that forces the LLM to cite evidence IDs.
#   5. Call the LLM provider (NVIDIA NIM / qwen model).
#   6. Validate the JSON and drop any claim citing unknown evidence IDs.
#   7. Save/update the analysis in PostgreSQL and return it.
# ============================================================================

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.providers.llm.base import LLMProviderError
from app.providers.llm.nvidia_provider import NVIDIAProvider
from app.providers.market_data.base import ProviderError
from app.providers.market_data.yfinance_provider import YFinanceProvider
from app.services import (
    company_service,
    financial_service,
    news_service,
    stock_service,
)
from app.services.article_fetcher import fetch_article_content
from app.services.exchange_groups import EUROPE_EXCHANGES, US_EXCHANGES
from database.playground import Analysis, Company

# Shared provider instances, same pattern as the other service files.
_llm = NVIDIAProvider()
_market_provider = YFinanceProvider()

# Bump this when the prompt or validation rules change.
PROMPT_VERSION = "intelligence-v2"

# Keep prompts bounded so we never send raw/unlimited data to the model.
MAX_NEWS_EVIDENCE = 8
MAX_NEWS_SUMMARY_CHARS = 500
MAX_ARTICLE_FETCHES = 5
MAX_ARTICLE_TEXT_CHARS = 1800
ARTICLE_FETCH_WORKERS = 4
MAX_FINANCIAL_EVIDENCE = 4
MAX_FACTORS = 6
MAX_LIMITATIONS = 8

# Recent analyses can change because news/financial data refreshes.
# Historical analyses are stable and can be reused indefinitely.
ANALYSIS_CACHE_TTL = timedelta(minutes=60)

# Base limitation always shown with AI output.
BASE_LIMITATION = (
    "This is an AI-generated interpretation based only on the supplied "
    "evidence. It does not prove causation and is not investment advice."
)

# Benchmark index used for market comparison, per exchange.
NSE_BENCHMARK = ("^NSEI", "NIFTY 50")
BSE_BENCHMARK = ("^BSESN", "SENSEX")
US_BENCHMARK = ("^GSPC", "S&P 500")
EU_BENCHMARK = ("^STOXX50E", "EURO STOXX 50")

# Only keep the key metrics from statements to keep the prompt small.
KEEP_METRICS: dict[str, tuple[str, ...]] = {
    "income": (
        "revenue",
        "gross_profit",
        "operating_income",
        "net_income",
        "eps",
    ),
    "cash_flow": (
        "operating_cash_flow",
        "investing_cash_flow",
        "financing_cash_flow",
        "free_cash_flow",
        "capital_expenditure",
    ),
    "balance_sheet": (
        "total_assets",
        "total_liabilities",
        "shareholders_equity",
        "cash_and_equivalents",
        "total_debt",
    ),
}

# Ordered list of financial statements to gather for the evidence package.
# Format: (statement_type, period_type, fetch_limit, keep_periods)
FINANCIAL_REQUESTS = [
    ("income", "quarterly", 8, 2),
    ("income", "annual", 4, 1),
    ("cash_flow", "annual", 4, 1),
]

VALID_STRENGTHS = {"low", "medium", "high"}
VALID_SCOPES = {
    "company_specific",
    "sector",
    "market_wide",
    "unclear",
}


# ----------------------------------------------------------------------------
# 1. Small helpers
# ----------------------------------------------------------------------------
def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return _as_utc(value).isoformat()


def _round(value: float | None, digits: int = 4) -> float | None:
    if value is None:
        return None
    return round(float(value), digits)


def _benchmark_for_exchange(
    exchange: str | None,
) -> tuple[str, str] | None:
    """Pick a broad benchmark index for the company's exchange, if known."""
    name = (exchange or "").strip()
    if not name:
        return None

    upper = name.upper()
    if upper == "NSE":
        return NSE_BENCHMARK
    if upper == "BSE":
        return BSE_BENCHMARK
    if any(upper == item.upper() for item in US_EXCHANGES):
        return US_BENCHMARK
    if any(upper == item.upper() for item in EUROPE_EXCHANGES):
        return EU_BENCHMARK
    return None


# ----------------------------------------------------------------------------
# 2. Cached analysis helpers
# ----------------------------------------------------------------------------
def get_cached_analysis(
    db: Session,
    symbol: str,
    start: date,
    end: date,
) -> Analysis | None:
    symbol = symbol.strip().upper()
    return (
        db.query(Analysis)
        .filter(
            Analysis.symbol == symbol,
            Analysis.start_date == start,
            Analysis.end_date == end,
        )
        .first()
    )


def is_analysis_fresh(row: Analysis) -> bool:
    """
    Historical analyses do not change, so reuse them forever.
    Recent analyses expire after ANALYSIS_CACHE_TTL.
    """
    today = datetime.now(timezone.utc).date()

    # Selected window ended more than 3 days ago -> historical.
    if row.end_date < today - timedelta(days=3):
        return True

    created_at = row.created_at
    if created_at is None:
        return False
    created_at = _as_utc(created_at)
    return datetime.now(timezone.utc) - created_at <= ANALYSIS_CACHE_TTL


# ----------------------------------------------------------------------------
# 3. Evidence collection: price movement
# ----------------------------------------------------------------------------
def _load_price_evidence(
    db: Session,
    company: Company,
    start: date,
    end: date,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """
    Load daily prices and calculate the period's price movement.
    Returns (evidence_item, pure_facts).
    """
    history = stock_service.get_history(db, company.symbol, start, end)
    history = sorted(history, key=lambda item: item["date"])

    if not history:
        raise HTTPException(
            status_code=404,
            detail=f"No price data found for {company.symbol}",
        )

    first = history[0]
    last = history[-1]
    end_price = float(last["close"])

    if len(history) >= 2:
        start_price = float(first["close"])
    else:
        # Single-day range: use the previous trading day's close if possible.
        try:
            earlier = stock_service.get_history(
                db,
                company.symbol,
                last["date"] - timedelta(days=10),
                last["date"] - timedelta(days=1),
            )
        except HTTPException:
            earlier = []

        if earlier:
            start_price = float(earlier[-1]["close"])
        else:
            start_price = float(last["open"])

    change_points = end_price - start_price
    change_percent = stock_service.period_return_pct(start_price, end_price)

    period_high = max(float(item["high"]) for item in history)
    period_low = min(float(item["low"]) for item in history)

    total_volume = sum(
        int(item["volume"])
        for item in history
        if item.get("volume") is not None
    )

    facts: dict[str, Any] = {
        "symbol": company.symbol,
        "start_price": _round(start_price),
        "end_price": _round(end_price),
        "change_points": _round(change_points),
        "change_percent": _round(change_percent),
        "period_high": _round(period_high),
        "period_low": _round(period_low),
        "total_volume": total_volume,
        "currency": company.currency,
        "first_trading_date": first["date"].isoformat(),
        "last_trading_date": last["date"].isoformat(),
        "price_note": (
            "Daily adjusted close prices (Yahoo Finance), end-of-day/delayed."
        ),
    }

    evidence = {
        "id": "price_1",
        "type": "observed_market_data",
        "title": (
            f"{company.name} ({company.symbol}) price movement "
            f"{start.isoformat()} to {end.isoformat()}"
        ),
        "facts": facts,
    }
    return evidence, facts


# ----------------------------------------------------------------------------
# 4. Evidence collection: benchmark / market comparison
# ----------------------------------------------------------------------------
def _load_benchmark_evidence(
    company: Company,
    start: date,
    end: date,
    warnings: list[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """
    Fetch a broad benchmark index directly from the market provider.
    This is optional: if it fails we still generate the analysis and report
    the missing comparison in limitations/warnings.
    """
    benchmark = _benchmark_for_exchange(company.exchange)
    if benchmark is None:
        return None, None

    benchmark_symbol, benchmark_name = benchmark

    try:
        candles = _market_provider.get_history(benchmark_symbol, start, end)
    except ProviderError as exc:
        warnings.append(f"benchmark: {exc}")
        return None, None
    except Exception as exc:  # Defensive: never break analysis for a benchmark
        warnings.append(f"benchmark: {exc}")
        return None, None

    if not candles:
        warnings.append(f"benchmark: no data for {benchmark_symbol}")
        return None, None

    candles = sorted(candles, key=lambda item: item["date"])
    first = candles[0]
    last = candles[-1]
    end_price = float(last["close"])

    if len(candles) >= 2:
        start_price = float(first["close"])
    else:
        try:
            earlier = _market_provider.get_history(
                benchmark_symbol,
                last["date"] - timedelta(days=10),
                last["date"] - timedelta(days=1),
            )
        except Exception:
            earlier = []
        if earlier:
            start_price = float(earlier[-1]["close"])
        else:
            start_price = float(last["open"])

    change_percent = stock_service.period_return_pct(start_price, end_price)

    facts = {
        "benchmark_symbol": benchmark_symbol,
        "benchmark_name": benchmark_name,
        "start_price": _round(start_price),
        "end_price": _round(end_price),
        "change_percent": _round(change_percent),
        "first_trading_date": first["date"].isoformat(),
        "last_trading_date": last["date"].isoformat(),
    }

    evidence = {
        "id": "benchmark_1",
        "type": "observed_market_data",
        "title": f"{benchmark_name} ({benchmark_symbol}) benchmark movement",
        "facts": facts,
    }
    return evidence, facts


# ----------------------------------------------------------------------------
# 5. Evidence collection: financial statements
# ----------------------------------------------------------------------------
def _keep_financial_metrics(
    statement_type: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    for key in KEEP_METRICS.get(statement_type, ()):
        if key in data and data[key] is not None:
            metrics[key] = data[key]
    return metrics


def _load_financial_evidence(
    db: Session,
    company: Company,
    start: date,
    end: date,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """
    Load relevant financial statements up to the selected end date.

    We only use periods whose period_end <= selected end, so a historical
    analysis does not see financial results that did not exist yet.
    """
    evidence_items: list[dict[str, Any]] = []
    counter = 1

    for statement_type, period_type, fetch_limit, keep_count in FINANCIAL_REQUESTS:
        if len(evidence_items) >= MAX_FINANCIAL_EVIDENCE:
            break

        try:
            result = financial_service.get_financials(
                db,
                company.symbol,
                statement_type=statement_type,
                period_type=period_type,
                limit=fetch_limit,
            )
        except HTTPException as exc:
            # 404 means the company simply has no such statement.
            if exc.status_code != 404:
                warnings.append(
                    f"financials ({statement_type}/{period_type}): "
                    f"{exc.detail}"
                )
            continue

        statements = result.get("statements", [])
        eligible: list[dict[str, Any]] = []
        for statement in statements:
            period_end = str(statement.get("period_end") or "")[:10]
            if not period_end or period_end > end.isoformat():
                continue
            eligible.append(statement)

        # Statements come newest first already; keep only the closest periods.
        for statement in eligible[:keep_count]:
            if len(evidence_items) >= MAX_FINANCIAL_EVIDENCE:
                break

            metrics = _keep_financial_metrics(
                statement_type,
                statement.get("data") or {},
            )
            if not metrics:
                continue

            period_end = str(statement.get("period_end"))[:10]
            evidence_items.append(
                {
                    "id": f"financial_{counter}",
                    "type": "confirmed_fact",
                    "title": (
                        f"{company.symbol} {statement_type} statement "
                        f"({period_type}) for period ending {period_end}"
                    ),
                    "facts": {
                        "statement_type": statement_type,
                        "period_type": period_type,
                        "period_end": period_end,
                        "reported_at": statement.get("reported_at"),
                        "currency": statement.get("currency"),
                        "metrics": metrics,
                        "note": (
                            "Reported financial figures. Publication date may "
                            "differ from period end, and figures may later be "
                            "restated."
                        ),
                    },
                }
            )
            counter += 1

    return evidence_items


# ----------------------------------------------------------------------------
# 6. Evidence collection: news articles
# ----------------------------------------------------------------------------
def _load_news_evidence(
    db: Session,
    company: Company,
    start: date,
    end: date,
    warnings: list[str],
) -> list[dict[str, Any]]:
    """
    Fetch company news for the selected range (news_service expands it by
    ±2 days) and download readable text from the top article URLs.

    The LLM API cannot browse links itself, so the backend extracts article
    page text and includes bounded excerpts in the evidence package. Fetch
    failures are reported as warnings and fall back to title/summary.
    """
    try:
        result = news_service.get_news(
            db,
            company.symbol,
            start,
            end,
            limit=MAX_NEWS_EVIDENCE,
        )
    except HTTPException as exc:
        warnings.append(f"news: {exc.detail}")
        return []

    for warning in result.get("warnings") or []:
        warnings.append(f"news: {warning}")

    articles = result.get("articles", [])[:MAX_NEWS_EVIDENCE]
    if not articles:
        return []

    # Fetch a limited number of article pages in parallel so analysis latency
    # stays bounded even if a news site is slow.
    fetch_results: dict[int, dict[str, Any]] = {}
    to_fetch = articles[:MAX_ARTICLE_FETCHES]

    if to_fetch:
        worker_count = min(ARTICLE_FETCH_WORKERS, len(to_fetch))
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            futures = {
                index: pool.submit(
                    fetch_article_content,
                    article.get("url"),
                    MAX_ARTICLE_TEXT_CHARS,
                )
                for index, article in enumerate(to_fetch)
            }
            for index, future in futures.items():
                try:
                    fetch_results[index] = future.result()
                except Exception as exc:  # Defensive: keep other articles
                    fetch_results[index] = {
                        "ok": False,
                        "text": "",
                        "error": str(exc),
                    }

    evidence_items: list[dict[str, Any]] = []
    failed_fetches: list[str] = []

    for index, article in enumerate(articles):
        evidence_id = f"news_{index + 1}"
        title = article.get("title") or "Untitled article"

        summary = (article.get("summary") or "").strip()
        if len(summary) > MAX_NEWS_SUMMARY_CHARS:
            summary = summary[:MAX_NEWS_SUMMARY_CHARS].rstrip() + "..."

        article_text: str | None = None
        content_note: str | None = None

        if index < MAX_ARTICLE_FETCHES:
            fetched = fetch_results.get(index) or {}
            if fetched.get("ok") and fetched.get("text"):
                article_text = str(fetched["text"]).strip()
                content_note = (
                    "Extracted by the backend from the article URL."
                )
            else:
                error = fetched.get("error") or "no readable text"
                content_note = (
                    f"Full article text unavailable ({error}); "
                    "rely on title and summary only."
                )
                failed_fetches.append(f"{evidence_id}: {error}")
        else:
            content_note = (
                "Full article text not fetched for this item; "
                "rely on title and summary only."
            )

        facts: dict[str, Any] = {
            "title": title,
            "publisher": article.get("publisher"),
            "published_at": article.get("published_at"),
            "summary": summary or None,
            "url": article.get("url"),
            "provider": article.get("provider"),
            "article_text": article_text,
            "article_content_note": content_note,
        }

        evidence_items.append(
            {
                "id": evidence_id,
                "type": "news_article",
                "title": title,
                "facts": facts,
            }
        )

    if failed_fetches:
        warning_list = "; ".join(failed_fetches[:3])
        if len(failed_fetches) > 3:
            warning_list += f"; +{len(failed_fetches) - 3} more"
        warnings.append(
            f"article fetch: {len(failed_fetches)} page(s) could not be "
            f"read ({warning_list})"
        )

    return evidence_items


# ----------------------------------------------------------------------------
# 7. Build evidence package and prompt
# ----------------------------------------------------------------------------
def _build_sources(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Convert internal evidence items into a response-friendly sources list.
    News entries include url/publisher/published_at so the UI can link to them.
    """
    sources: list[dict[str, Any]] = []
    for item in evidence:
        facts = item.get("facts") or {}
        source: dict[str, Any] = {
            "id": item["id"],
            "type": item["type"],
            "title": item.get("title"),
        }

        if item["type"] == "news_article":
            source.update(
                {
                    "publisher": facts.get("publisher"),
                    "published_at": facts.get("published_at"),
                    "url": facts.get("url"),
                    "provider": facts.get("provider"),
                    "content_fetched": bool(facts.get("article_text")),
                }
            )
        elif item["type"] == "confirmed_fact":
            source.update(
                {
                    "period_end": facts.get("period_end"),
                    "reported_at": facts.get("reported_at"),
                    "currency": facts.get("currency"),
                    "statement_type": facts.get("statement_type"),
                }
            )
        elif item["id"] == "benchmark_1":
            source.update(
                {
                    "benchmark_symbol": facts.get("benchmark_symbol"),
                    "benchmark_name": facts.get("benchmark_name"),
                }
            )
        elif item["id"] == "price_1":
            source.update(
                {
                    "symbol": facts.get("symbol"),
                    "first_trading_date": facts.get("first_trading_date"),
                    "last_trading_date": facts.get("last_trading_date"),
                }
            )

        sources.append(source)
    return sources


def _build_prompts(
    company: Company,
    start: date,
    end: date,
    price_facts: dict[str, Any],
    market_comparison: dict[str, Any] | None,
    evidence: list[dict[str, Any]],
) -> tuple[str, str]:
    system_prompt = """You are EquityLens, a cautious financial research assistant.
Your job is to explain a historical stock price movement using ONLY the evidence provided by the user.

Rules:
1. Do not invent facts, dates, numbers, quotations, articles, or causal explanations.
2. Only cite evidence IDs that appear in the provided evidence list (for example price_1, benchmark_1, financial_1, news_1).
3. Clearly separate:
   - Confirmed facts: reported financial figures or published articles.
   - Observed market data: stock and benchmark price movements.
   - Possible explanations: interpretations supported by timing and evidence, never proven causation.
4. News articles coinciding with a price move do NOT prove the article caused it. Use cautious wording such as "coincided with", "may be related to", or "is consistent with".
5. Each news evidence item may include `article_text`, which the backend extracted from the article's source URL. Use that supplied text as article content when present. Do not claim to have browsed the web beyond the supplied excerpts.
6. If the evidence is insufficient to identify a cause, say so explicitly in the summary and limitations.
7. Be concise and factual. Mention the stock's percentage move and the benchmark comparison when available.
8. Length limits: summary at most 120 words; at most 4 possible_factors; each explanation at most 45 words; at most 4 limitations, each at most 25 words. This keeps the JSON complete and valid.
9. Return ONLY valid JSON (no markdown fences, no extra text) with exactly this structure:
{
  "summary": "short overall explanation",
  "possible_factors": [
    {
      "explanation": "what the evidence suggests",
      "evidence_ids": ["news_1"],
      "evidence_strength": "low" | "medium" | "high",
      "scope": "company_specific" | "sector" | "market_wide" | "unclear"
    }
  ],
  "limitations": ["important limitation or missing evidence"]
}
If no factor is supported by the evidence, return an empty possible_factors list."""

    payload = {
        "company": {
            "symbol": company.symbol,
            "name": company.name,
            "exchange": company.exchange,
            "sector": company.sector,
            "industry": company.industry,
            "currency": company.currency,
        },
        "selected_period": {
            "start": start.isoformat(),
            "end": end.isoformat(),
        },
        "price_summary": price_facts,
        "market_comparison": market_comparison,
        "evidence": evidence,
    }

    user_prompt = (
        "Explain the stock price movement for the selected period using the "
        "evidence package below. Cite only the provided evidence IDs.\n\n"
        + json.dumps(payload, ensure_ascii=False, default=str)
    )
    return system_prompt, user_prompt


# ----------------------------------------------------------------------------
# 8. Parse and validate LLM output
# ----------------------------------------------------------------------------
def _extract_json_object(text: str) -> dict[str, Any]:
    """Parse JSON even if the model wraps it in markdown code fences."""
    cleaned = text.strip()

    fence_match = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    start_index = cleaned.find("{")
    end_index = cleaned.rfind("}")
    if start_index != -1 and end_index != -1 and end_index > start_index:
        cleaned = cleaned[start_index : end_index + 1]

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=502,
            detail="AI model returned invalid JSON",
        ) from exc

    if not isinstance(parsed, dict):
        raise HTTPException(
            status_code=502,
            detail="AI model returned an unexpected response shape",
        )
    return parsed


def _validate_llm_output(
    raw_text: str,
    evidence_ids: set[str],
) -> tuple[str, list[dict[str, Any]], list[str]]:
    """
    Validate the model's JSON and enforce evidence grounding.

    - Claims that cite unknown evidence IDs are dropped.
    - Factors with no valid evidence ID are dropped.
    - Strength/scope values are normalized.
    """
    data = _extract_json_object(raw_text)

    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise HTTPException(
            status_code=502,
            detail="AI model returned an analysis without a summary",
        )
    summary = summary.strip()

    raw_factors = data.get("possible_factors")
    if not isinstance(raw_factors, list):
        raw_factors = []

    factors: list[dict[str, Any]] = []
    for item in raw_factors:
        if not isinstance(item, dict):
            continue

        explanation = item.get("explanation")
        if not isinstance(explanation, str) or not explanation.strip():
            continue

        raw_ids = item.get("evidence_ids")
        if not isinstance(raw_ids, list):
            raw_ids = []

        valid_ids: list[str] = []
        seen: set[str] = set()
        for evidence_id in raw_ids:
            id_text = str(evidence_id).strip()
            if id_text in evidence_ids and id_text not in seen:
                seen.add(id_text)
                valid_ids.append(id_text)

        # Ungrounded claims are dropped completely.
        if not valid_ids:
            continue

        strength = str(item.get("evidence_strength") or "low").strip().lower()
        if strength not in VALID_STRENGTHS:
            strength = "low"

        scope = str(item.get("scope") or "unclear").strip().lower()
        if scope not in VALID_SCOPES:
            scope = "unclear"

        factors.append(
            {
                "explanation": explanation.strip(),
                "evidence_ids": valid_ids,
                "evidence_strength": strength,
                "scope": scope,
            }
        )
        if len(factors) >= MAX_FACTORS:
            break

    raw_limitations = data.get("limitations")
    if not isinstance(raw_limitations, list):
        raw_limitations = []

    limitations: list[str] = []
    for item in raw_limitations:
        if isinstance(item, str) and item.strip():
            limitations.append(item.strip())
        if len(limitations) >= MAX_LIMITATIONS:
            break

    if BASE_LIMITATION not in limitations:
        limitations.append(BASE_LIMITATION)

    return summary, factors, limitations


# ----------------------------------------------------------------------------
# 9. Save / update analysis in PostgreSQL
# ----------------------------------------------------------------------------
def save_analysis(
    db: Session,
    company: Company,
    start: date,
    end: date,
    price_change_percent: float | None,
    market_comparison: dict[str, Any] | None,
    summary: str,
    possible_factors: list[dict[str, Any]],
    limitations: list[str],
    sources: list[dict[str, Any]],
    model_name: str,
    prompt_version: str = PROMPT_VERSION,
    _retry: bool = True,
) -> Analysis:
    """
    Insert or update the one analysis row for (symbol, start_date, end_date).
    The unique constraint guarantees no duplicate rows for the same period.
    """
    row = get_cached_analysis(db, company.symbol, start, end)
    now = datetime.now(timezone.utc)

    if row is None:
        row = Analysis(
            symbol=company.symbol,
            start_date=start,
            end_date=end,
        )
        db.add(row)

    row.price_change_percent = price_change_percent
    row.market_comparison = market_comparison
    row.summary = summary
    row.possible_factors = possible_factors
    row.limitations = limitations
    row.sources = sources
    row.model_name = model_name
    row.prompt_version = prompt_version
    row.created_at = now

    try:
        db.commit()
    except IntegrityError:
        # Another request may have inserted the same period at the same time.
        db.rollback()
        if _retry:
            return save_analysis(
                db,
                company,
                start,
                end,
                price_change_percent,
                market_comparison,
                summary,
                possible_factors,
                limitations,
                sources,
                model_name,
                prompt_version,
                _retry=False,
            )
        raise HTTPException(
            status_code=500,
            detail="Could not save analysis",
        )

    db.refresh(row)
    return row


# ----------------------------------------------------------------------------
# 10. Convert DB row to response dict
# ----------------------------------------------------------------------------
def _row_to_dict(
    row: Analysis,
    company: Company,
    from_cache: bool,
    warnings: list[str],
) -> dict[str, Any]:
    return {
        "analysis_id": row.id,
        "symbol": row.symbol,
        "company_name": company.name,
        "period": {
            "start": row.start_date.isoformat(),
            "end": row.end_date.isoformat(),
        },
        "price_change_percent": (
            float(row.price_change_percent)
            if row.price_change_percent is not None
            else None
        ),
        "market_comparison": row.market_comparison,
        "summary": row.summary,
        "possible_factors": row.possible_factors or [],
        "limitations": row.limitations or [],
        "sources": row.sources or [],
        "model_name": row.model_name,
        "prompt_version": row.prompt_version,
        "created_at": _iso(row.created_at),
        "from_cache": from_cache,
        "warnings": warnings,
        "data_mode": "ai_generated",
    }


# ----------------------------------------------------------------------------
# 11. Main function: get_analysis(...)
# ----------------------------------------------------------------------------
def get_analysis(
    db: Session,
    query: str,
    start: date,
    end: date,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """
    Generate or reuse an AI explanation for a stock's selected date range.

    Caching:
      - Historical analyses (period ended > 3 days ago) are reused forever.
      - Recent analyses are reused for 60 minutes.
      - force_refresh=True forces a new LLM call and updates the saved row.
    """
    if start > end:
        raise HTTPException(
            status_code=422,
            detail="'start' must be on or before 'end'",
        )

    company = company_service.resolve_company(db, query)

    cached = get_cached_analysis(db, company.symbol, start, end)
    if (
        cached is not None
        and not force_refresh
        and cached.prompt_version == PROMPT_VERSION
        and is_analysis_fresh(cached)
    ):
        return _row_to_dict(
            cached,
            company,
            from_cache=True,
            warnings=[],
        )

    warnings: list[str] = []

    # 1. Observed stock movement (required).
    price_evidence, price_facts = _load_price_evidence(
        db, company, start, end
    )

    # 2. Benchmark movement (optional).
    benchmark_evidence, benchmark_facts = _load_benchmark_evidence(
        company, start, end, warnings
    )

    price_change_percent = price_facts.get("change_percent")
    market_comparison: dict[str, Any] | None = None
    if benchmark_facts is not None:
        relative = None
        benchmark_change = benchmark_facts.get("change_percent")
        if price_change_percent is not None and benchmark_change is not None:
            relative = _round(price_change_percent - benchmark_change)

        market_comparison = {
            "benchmark_symbol": benchmark_facts.get("benchmark_symbol"),
            "benchmark_name": benchmark_facts.get("benchmark_name"),
            "benchmark_change_percent": benchmark_change,
            "company_change_percent": price_change_percent,
            "relative_performance_percent": relative,
        }

    # 3. Relevant financial statements (optional).
    financial_evidence = _load_financial_evidence(
        db, company, start, end, warnings
    )

    # 4. Relevant news articles (optional).
    news_evidence = _load_news_evidence(
        db, company, start, end, warnings
    )

    evidence: list[dict[str, Any]] = [price_evidence]
    if benchmark_evidence is not None:
        evidence.append(benchmark_evidence)
    evidence.extend(financial_evidence)
    evidence.extend(news_evidence)

    sources = _build_sources(evidence)
    evidence_ids = {item["id"] for item in evidence}

    # 5. Ask the LLM.
    system_prompt, user_prompt = _build_prompts(
        company,
        start,
        end,
        price_facts,
        market_comparison,
        evidence,
    )

    try:
        # Reasoning models spend part of the token budget on hidden thinking,
        # so keep enough room for the full JSON answer.
        raw_response = _llm.generate(
            system_prompt,
            user_prompt,
            max_tokens=3500,
            temperature=0.2,
        )
    except LLMProviderError as exc:
        # If a refresh fails but an older saved analysis exists, serve it.
        if cached is not None:
            warnings.append(f"AI refresh failed; serving saved analysis: {exc}")
            return _row_to_dict(
                cached,
                company,
                from_cache=True,
                warnings=warnings,
            )
        raise HTTPException(
            status_code=502,
            detail=f"AI provider unavailable: {exc}",
        ) from exc

    # 6. Validate output and keep only grounded factors.
    summary, factors, limitations = _validate_llm_output(
        raw_response, evidence_ids
    )

    # Add a limitation note if we had to skip benchmark / financials.
    if benchmark_evidence is None:
        limitations.append(
            "No benchmark index data was available for comparison."
        )
    if not financial_evidence:
        limitations.append(
            "No financial statements were available on or before the selected "
            "period end."
        )
    if not news_evidence:
        limitations.append(
            "No relevant news articles were found for the selected window."
        )

    # 7. Persist and return.
    row = save_analysis(
        db,
        company,
        start,
        end,
        price_change_percent,
        market_comparison,
        summary,
        factors,
        limitations,
        sources,
        model_name=_llm.model_name,
        prompt_version=PROMPT_VERSION,
    )

    return _row_to_dict(
        row,
        company,
        from_cache=False,
        warnings=warnings,
    )
