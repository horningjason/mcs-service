"""
FastAPI server — MCS MSAGtoPIDFLO service entry point.

POST /MsagToPidfLo accepts Content-Type: application/json whose body is a
JSON string containing a STA-015 Version 4 StreetAddressType XML document
(i3-msag-conversion.yaml, NENA-STA-010.3f-2021 §4.4.2).  The XML is parsed
to extract address components, which are validated into MsagAddress and passed
through the four-gate algorithm.  PIDF-LO XML is returned on success.

Environment variables:
    MCS_GPKG_PATH              Path to the GeoPackage file, or a directory
                               containing exactly one .gpkg file (auto-discovered
                               by extension — required for real use)
    MCS_REFERRAL_URIS          JSON object mapping state abbrev → referral URI
                               e.g. '{"TX":"https://mcs-tx.example.com/MsagToPidfLo"}'
    MCS_SERVER_URI             Server URI reported in logging (default: mcs.example.com)
    LVF_SSAP_LAYER             Not used — MCS consults RCL only (§3.1)
    MCS_RCL_LAYER              GeoPackage layer name (default: RoadCenterLine)
"""

from __future__ import annotations

import logging
import os
import time
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from typing import Optional

from dotenv import load_dotenv
load_dotenv()

import io

import pandas as pd
from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.middleware.base import BaseHTTPMiddleware

from i3_fe_core.time.ntp import NtpClient

from src import runtime_state
from src.app import lifecycle
from src.core_components import build_core_components
from src.conversion import gate0, gate1, gate2, pidflo
from src.batch import process_batch
from src.batch_jobs import cancel_job, get_job, submit_job
from src.conversion.models import (
    Gate0Error,
    Gate1NotFoundError,
    Gate1RedirectError,
    Gate2Error,
    Gate3Error,
    MsagAddress,
    PidfLoData,
)
from src.gis import provisioning as gis_provisioning
from src.logging.log_events import generate_query_id
from src.logging.logger import emit_log_event, make_conversion_event
from src.observability import metrics

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# STA-015 XML input parsing
# ---------------------------------------------------------------------------

def _parse_sta015_xml(xml_str: str) -> MsagAddress:
    """
    Parse a STA-015 Version 4 StreetAddressType XML string and return a
    validated MsagAddress.

    Element lookup is namespace-agnostic — the local name is matched regardless
    of any xmlns prefix, so both bare and namespaced documents are handled.

    Raises ValueError with a descriptive message on any parse or validation
    failure; callers map this to Gate 0 / HTTP 454.
    """
    try:
        root = ET.fromstring(xml_str)
    except ET.ParseError as exc:
        raise ValueError(f"XML parse error: {exc}") from exc

    def _get(local_name: str) -> str | None:
        """Return stripped text of the first child element matching local_name."""
        for child in root:
            tag = child.tag.split("}")[-1] if "}" in child.tag else child.tag
            if tag == local_name:
                return (child.text or "").strip() or None
        return None

    # Required fields — absence raises ValueError → 454
    house_num_str = _get("HouseNum")
    if not house_num_str:
        raise ValueError("Required XML element <HouseNum> is absent or empty")
    try:
        house_number = int(house_num_str)
    except ValueError:
        raise ValueError(f"<HouseNum> must be a non-negative integer, got '{house_num_str}'")

    street = _get("StreetName")
    if not street:
        raise ValueError("Required XML element <StreetName> is absent or empty")

    community = _get("MSAGCommunity")
    if not community:
        raise ValueError("Required XML element <MSAGCommunity> is absent or empty")

    state = _get("StateProvince")
    if not state:
        raise ValueError("Required XML element <StateProvince> is absent or empty")

    # Optional fields
    try:
        return MsagAddress(
            houseNumber=house_number,
            houseSuffix=_get("HouseNumSuffix"),
            preDirectional=_get("PrefixDirectional"),
            street=street,
            streetType=_get("StreetSuffix"),
            postDirectional=_get("PostDirectional"),
            community=community,
            state=state,
            location=_get("Location"),
        )
    except ValidationError as exc:
        field_errors = "; ".join(
            f"{'.'.join(str(l) for l in e['loc'])}: {e['msg']}"
            for e in exc.errors()
        )
        raise ValueError(f"Field validation failure: {field_errors}") from exc


# ---------------------------------------------------------------------------
# Programmatic entry point (for test harnesses — bypasses HTTP)
# ---------------------------------------------------------------------------

def initialize(gpkg_path: str | None = None) -> None:
    """
    Load GIS data for use by handle_msag_to_pidf_lo().
    Call once before the first request when using the service programmatically.

    gpkg_path overrides the MCS_GPKG_PATH environment variable.
    """
    path = gpkg_path or os.environ.get("MCS_GPKG_PATH")
    if path:
        gis_provisioning.load(path, runtime_state.now())
    else:
        log.warning("No MCS_GPKG_PATH configured — GIS data not loaded")


