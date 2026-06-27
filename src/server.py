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

import datetime
import glob
import json
import logging
import os
import xml.etree.ElementTree as ET
from contextlib import asynccontextmanager
from typing import Optional

from dotenv import load_dotenv
load_dotenv()

import pandas as pd
import geopandas as gpd
from fastapi import FastAPI, File, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from src import runtime_state
from src.app import lifecycle
from src.conversion import gate0, gate1, gate2, pidflo
from src.batch import process_batch
from src.conversion.models import (
    Gate0Error,
    Gate1NotFoundError,
    Gate1RedirectError,
    Gate2Error,
    Gate3Error,
    MsagAddress,
    PidfLoData,
)
from src.observability.logging_events.log_events import generate_query_id
from src.observability.logging_events.logger import emit_log_event, make_conversion_event

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# GeoPackage helpers
# ---------------------------------------------------------------------------

def _clean(val) -> str | None:
    """Normalise a GeoPackage value: strip whitespace, return None if blank."""
    if val is None:
        return None
    if isinstance(val, float) and pd.isna(val):
        return None
    s = str(val).strip()
    return s if s else None


def _resolve_gpkg_path(path: str) -> str | None:
    """
    Resolve MCS_GPKG_PATH to an actual .gpkg file.

    If path is a directory, auto-discover the .gpkg file inside it by
    extension — no specific file name is required. Returns None (and logs
    an error) if the directory contains zero or multiple .gpkg files.
    If path is not a directory, it is returned unchanged (direct file path).
    """
    if not os.path.isdir(path):
        return path

    candidates = sorted(glob.glob(os.path.join(path, "*.gpkg")))
    if not candidates:
        log.error("No .gpkg file found in directory: %s", path)
        return None
    if len(candidates) > 1:
        log.error(
            "Multiple .gpkg files found in %s — resolve the ambiguity by "
            "removing extras or pointing MCS_GPKG_PATH at the exact file: %s",
            path, candidates,
        )
        return None
    log.info("Auto-discovered GeoPackage: %s", candidates[0])
    return candidates[0]


def _build_rcl_by_state() -> None:
    """
    Partition runtime_state.rcl by state into runtime_state.rcl_by_state, so
    Gate 2 Step 1 can look up a state's candidate set directly instead of
    scanning the full RCL table on every request. Mirrors the A1_L/A1_R match
    in gate2.run().
    """
    rcl = runtime_state.rcl
    if rcl.empty or "A1_L" not in rcl.columns or "A1_R" not in rcl.columns:
        runtime_state.rcl_by_state = {}
        return
    a1_l = rcl["A1_L"].fillna("").str.upper()
    a1_r = rcl["A1_R"].fillna("").str.upper()
    runtime_state.rcl_by_state = {
        state: rcl[a1_l.eq(state) | a1_r.eq(state)]
        for state in pd.concat([a1_l, a1_r]).unique()
        if state
    }


