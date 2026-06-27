"""
Gate 1 — State Coverage Check (§4.2).

Verifies that the MCS holds provisioned RCL data for the submitted STATE value.
"""

from __future__ import annotations

import pandas as pd

from src.conversion.models import Gate1NotFoundError, Gate1RedirectError


def check(
    state: str,
    rcl: pd.DataFrame,
    referral_uris: dict[str, str] | None = None,
    rcl_by_state: dict[str, pd.DataFrame] | None = None,
) -> None:
    """
    Check whether the MCS holds provisioned RCL data for the submitted state.

    Both sides of each RCL record are checked (A1_L and A1_R) because the MCS
    may hold data for a state that appears on either side of road segments.

    rcl_by_state: optional precomputed {state: DataFrame} partition of the
    FULL RCL table (see runtime_state.rcl_by_state) — when provided, state
    coverage is an O(1) dict lookup instead of rescanning and re-upcasing
    every row of `rcl` on every call. Callers must always pass the full-table
    partition here, never a request-scoped narrowed subset: Gate 1 decides
    whether the MCS holds ANY provisioned data for the state at all, which is
    independent of any candidate-set narrowing applied for Gate 2.

    Returns None on success (proceed to Gate 2).
    Raises Gate1RedirectError (→ HTTP 307) if a referral URI is provisioned.
    Raises Gate1NotFoundError (→ HTTP 468) if no data and no referral.
    """
    state_upper = state.upper()
    if rcl_by_state is not None:
        if state_upper in rcl_by_state:
            return
    elif "A1_L" in rcl.columns and "A1_R" in rcl.columns:
        state_mask = (
            rcl["A1_L"].str.upper().eq(state_upper) |
            rcl["A1_R"].str.upper().eq(state_upper)
        )
        if state_mask.any():
            return

    if referral_uris and state_upper in referral_uris:
        raise Gate1RedirectError(referral_uris[state_upper])

    raise Gate1NotFoundError(
        f"MCS holds no provisioned data for state '{state}'"
    )
