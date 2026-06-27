"""
Gate 0 — Structural Conformance Check (§4.1).

Verifies that the submitted MSAG record contains all required fields with valid
types before any GIS data is consulted.
"""

from src.conversion.models import Gate0Error, US_STATE_ABBREVIATIONS


def check(
    house_number: int,
    street: str,
    community: str,
    state: str,
) -> None:
    """
    Validate structural conformance of the submitted MSAG address fields.

    Returns None on success. Raises Gate0Error (→ HTTP 454) if any required
    field is absent or fails its basic type constraint.

    Note: Pydantic model validation catches most Gate 0 failures before this
    function is called; these checks are the belt-and-suspenders pass that
    covers values that bypass model parsing (e.g. programmatic callers).
    """
    errors: list[str] = []

    if house_number < 0:
        errors.append("HOUSE NUMBER must be a non-negative integer")
    if not street or not street.strip():
        errors.append("STREET must be present and non-empty")
    if not community or not community.strip():
        errors.append("COMMUNITY must be present and non-empty")
    if not state or len(state.strip()) != 2 or state.upper() not in US_STATE_ABBREVIATIONS:
        errors.append("STATE must be a valid two-letter US state abbreviation")

    if errors:
        raise Gate0Error("; ".join(errors))
