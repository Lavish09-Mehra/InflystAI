from datetime import date
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

TimelinePreset = Literal["1d", "7d", "1m", "3m", "1y", "max"]

class MarketRequest(BaseModel):
    """Request body for opening a company's market dashboard.
    The user sends either a company name or a symbol in `query`.
    They may optionally choose a timeline preset or a custom start/end range.
    If neither is provided, the backend uses the default timeline (1d).
    """
    #This automatically removes whitespace from strings.
    model_config = ConfigDict(str_strip_whitespace=True)
    query: str = Field(
        min_length=1,
        max_length=100,
        description="Company name or ticker symbol (e.g. 'Tata' or 'TCS.NS')",
    )
    timeline: TimelinePreset | None = Field(
        default=None,
        description="Preset timeline: 1d, 7d, 1m, 3m, 1y, max. Defaults to 1d.",
    )
    start: date | None = Field(
        default=None,
        description="Start date for a custom range (YYYY-MM-DD)",
    )
    end: date | None = Field(
        default=None,
        description="End date for a custom range (YYYY-MM-DD)",
    )

    @model_validator(mode="after")
    def validate_timeline(self):
        has_custom_range = self.start is not None or self.end is not None

        if self.timeline is not None and has_custom_range:
            raise ValueError(
                "Provide either 'timeline' or 'start'/'end', not both"
            )

        if has_custom_range:
            if self.start is None or self.end is None:
                raise ValueError(
                    "Both 'start' and 'end' are required for a custom range"
                )
            if self.start > self.end:
                raise ValueError("'start' must be on or before 'end'")

        return self
