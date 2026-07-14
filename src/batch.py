"""
Batch MSAG-to-PIDF-LO conversion endpoint helper.

Accepts an uploaded NENA STA-015 Version 2.1 fixed-length ALI source data file
(.dat), processes each 'I' (insert) record through the converter, and returns a
ZIP containing converted.dat (successes) and failed.dat (non-200 outcomes).
"""

from __future__ import annotations

import io
import logging
import zipfile
from typing import Callable

import pandas as pd
from fastapi import HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import ValidationError

from src import runtime_state
from src.conversion.models import MsagAddress

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Fixed-width field extraction
# ---------------------------------------------------------------------------

def _one_line(text: str) -> str:
    """Collapse a multi-line error message to a single line, dropping pydantic help URLs."""
    parts = (p.strip() for p in text.splitlines() if p.strip())
    return " | ".join(p for p in parts if not p.startswith("For further information visit"))


def _field(line: str, start: int, end: int) -> str | None:
    """Extract a field by 1-based start/end positions; return None if blank."""
    val = line[start - 1:end]
    s = val.strip()
    return s if s else None


def _parse_record(line: str) -> dict:
    """
    Parse one 'I' record into a dict of raw STA-015 v2.1 field values, per
    NENA-STA-015.10.1-2026 §5 ("Version 2.1 Format for Data Exchange").

    class_of_service/type_of_service/esn/main_tn/extract_date/county_id/
    company_id are positioned to match the standard exactly (Main TN combines
    the standard's separate Main NPA + Main Number fields, 231-240, mirroring
    how `tn` already combines NPA + Calling Number at 2-11). These fields are
    not consumed anywhere downstream — they reach batch output verbatim via
    the untouched original 512-character line, not via reconstruction from
    this dict — so correct positions only matter if something starts reading
    them directly in the future.
    """
    return {
        "tn":               _field(line,   2,  11),
        "house_number":     _field(line,  12,  21),
        "house_suffix":     _field(line,  22,  25),
        "pre_directional":  _field(line,  26,  27),
        "street_name":      _field(line,  28,  87),
        "street_suffix":    _field(line,  88,  91),
        "post_directional": _field(line,  92,  93),
        "community":        _field(line,  94, 125),
        "state":            _field(line, 126, 127),
        "location":         _field(line, 128, 187),
        "customer_name":    _field(line, 188, 219),
        "class_of_service": _field(line, 220, 220),
        "type_of_service":  _field(line, 221, 221),
        "esn":              _field(line, 226, 230),
        "main_tn":          _field(line, 231, 240),
        "extract_date":     _field(line, 251, 256),
        "county_id":        _field(line, 257, 260),
        "company_id":       _field(line, 261, 265),
    }


# ---------------------------------------------------------------------------
# Community pre-filter (batch-only optimization)
# ---------------------------------------------------------------------------

def _partition_by_state(rcl_subset: pd.DataFrame) -> dict[str, pd.DataFrame]:
    """
    Partition rcl_subset by state, mirroring server._build_rcl_by_state() but
    parameterized over an arbitrary DataFrame instead of the global
    runtime_state.rcl — used so gate2.run()'s Step 1 can look up a state's
    candidates directly within the (already community-narrowed) rcl_subset.
    """
    if rcl_subset.empty or "A1_L" not in rcl_subset.columns or "A1_R" not in rcl_subset.columns:
        return {}
    a1_l = rcl_subset["A1_L"].fillna("").str.upper()
    a1_r = rcl_subset["A1_R"].fillna("").str.upper()
    return {
        state: rcl_subset[a1_l.eq(state) | a1_r.eq(state)]
        for state in pd.concat([a1_l, a1_r]).unique()
        if state
    }


# ---------------------------------------------------------------------------
# Batch processor
# ---------------------------------------------------------------------------