def handle_msag_to_pidf_lo(
    address: MsagAddress,
    client_ip: str | None = None,
    rcl: pd.DataFrame | None = None,
    rcl_by_state: dict[str, pd.DataFrame] | None = None,
) -> tuple[int, dict]:
    """
    Process an MsagAddress and return (http_status, response_body) tuple.

    For use by test harnesses — bypasses HTTP request parsing.
    Call initialize() once before using this function.

    Emits a MsagConversionLogEvent (§4.12.3) on every return path.

    rcl / rcl_by_state: optional overrides for the Gate 2 candidate table —
    used by batch processing to pass a pre-narrowed RCL subset. Both default
    to runtime_state.rcl / runtime_state.rcl_by_state, which is what every
    existing caller (including the single-record endpoint) gets, so passing
    neither leaves behavior unchanged. Gate 1's state-coverage check always
    uses the full runtime_state.rcl regardless, so a narrowed subset never
    changes the gate that decides whether the state is provisioned at all.
    """
    log_input = address.model_dump()
    log.info("MsagToPidfLo: %s", log_input)

    query_id = generate_query_id()

    def _emit(
        http_status: int,
        error_detail: str | None = None,
        pidf_lo_address: str | None = None,
    ) -> None:
        metrics.conversion_outcomes_total.labels(http_status=str(http_status)).inc()
        emit_log_event(make_conversion_event(
            query_id=query_id,
            ip_address_port=client_ip,
            house_number=address.houseNumber,
            house_suffix=address.houseSuffix,
            pre_directional=address.preDirectional,
            street=address.street,
            street_type=address.streetType,
            post_directional=address.postDirectional,
            community=address.community,
            state=address.state,
            http_status=http_status,
            error_detail=error_detail,
            pidf_lo_address=pidf_lo_address,
        ))

    try:
        gate0.check(
            address.houseNumber, address.street, address.community, address.state
        )
    except Gate0Error as exc:
        log.warning("454 Gate 0 — %s | input=%s", exc, log_input)
        _emit(454, error_detail=str(exc))
        return 454, {"error": str(exc)}

    try:
        gate1.check(
            address.state,
            runtime_state.rcl,
            runtime_state.referral_uris or None,
            rcl_by_state=runtime_state.rcl_by_state,
        )
    except Gate1RedirectError as exc:
        log.info("307 Gate 1 redirect → %s | input=%s", exc.referral_uri, log_input)
        _emit(307, error_detail=f"Redirect to {exc.referral_uri}")
        return 307, {"Location": exc.referral_uri}
    except Gate1NotFoundError as exc:
        log.info("468 Gate 1 — %s | input=%s", exc, log_input)
        _emit(468, error_detail=str(exc))
        return 468, {"error": str(exc)}

    try:
        record, side = gate2.run(
            address.houseNumber,
            address.state,
            address.street,
            address.community,
            rcl if rcl is not None else runtime_state.rcl,
            pre_directional=address.preDirectional,
            street_type=address.streetType,
            post_directional=address.postDirectional,
            rcl_by_state=rcl_by_state if rcl_by_state is not None else runtime_state.rcl_by_state,
        )
    except Gate2Error as exc:
        log.info("468 Gate 2 — %s | input=%s", exc.reason, log_input)
        _emit(468, error_detail=exc.reason)
        return 468, {"error": exc.reason}

    try:
        xml_str = pidflo.assemble(
            record=record,
            side=side,
            hno=address.houseNumber,
            house_suffix=address.houseSuffix,
            location=address.location,
            server_uri=runtime_state.server_uri,
        )
    except Gate3Error as exc:
        log.error("454 Gate 3 — %s | input=%s", exc, log_input)
        _emit(454, error_detail=str(exc))
        return 454, {"error": str(exc)}

    log.info("200 success | input=%s", log_input)
    _emit(200, pidf_lo_address=xml_str)
    return 200, {"pidfLoAddress": xml_str}


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

@asynccontextmanager
async def _lifespan(app: FastAPI):
    ntp_client = NtpClient(servers=app.state.core.settings.ntp_servers)
    await ntp_client.start()
    app.state.core.ntp_client = ntp_client
    runtime_state._ntp_client = ntp_client
    log.info(
        "NTP client started: is_healthy=%s offset=%s",
        ntp_client.is_healthy, ntp_client.offset,
    )

    # GIS load lives in lifecycle.lifespan_startup() — it owns both the load and
    # what the outcome means for ElementState, rather than splitting those two
    # halves across this module and that one.
    await lifecycle.lifespan_startup()
    yield
    await lifecycle.lifespan_shutdown()

    try:
        await ntp_client.stop()
    except Exception as exc:
        log.warning("Shutdown: NTP client stop raised: %s", exc)

    log.info("MCS shutdown complete")


