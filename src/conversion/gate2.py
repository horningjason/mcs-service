"""
Gate 2 — Progressive Filter (§4.3 and §6).

The core of the MSAGtoPIDFLO algorithm.  Narrows the RCL candidate set using
submitted ALI fields evaluated in a seven-step sequence (§6.2).

Steps 2–5 are executed as a single compound street-field match: all four legacy
street fields (pre_directional, street, street_type, post_directional) are
evaluated simultaneously against each candidate.  The blank=blank rule applies to
optional fields — when a field is absent from the submitted address, only GIS
records that also have that field blank are retained (preventing false positives
across directional or type variants of the same street name).  If the compound
match produces zero survivors, a fallback diagnostic path reruns the fields
individually to identify which field first drives the count to zero and raises a
specific error.

Side determination (§6.3) occurs at Step 6 and governs the community filter at
Step 7 and the PIDF-LO output field selection in Gate 3.
"""

from __future__ import annotations

import logging
import math
from typing import Optional

import pandas as pd

from src.conversion.models import Gate2Error

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _ci_eq(a, b: str | None) -> bool:
    """Case-insensitive equality; guards against NaN / non-string values."""
    if a is None or b is None:
        return False
    if isinstance(a, float) and math.isnan(a):
        return False
    return str(a).strip().upper() == b.strip().upper()


def _populated(val) -> bool:
    """True if val is a non-blank string or a finite number."""
    if val is None:
        return False
    if isinstance(val, float) and math.isnan(val):
        return False
    return bool(str(val).strip())


def _field_match(submitted_val: str | None, gis_val) -> bool:
    """
    Compound match rule for one street-field pair (blank=blank semantics).

    submitted populated, gis populated → case-insensitive equality
    submitted populated, gis blank     → False
    submitted blank,     gis populated → False
    submitted blank,     gis blank     → True
    """
    sub_pop = bool(submitted_val and submitted_val.strip())
    gis_pop = _populated(gis_val)
    if sub_pop and gis_pop:
        return str(gis_val).strip().upper() == submitted_val.strip().upper()
    return sub_pop == gis_pop  # both blank → True; one blank → False


def _field_match_series(gis_col: pd.Series, submitted_val: str | None) -> pd.Series:
    """
    Vectorized equivalent of _field_match() for one street-field column
    (blank=blank semantics) — used by the compound mask in Steps 2–5.
    """
    cleaned = gis_col.fillna("").astype(str).str.strip()
    if submitted_val:
        return cleaned.str.upper().eq(submitted_val.strip().upper())
    return cleaned.eq("")


def _parity_ok(hno: int, parity_val) -> bool:
    """
    Evaluate the parity constraint for one side of a candidate record (§6.2 Step 6).
    O=odd only, E=even only, B=both, 0=no data (treat as B), blank=B, Z=excluded.
    """
    p = str(parity_val).strip().upper() if parity_val is not None else ""
    if p == "O":
        return hno % 2 == 1
    if p == "E":
        return hno % 2 == 0
    if p in ("B", "0", ""):
        return True
    if p == "Z":
        # Address range 0-0; side is excluded from evaluation regardless of HNO.
        return False
    log.warning("Unrecognized Parity value %r — treating as excluded", parity_val)
    return False


