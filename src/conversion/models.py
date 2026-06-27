"""
Core data models and gate failure types for the MCS MSAGtoPIDFLO service.
"""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator
from typing import Optional

US_STATE_ABBREVIATIONS = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA",
    "HI", "ID", "IL", "IN", "IA", "KS", "KY", "LA", "ME", "MD",
    "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ",
    "NM", "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC",
    "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY",
    "DC", "AS", "GU", "MP", "PR", "VI",
}


# ---------------------------------------------------------------------------
# HTTP Request / Response models
# ---------------------------------------------------------------------------

class MsagAddress(BaseModel):
    """MSAG-formatted ALI record submitted in an MSAGtoPIDFLO request."""

    houseNumber: int = Field(..., ge=0)
    houseSuffix: Optional[str] = None
    preDirectional: Optional[str] = None
    street: str = Field(..., min_length=1)
    streetType: Optional[str] = None
    postDirectional: Optional[str] = None
    community: str = Field(..., min_length=1)
    state: str = Field(..., min_length=2, max_length=2)
    location: Optional[str] = None

    @field_validator("state")
    @classmethod
    def validate_state(cls, v: str) -> str:
        upper = v.upper()
        if upper not in US_STATE_ABBREVIATIONS:
            raise ValueError(f"'{v}' is not a valid US state abbreviation")
        return upper

    @field_validator("street", "community", mode="before")
    @classmethod
    def reject_blank(cls, v: str) -> str:
        if isinstance(v, str) and not v.strip():
            raise ValueError("field must not be blank")
        return v


class PidfLoData(BaseModel):
    """Successful MSAGtoPIDFLO response body."""
    pidfLoAddress: str


# ---------------------------------------------------------------------------
# Gate failure types
# ---------------------------------------------------------------------------

class Gate0Error(Exception):
    """Structural conformance failure (§4.1) → HTTP 454."""


class Gate1RedirectError(Exception):
    """State covered by another MCS (§4.2) → HTTP 307."""
    def __init__(self, referral_uri: str) -> None:
        self.referral_uri = referral_uri


class Gate1NotFoundError(Exception):
    """State not covered by this MCS (§4.2) → HTTP 468."""


class Gate2Error(Exception):
    """Progressive filter failure — zero or ambiguous match (§4.3) → HTTP 468."""
    def __init__(self, reason: str) -> None:
        self.reason = reason


class Gate3Error(Exception):
    """PIDF-LO assembly failure — required GIS field absent (§4.4) → HTTP 454."""
