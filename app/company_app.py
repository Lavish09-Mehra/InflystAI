# ============================================================================
# company_app.py
# API routes for company search and company profile lookup.
#
# Routes:
#   GET /companies/search?q=...   -> search/autocomplete companies
#   GET /companies/{symbol}       -> get one company profile
#
# Both routes require a valid Bearer token, like /market.
# ============================================================================

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from Models.company import CompanyResponse, CompanySearchResponse
from app.security import get_current_user
from app.services import company_service
from database.playground import SessionLocal

companies = APIRouter(tags=["companies"])


@companies.get("/companies/search", response_model=CompanySearchResponse)
def search_companies_route(
    q: str = Query(
        min_length=1,
        max_length=100,
        description="Company name or ticker to search for",
    ),
    limit: int = Query(
        default=10,
        ge=1,
        le=20,
        description="Maximum number of results",
    ),
    current_user: str = Depends(get_current_user),
):
    """Search local companies first, then ask the provider if none are found."""
    db: Session = SessionLocal()
    try:
        results, source = company_service.search_companies_with_fallback(
            db, q, limit
        )
        return {
            "query": q,
            "count": len(results),
            "results": results,
            "source": source,
        }
    finally:
        db.close()


# NOTE: /companies/search must be declared before /companies/{symbol},
# otherwise FastAPI could treat "search" as a symbol.
@companies.get("/companies/{symbol}", response_model=CompanyResponse)
def get_company_route(
    symbol: str,
    current_user: str = Depends(get_current_user),
):
    """Get a company profile by ticker (or name)."""
    db: Session = SessionLocal()
    try:
        company = company_service.resolve_company(db, symbol)
        company = company_service.refresh_if_stale(db, company)
        return company
    finally:
        db.close()
