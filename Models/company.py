from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class CompanyResponse(BaseModel):
    """Public company profile fields returned by the companies routes."""

    symbol: str
    name: str
    exchange: str | None = None
    sector: str | None = None
    industry: str | None = None
    currency: str | None = None
    source: str | None = None
    fetched_at: datetime | None = None

    # Allows Pydantic to read fields directly from SQLAlchemy objects.
    model_config = ConfigDict(from_attributes=True)


class CompanySearchResponse(BaseModel):
    """Search response for the frontend autocomplete / company picker."""

    query: str
    count: int
    results: list[CompanyResponse] = Field(default_factory=list)
    source: str = "local_db"
