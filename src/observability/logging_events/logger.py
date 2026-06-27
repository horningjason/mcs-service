"""Emit structured MCS log events to Python logging and optionally to an i3 Logging Service."""

from __future__ import annotations

import dataclasses
import datetime
import json
import logging
import os

import httpx
from dotenv import load_dotenv

from src.observability.logging_events.log_events import MsagConversionLogEvent

load_dotenv()

log = logging.getLogger(__name__)

_agency_id           = os.getenv("MCS_AGENCY_ID", "")
_server_uri          = os.getenv("MCS_SERVER_URI", "mcs.example.com")
_logging_service_uri = os.getenv("MCS_LOGGING_SERVICE_URI", "")

if not _agency_id:
    log.warning(
        "MCS_AGENCY_ID is not set — MsagConversionLogEvent will have an empty "
        "agencyId field, which is non-conformant per NENA-STA-010.3.1 §4.12.3.1"
    )


def _snake_to_camel(name: str) -> str:
    parts = name.split("_")
    return parts[0] + "".join(p.title() for p in parts[1:])


def _to_camel_dict(d: dict) -> dict:
    return {_snake_to_camel(k): v for k, v in d.items() if v is not None}


def _serialize(obj):
    if isinstance(obj, datetime.datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def emit_log_event(event: MsagConversionLogEvent) -> None:
    camel = _to_camel_dict(dataclasses.asdict(event))
    body  = json.dumps(camel, default=_serialize)
    log.info("log_event %s", body)
    if _logging_service_uri:
        try:
            httpx.post(
                _logging_service_uri,
                content=body.encode(),
                headers={"Content-Type": "application/json"},
                timeout=5.0,
            )
        except Exception as exc:
            log.warning("Failed to POST log event to %s: %s", _logging_service_uri, exc)


def make_conversion_event(**kwargs) -> MsagConversionLogEvent:
    return MsagConversionLogEvent(
        log_event_type="MsagConversionLogEvent",
        element_id=_server_uri,
        agency_id=_agency_id,
        **kwargs,
    )