def _parity_series(col: pd.Series, hno: int) -> pd.Series:
    """
    Vectorized equivalent of _parity_ok() for one side's parity column
    (§6.2 Step 6) — used by the bulk range/parity filter in Step 6.
    O=odd only, E=even only, B=both, 0=no data (treat as B), blank=B, Z=excluded.
    """
    p = col.fillna("").astype(str).str.strip().str.upper()
    odd = hno % 2 == 1

    valid = pd.Series(False, index=p.index)
    valid |= p.eq("O") & odd
    valid |= p.eq("E") & (not odd)
    valid |= p.isin(["B", "0", ""])
    # "Z" is excluded regardless of HNO — never set True above.

    unrecognized = p[~p.isin(["O", "E", "B", "0", "", "Z"])].unique()
    for val in unrecognized:
        log.warning("Unrecognized Parity value %r — treating as excluded", val)

    return valid


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def run(
    house_number: int,
    state: str,
    street: str,
    community: str,
    rcl: pd.DataFrame,
    *,
    pre_directional: Optional[str] = None,
    street_type: Optional[str] = None,
    post_directional: Optional[str] = None,
    rcl_by_state: Optional[dict[str, pd.DataFrame]] = None,
) -> tuple[dict, str]:
    """
    Execute the progressive filter against the provisioned RCL data (§6.2).

    Returns (matched_record, determined_side) where matched_record is the
    single surviving RCL row as a dict and determined_side is 'L' or 'R'.

    Raises Gate2Error (→ HTTP 468) when the candidate set reaches zero at any
    step or when more than one candidate remains after all applicable steps.

    Steps 2–5 are a compound street-field match evaluated simultaneously:
      - pre_directional  ↔ LSt_PreDir  (blank=blank: absent means GIS must also be blank)
      - street           ↔ LSt_Name    (always required; populated must match populated)
      - street_type      ↔ LSt_Typ     (blank=blank; column check skipped if absent from RCL)
      - post_directional ↔ LSt_PosDir  (blank=blank; column check skipped if absent from RCL)
    If the compound match yields zero survivors, a fallback diagnostic path
    reruns the fields sequentially to identify the first zero-producing field
    and raises a specific Gate2Error; that path never returns a result.

    Step 6 performs house number range + parity + side determination (§6.3).
    Step 7 applies the MSAG community name filter on the determined side.

    Args:
        house_number:     Submitted HOUSE NUMBER (non-negative integer).
        state:            Submitted STATE (two-letter abbreviation).
        street:           Submitted STREET (matched against LSt_Name).
        community:        Submitted COMMUNITY (matched against MSAGComm_L/R).
        rcl:              Provisioned RCL DataFrame (loaded at startup).
        pre_directional:  Submitted DIR; blank means GIS LSt_PreDir must also be blank.
        street_type:      Submitted street type; blank means GIS LSt_Typ must also be blank
                          (when column exists).
        post_directional: Submitted POD; blank means GIS LSt_PosDir must also be blank
                          (when column exists).
        rcl_by_state:     Optional precomputed {state: DataFrame} partition of rcl
                          (see runtime_state.rcl_by_state). When provided, Step 1
                          becomes a direct lookup instead of a full-table scan.
    """
    state_upper = state.upper()

    # Step 1 — State (§6.2 Step 1)
    # Both sides checked because side is not yet determined. When rcl_by_state
    # is supplied, the partition built at GIS-load time already reflects this
    # same A1_L/A1_R match, so no per-request scan of the full table is needed.
    if rcl_by_state is not None:
        candidates = rcl_by_state.get(state_upper, pd.DataFrame())
    else:
        mask1 = (
            rcl["A1_L"].fillna("").str.upper().eq(state_upper) |
            rcl["A1_R"].fillna("").str.upper().eq(state_upper)
        )
        candidates = rcl[mask1]
    if candidates.empty:
        raise Gate2Error(f"No records match state '{state}'")

    # Steps 2–5 — Compound street-field match (§6.2 Steps 2–5)
    #
    # All four legacy street fields are evaluated in a single mask so that a
    # candidate must satisfy every applicable constraint simultaneously.  The
    # blank=blank rule prevents false positives: when the submitted address omits
    # a directional or street type, only segments with a matching blank in the GIS
    # survive, rather than matching across all directional or type variants of the
    # street name.
    has_lst_typ    = "LSt_Typ"    in candidates.columns
    has_lst_posdir = "LSt_PosDir" in candidates.columns

    dir_val  = (pre_directional  or "").strip() or None
    st_val   = street.strip()
    type_val = (street_type      or "").strip() or None
    pod_val  = (post_directional or "").strip() or None

    def _compound_mask(df: pd.DataFrame) -> pd.Series:
        mask = _field_match_series(df["LSt_PreDir"], dir_val)
        mask &= _field_match_series(df["LSt_Name"], st_val)
        if has_lst_typ:
            mask &= _field_match_series(df["LSt_Typ"], type_val)
        if has_lst_posdir:
            mask &= _field_match_series(df["LSt_PosDir"], pod_val)
        return mask

    compound = candidates[_compound_mask(candidates)]

    if compound.empty:
        # Fallback diagnostic: re-run fields sequentially against Step 1 survivors
        # to pinpoint which field first reduces the count to zero.
        diag = candidates

        # Step 2 — Pre-directional (diagnostic)
        if dir_val:
            diag = diag[diag["LSt_PreDir"].apply(lambda v: _field_match(dir_val, v))]
            if diag.empty:
                raise Gate2Error(f"No records match pre-directional '{dir_val}'")

        # Step 3 — Street name (diagnostic)
        diag = diag[diag["LSt_Name"].apply(lambda v: _ci_eq(v, st_val))]
        if diag.empty:
            raise Gate2Error(f"No records match street name '{st_val}'")

        # Step 4 — Street type (diagnostic; OR-blank softness preserved to reach the true failure)
        if type_val and has_lst_typ:
            diag = diag[diag["LSt_Typ"].apply(
                lambda v: _ci_eq(v, type_val) or not _populated(v)
            )]
            if diag.empty:
                raise Gate2Error(f"No records match street type '{type_val}'")

        # Step 5 — Post-directional (diagnostic)
        if pod_val and has_lst_posdir:
            diag = diag[diag["LSt_PosDir"].apply(lambda v: _field_match(pod_val, v))]
            if diag.empty:
                raise Gate2Error(f"No records match post-directional '{pod_val}'")

        raise Gate2Error("No records match the submitted street fields")

    candidates = compound

    # Step 6 — House Number Range + Parity + Side Determination (§6.2 Step 6, §6.3)
    # A side is valid only when range containment AND parity are both satisfied.
    # Parity_L/R: O=odd, E=even, B=both, 0/blank=B, Z=excluded. (GAP-MCS-003 closed.)
    # A record matching both sides contributes two tuples; Step 7 resolves ambiguity.
    def _range_ok(from_col: Optional[pd.Series], to_col: Optional[pd.Series]) -> pd.Series:
        if from_col is None or to_col is None:
            return pd.Series(False, index=candidates.index)
        fl = pd.to_numeric(from_col, errors="coerce")
        tl = pd.to_numeric(to_col, errors="coerce")
        return fl.notna() & tl.notna() & (fl <= house_number) & (house_number <= tl)

    parity_l_col = candidates["Parity_L"] if "Parity_L" in candidates.columns \
        else pd.Series(None, index=candidates.index)
    parity_r_col = candidates["Parity_R"] if "Parity_R" in candidates.columns \
        else pd.Series(None, index=candidates.index)

    left_valid = _range_ok(
        candidates.get("FromAddr_L"), candidates.get("ToAddr_L")
    ) & _parity_series(parity_l_col, house_number)
    right_valid = _range_ok(
        candidates.get("FromAddr_R"), candidates.get("ToAddr_R")
    ) & _parity_series(parity_r_col, house_number)

    side_candidates: list[tuple[dict, str]] = []
    for idx, row in candidates[left_valid | right_valid].iterrows():
        r = row.to_dict()
        if left_valid.loc[idx]:
            side_candidates.append((r, "L"))
        if right_valid.loc[idx]:
            side_candidates.append((r, "R"))

    if not side_candidates:
        raise Gate2Error(
            f"House number {house_number} falls outside all address ranges"
        )

    # Step 7 — MSAG Community Name, side-specific (§6.2 Step 7)
    side_candidates = [
        (r, s) for r, s in side_candidates
        if _ci_eq(r.get(f"MSAGComm_{s}"), community)
    ]
    if not side_candidates:
        raise Gate2Error(
            f"No records match community '{community}' on the determined side"
        )

    # Log surviving candidates so GIS data issues can be diagnosed.
    _log_candidates(side_candidates)

    # Terminal check (§6.1)
    if len(side_candidates) > 1:
        raise Gate2Error(
            f"Ambiguous: {len(side_candidates)} candidates remain after all filter steps"
        )

    matched_record, determined_side = side_candidates[0]
    return matched_record, determined_side


def _log_candidates(side_candidates: list[tuple[dict, str]]) -> None:
    """Log the NGUIDs and sides of all surviving Gate 2 candidates."""
    if not side_candidates:
        return
    log.info(
        "Gate 2 survivors: %d candidate(s) after all filter steps", len(side_candidates)
    )
    for rec, side in side_candidates:
        nguid = rec.get("NGUID") or rec.get("NgUID") or rec.get("nguid") or "(no NGUID)"
        log.info("  side=%s NGUID=%s", side, nguid)
