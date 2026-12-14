"""Typed structured output for an apply run (browser-use ``output_model_schema``)."""

from pydantic import BaseModel, Field


class ApplicationResult(BaseModel):
    """What the browser agent reports after attempting a submission."""

    submitted: bool = False
    confirmation_id: str | None = None
    status: str = ""
    notes: str = ""
    posting_closed: bool = Field(
        default=False,
        description=(
            "true ONLY when the employer's site itself says this job is closed, filled, expired, "
            "removed or no longer accepting applications; otherwise false"
        ),
    )
