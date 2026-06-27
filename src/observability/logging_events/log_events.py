"""Structured log event types for MCS conversion logging."""

from __future__ import annotations

import datetime
import uuid
from dataclasses import dataclass
from typing import Optional


def generate_query_id() -> str:
    """Return a globally unique MCS query ID per NENA-STA-010.3.1 §4.12.3.7."""
    return f"urn:emergency:uid:queryid:{uuid.uuid4()}"


@dataclass
class MsagConversionLogEvent:
    # Common LogEvent prologue — §4.12.3.1
    log_event_type:   str                # always "MsagConversionLogEvent"
    timestamp:        datetime.datetime  # UTC datetime with timezone
    element_id:       str                # populated from MCS_SERVER_URI
    agency_id:        str                # populated from MCS_AGENCY_ID

    # Query identification
    query_id:         str = ""           # urn:emergency:uid:queryid:<uuid4>
    ip_address_port:  Optional[str] = None  # remote client address if known

    # Input fields (from submitted ALI record)
    house_number:     Optional[int] = None
    house_suffix:     Optional[str] = None
    pre_directional:  Optional[str] = None
    street:           Optional[str] = None
    street_type:      Optional[str] = None
    post_directional: Optional[str] = None
    community:        Optional[str] = None
    state:            Optional[str] = None

    # Outcome
    http_status:      Optional[int] = None   # 200, 307, 454, 468, 469
    error_detail:     Optional[str] = None   # populated on non-200
    pidf_lo_address:  Optional[str] = None   # populated on 200
