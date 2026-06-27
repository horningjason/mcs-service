"""
MCS server lifecycle: GIS initialization and FastAPI lifespan startup/shutdown.
Extracted from server.py to mirror the LVF's app/lifecycle.py pattern.
"""

from __future__ import annotations

import logging
import os

from src import runtime_state
from src.notifications import element_state as _element_state
from src.notifications.element_state import ElementState
from src.notifications.sip_notifier import SIPNotifier

log = logging.getLogger(__name__)

_sip_notifier: SIPNotifier | None = None


async def lifespan_startup() -> None:
    """Run startup tasks — called from the FastAPI lifespan context manager."""
    global _sip_notifier

    gpkg_path = os.environ.get("MCS_GPKG_PATH")
    if gpkg_path:
        # GIS load is handled by server._load_gis_data() in the lifespan;
        # here we just set ElementState based on outcome.
        if not runtime_state.rcl.empty:
            _element_state._notifier.set_state(ElementState.Normal, "GIS data loaded")
        else:
            _element_state._notifier.set_state(
                ElementState.ServiceDisruption,
                "GIS data unavailable",
            )
    else:
        _element_state._notifier.set_state(
            ElementState.ServiceDisruption,
            "MCS_GPKG_PATH not configured",
        )

    # Start SIP notifier if enabled
    enable_sip = os.environ.get("MCS_ENABLE_SIP", "true").lower() != "false"
    sip_port = int(os.environ.get("MCS_SIP_PORT", "5060"))

    if enable_sip and sip_port > 0:
        sip_host = os.environ.get("MCS_SIP_HOST", "0.0.0.0")
        _sip_notifier = SIPNotifier(host=sip_host, port=sip_port)
        await _sip_notifier.start()
    else:
        log.info("SIP notifier disabled (MCS_ENABLE_SIP=false or MCS_SIP_PORT=0)")


async def lifespan_shutdown() -> None:
    """Run shutdown cleanup — called from the FastAPI lifespan context manager."""
    global _sip_notifier
    if _sip_notifier is not None:
        await _sip_notifier.stop()
        _sip_notifier = None