def build_batch_zip(
    raw: bytes,
    converter: Callable[..., tuple[int, dict]],
    on_progress: Callable[[int, int, int], None] | None = None,
) -> bytes:
    """
    Core synchronous batch pipeline: decode raw (a fixed-width STA-015 v2.1
    file's bytes), run every 'I' record through converter, and return the
    result ZIP as bytes.

    Factored out of process_batch() so src/batch_jobs.py can run it on a
    background thread and report real per-record progress via on_progress
    (processed_count, total_count, record_http_status) — process_batch()
    itself calls this with on_progress=None and is otherwise unchanged.
    record_http_status lets a caller tally success/failure live without
    re-parsing the ZIP. If on_progress raises, the exception propagates out
    of build_batch_zip immediately (no ZIP is built) — src/batch_jobs.py
    uses this to implement cancellation.
    """
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")

    lines = text.splitlines()

    # First pass: collect every unique non-blank COMMUNITY value present in
    # this batch file, so the RCL working set queried by gate2.run() for
    # every record in the loop below can be narrowed up front. Safe because
    # any record's true match must have MSAGComm_L/R equal to that record's
    # own submitted community — which, by construction, is itself one of the
    # values collected here — so this can never exclude a row a record would
    # otherwise have matched. Also counts total 'I' records so on_progress
    # callers know the denominator before the second pass starts.
    communities: set[str] = set()
    total_records = 0
    for line in lines:
        if not line or line[0] != "I":
            continue
        total_records += 1
        c = _field(line, 94, 125)
        if c:
            communities.add(c.upper())

    if (
        communities
        and "MSAGComm_L" in runtime_state.rcl.columns
        and "MSAGComm_R" in runtime_state.rcl.columns
    ):
        msag_l = runtime_state.rcl["MSAGComm_L"].fillna("").str.strip().str.upper()
        msag_r = runtime_state.rcl["MSAGComm_R"].fillna("").str.strip().str.upper()
        rcl_subset = runtime_state.rcl[msag_l.isin(communities) | msag_r.isin(communities)]
    else:
        rcl_subset = runtime_state.rcl.iloc[0:0]

    rcl_subset_by_state = _partition_by_state(rcl_subset)

    log.info(
        "Batch community pre-filter: %d unique communit%s found — rcl_subset "
        "has %d row(s) (full RCL table: %d)",
        len(communities), "y" if len(communities) == 1 else "ies",
        len(rcl_subset), len(runtime_state.rcl),
    )

    success_lines: list[str] = []
    failure_lines: list[str] = []
    processed = 0

    for line in lines:
        if not line or line[0] != "I":
            continue

        # Preserve exactly 512 characters for output; pad short lines.
        original = line[:512].ljust(512)

        fields = _parse_record(line)

        try:
            house_raw = fields["house_number"]
            if house_raw is None:
                raise ValueError("House Number field is blank")
            address = MsagAddress(
                houseNumber=int(house_raw),
                houseSuffix=fields["house_suffix"],
                preDirectional=fields["pre_directional"],
                street=fields["street_name"] or "",
                streetType=fields["street_suffix"],
                postDirectional=fields["post_directional"],
                community=fields["community"] or "",
                state=fields["state"] or "",
                location=fields["location"],
            )
            # rcl_subset is narrowed by communities seen anywhere in this
            # batch, not by state — so a state can end up with zero rows in
            # the subset (every row for that state used a community absent
            # elsewhere in the file). In that case the subset can't help this
            # record at all, and gate2.run()'s own Step 1 would raise a
            # misleading "No records match state" error before ever reaching
            # the real (street/house-number/community) reason. Detect that
            # up front via the same by-state partition gate2.run() would
            # consult, and fall back to the full table for this one record so
            # it gets the exact message the unfiltered path would produce.
            if address.state in rcl_subset_by_state:
                status, body = converter(address, rcl=rcl_subset, rcl_by_state=rcl_subset_by_state)
            else:
                status, body = converter(address)
        except (ValidationError, ValueError, TypeError) as exc:
            status = 454
            body = {"error": str(exc)}

        if status == 200:
            pidf_lo = body.get("pidfLoAddress", "")
            success_lines.append(f"{original}\t{pidf_lo}")
        else:
            error_detail = _one_line(body.get("error", body.get("Location", str(body))))
            failure_lines.append(f"{original}\t{status}\t{error_detail}")

        processed += 1
        if on_progress is not None:
            on_progress(processed, total_records, status)

    del rcl_subset

    total = len(success_lines) + len(failure_lines)
    summary_lines = [
        f"MCS Batch Conversion Summary",
        f"{'=' * 30}",
        f"Total records processed : {total}",
        f"Successfully converted  : {len(success_lines)}",
        f"Failed                  : {len(failure_lines)}",
    ]

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("converted.dat", "\n".join(success_lines))
        zf.writestr("failed.dat", "\n".join(failure_lines))
        zf.writestr("summary.txt", "\n".join(summary_lines))

    return buf.getvalue()


async def process_batch(
    file: UploadFile,
    converter: Callable[..., tuple[int, dict]],
) -> StreamingResponse:
    filename = file.filename or ""
    if not filename.lower().endswith(".dat"):
        raise HTTPException(
            status_code=400,
            detail="Only .dat files are accepted by this endpoint.",
        )

    raw = await file.read()
    zip_bytes = build_batch_zip(raw, converter)

    return StreamingResponse(
        io.BytesIO(zip_bytes),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=mcs_batch_results.zip"},
    )