def _load_gis_data(gpkg_path: str) -> None:
    """
    Load the RoadCenterLine layer from the GeoPackage into runtime_state.rcl.
    gpkg_path may be a direct .gpkg file path, or a directory containing
    exactly one .gpkg file (auto-discovered by extension).
    Checks for a JSON cache alongside the resolved GPKG (same name,
    .cache.json extension); on a cache hit, loads from JSON instead of
    re-reading the GPKG. The cache is invalidated when the GPKG mtime changes.
    Writes are atomic (temp file + os.replace) so concurrent workers never
    observe a half-written cache.

    Only the RCL layer is loaded — the MCS does not consult SSAP (§3.1).
    """
    resolved_path = _resolve_gpkg_path(gpkg_path)
    if resolved_path is None:
        return
    gpkg_path = resolved_path

    cache_path = os.path.splitext(gpkg_path)[0] + ".cache.json"
    try:
        gpkg_mtime = os.path.getmtime(gpkg_path)
    except OSError as exc:
        log.error("Cannot stat GPKG at %s: %s", gpkg_path, exc)
        return

    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("gpkg_mtime") == gpkg_mtime:
                log.info("Cache hit — loading RCL from JSON cache: %s", cache_path)
                runtime_state.rcl = pd.DataFrame(data["rcl"])
                _build_rcl_by_state()
                # Re-apply numeric coercion — JSON stores numbers but coerce
                # to be safe against any string bleed from older caches.
                for col in ("FromAddr_L", "ToAddr_L", "FromAddr_R", "ToAddr_R"):
                    if col in runtime_state.rcl.columns:
                        runtime_state.rcl[col] = pd.to_numeric(
                            runtime_state.rcl[col], errors="coerce"
                        )
                log.info(
                    "Loaded %d RCL records from JSON cache", len(runtime_state.rcl)
                )
                return
            else:
                log.info(
                    "Cache miss — GPKG mtime changed, rebuilding: %s", cache_path
                )
        except Exception as exc:
            log.warning(
                "JSON cache load failed (%s) — falling back to GPKG and rebuilding",
                exc,
            )
    else:
        log.info(
            "Cache miss — no JSON cache found, building for the first time: %s",
            cache_path,
        )

    log.info("Loading RoadCenterLine from %s …", gpkg_path)
    try:
        gdf = gpd.read_file(
            gpkg_path, layer=runtime_state.rcl_layer, engine="pyogrio"
        )
    except Exception as exc:
        log.error("Could not load RCL layer '%s': %s", runtime_state.rcl_layer, exc)
        try:
            from src.notifications import element_state as _element_state
            from src.notifications.element_state import ElementState
            _element_state._notifier.set_state(
                ElementState.ServiceDisruption, "GIS data load failed"
            )
        except Exception:
            pass
        return

    df = pd.DataFrame(gdf.drop(columns=["geometry"]))

    # Normalise string columns — includes both numpy object and Arrow-backed types.
    _numeric_cols = {"FromAddr_L", "ToAddr_L", "FromAddr_R", "ToAddr_R"}
    for col in df.columns:
        if col in _numeric_cols:
            continue
        dtype_str = str(df[col].dtype)
        if any(t in dtype_str for t in ("object", "string", "str", "large_string")):
            df[col] = df[col].apply(_clean)
        elif any(t in dtype_str for t in ("int", "float", "date")):
            pass
        else:
            try:
                df[col] = df[col].apply(_clean)
            except Exception:
                pass

    for col in _numeric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    runtime_state.rcl = df.reset_index(drop=True)
    _build_rcl_by_state()
    log.info("RoadCenterLine loaded: %d records", len(runtime_state.rcl))

    try:
        from src.notifications import element_state as _element_state
        from src.notifications.element_state import ElementState
        _element_state._notifier.set_state(ElementState.Normal, "GIS data loaded")
    except Exception:
        pass

    # Atomic write — temp file + os.replace so concurrent workers never
    # observe a half-written cache.
    tmp_cache = cache_path + ".tmp"
    try:
        records = runtime_state.rcl.where(
            runtime_state.rcl.notna(), other=None
        ).to_dict(orient="records")
        with open(tmp_cache, "w", encoding="utf-8") as f:
            json.dump(
                {"gpkg_mtime": gpkg_mtime, "rcl": records},
                f,
                default=lambda o: o.isoformat() if isinstance(o, datetime.datetime) else str(o),
            )
        os.replace(tmp_cache, cache_path)
        log.info("RCL data cached to JSON: %s", cache_path)
    except Exception as exc:
        log.warning("Could not write JSON cache: %s", exc)
        try:
            if os.path.exists(tmp_cache):
                os.remove(tmp_cache)
        except OSError:
            pass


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
        _load_gis_data(path)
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
        emit_log_event(make_conversion_event(
            timestamp=datetime.datetime.now(datetime.timezone.utc),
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
    gpkg_path = os.environ.get("MCS_GPKG_PATH")
    if gpkg_path:
        _load_gis_data(gpkg_path)
    else:
        log.warning("MCS_GPKG_PATH not set — starting with empty GIS data")
    await lifecycle.lifespan_startup()
    yield
    await lifecycle.lifespan_shutdown()


app = FastAPI(
    title="MSAG Conversion Service",
    version="1.0.0",
    description=(
        "MSAGtoPIDFLO function per NENA-STA-010.3f-2021 §4.4 and "
        "MCS Algorithm Specification v14."
    ),
    lifespan=_lifespan,
)


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "rcl_records": len(runtime_state.rcl),
        "input_format": "STA-015 XML-in-JSON-string",
    }


@app.get("/elementstate")
async def elementstate():
    from src.notifications import element_state as _element_state
    body = _element_state.get_notify_body()
    return body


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