app = FastAPI(
    title="MSAG Conversion Service",
    version="1.0.0",
    description=(
        "MSAGtoPIDFLO function per NENA-STA-010.3f-2021 §4.4 and "
        "MCS Algorithm Specification v14."
    ),
    lifespan=_lifespan,
)
app.state.core = build_core_components()
runtime_state.state_store      = app.state.core.state_store
runtime_state.element_notifier = app.state.core.element_notifier
runtime_state.service_notifier = app.state.core.service_notifier
runtime_state.logging_client   = app.state.core.logging_client


class MetricsMiddleware(BaseHTTPMiddleware):
    """Records mcs_http_requests_total / mcs_http_request_duration_seconds for
    every request."""

    async def dispatch(self, request, call_next):
        path = request.scope["path"]
        start = time.monotonic()
        response = await call_next(request)
        elapsed = time.monotonic() - start
        metrics.http_requests_total.labels(endpoint=path, status=str(response.status_code)).inc()
        metrics.http_request_duration_seconds.labels(endpoint=path).observe(elapsed)
        return response


app.add_middleware(MetricsMiddleware)
app.mount("/metrics", metrics.metrics_app())


_WEB_DIR = os.path.join(os.path.dirname(__file__), "web")


@app.get("/", include_in_schema=False)
async def index():
    return FileResponse(os.path.join(_WEB_DIR, "index.html"))


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "rcl_records": len(runtime_state.rcl),
        "input_format": "STA-015 XML-in-JSON-string",
    }


@app.get("/elementstate")
async def elementstate():
    return runtime_state.element_notifier.get_notify_body()


@app.post(
    "/MsagToPidfLo",
    response_model=PidfLoData,
    responses={
        200: {"description": "PIDF-LO civic address assembled successfully"},
        307: {"description": "Temporary redirect to authoritative MCS for submitted state"},
        454: {"description": "Unspecified error (Gate 0 or Gate 3 failure)"},
        468: {"description": "No address found (zero or ambiguous match)"},
        469: {"description": "Unknown MCS/GCS"},
    },
    summary="Convert MSAG ALI address to PIDF-LO",
)
async def validate(request: Request) -> Response:
    # Body must be a JSON string containing a STA-015 XML document (§8.1).
    try:
        body = await request.json()
    except Exception as exc:
        log.warning("454 parse error — %s", exc)
        return JSONResponse(
            status_code=454, content={"error": f"Could not parse request body as JSON: {exc}"}
        )

    if not isinstance(body, str):
        msg = (
            "Request body must be a JSON string containing a STA-015 XML document "
            "(i3-msag-conversion.yaml requestBody schema type: string)"
        )
        log.warning("454 Gate 0 — body is %s, not a JSON string", type(body).__name__)
        return JSONResponse(status_code=454, content={"error": msg})

    try:
        addr = _parse_sta015_xml(body)
    except ValueError as exc:
        msg = f"Structural conformance failure (Gate 0): {exc}"
        log.warning("454 Gate 0 — %s", exc)
        return JSONResponse(status_code=454, content={"error": msg})

    client_ip = f"{request.client.host}:{request.client.port}" if request.client else None
    status, body = handle_msag_to_pidf_lo(addr, client_ip=client_ip)

    if status == 307:
        return Response(status_code=307, headers={"Location": body["Location"]})
    return JSONResponse(status_code=status, content=body)


@app.post("/MsagToPidfLoBatch")
async def batch(file: UploadFile = File(...)):
    return await process_batch(file, handle_msag_to_pidf_lo)


# ---------------------------------------------------------------------------
# Batch job endpoints — non-standard, used only by src/web/index.html so the
# browser can poll real per-record progress. POST /MsagToPidfLoBatch above
# remains the one-shot synchronous endpoint for scripted callers.
# ---------------------------------------------------------------------------

@app.post("/MsagToPidfLoBatch/jobs")
async def batch_job_submit(file: UploadFile = File(...)):
    try:
        job = await submit_job(file, handle_msag_to_pidf_lo)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"jobId": job.id, "total": job.total, "status": job.status}


@app.get("/MsagToPidfLoBatch/jobs/{job_id}")
async def batch_job_status(job_id: str):
    job = get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id")
    return {
        "jobId": job.id,
        "status": job.status,
        "processed": job.processed,
        "total": job.total,
        "success": job.success,
        "failed": job.failed,
        "error": job.error,
    }


@app.post("/MsagToPidfLoBatch/jobs/{job_id}/cancel")
async def batch_job_cancel(job_id: str):
    job = cancel_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id")
    return {"jobId": job.id, "status": job.status}


@app.get("/MsagToPidfLoBatch/jobs/{job_id}/download")
async def batch_job_download(job_id: str):
    job = get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown job id")
    if job.status == "running":
        raise HTTPException(status_code=409, detail="Job is still running")
    if job.status == "cancelled":
        raise HTTPException(status_code=409, detail="Job was cancelled — no result to download")
    if job.status == "error":
        raise HTTPException(status_code=500, detail=job.error or "Batch job failed")
    return StreamingResponse(
        io.BytesIO(job.result),
        media_type="application/zip",
        headers={"Content-Disposition": "attachment; filename=mcs_batch_results.zip"},
    )
