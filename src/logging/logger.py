"""Emit structured MCS log events to Python logging and, optionally, the i3
Logging Service — via the shared i3_fe_core.logging.logging_client.LoggingClient
built in core_components.py (runtime_state.logging_client).

LoggingClient.emit_nowait() stamps elementId/agencyId (from the injected
ElementIdentity) and timestamp (via i3_fe_core.time.timestamps.now_i3(),
NTP-corrected local time per §2.3) on every call, emits to stdlib logging
unconditionally, and best-effort-POSTs to MCS_LOGGING_SERVICE_URI when
configured — replacing the previous raw httpx.post() call in this module.
"""

from __future__ import annotations

import logging

from src import runtime_state
from src.logging.log_events import MsagConversionLogEvent

log = logging.getLogger(__name__)


def emit_log_event(event: MsagConversionLogEvent) -> None:
    if runtime_state.logging_client is None:
        log.warning(
            "logging_client not initialized (core_components.build_core_components() "
            "not called) — %s not emitted", event.log_event_type,
        )
        return
    runtime_state.logging_client.emit_nowait(event)


def make_conversion_event(**kwargs) -> MsagConversionLogEvent:
    return MsagConversionLogEvent(**kwargs)
