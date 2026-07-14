"""Structured log event types for MCS conversion logging.

MsagConversionLogEvent subclasses i3_fe_core.logging.logevent.LogEventPrologue
for the common §4.12.3.1 prologue fields (log_event_type, timestamp,
element_id, agency_id) and adds MCS's own query/address/outcome fields.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Optional

from i3_fe_core.logging.logevent import LogEventPrologue


def generate_query_id() -> str:
    """Return a globally unique MCS query ID per NENA-STA-010.3.1 §4.12.3.7."""
    return f"urn:emergency:uid:queryid:{uuid.uuid4()}"


@dataclass
class MsagConversionLogEvent(LogEventPrologue):
    log_event_type: str = "MsagConversionLogEvent"

    # Query identification
    query_id:         str = ""           # urn:emergency:uid:queryid:<uuid4>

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
    error_detail:      Optional[str] = None   # populated on non-200
    pidf_lo_address:   Optional[str] = None   # populated on 200
