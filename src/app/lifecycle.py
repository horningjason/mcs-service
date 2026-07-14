"""
MCS server lifecycle: GIS initialization and FastAPI lifespan startup/shutdown.
Extracted from server.py to mirror the LVF's app/lifecycle.py pattern.
"""

from __future__ import annotations

import logging
import os

from i3_fe_core.state.element_state import ElementState

from src import runtime_state
from src.notify.sip_notifier import SipWireAdapter

log = logging.getLogger(__name__)

_sip_notifier: SipWireAdapter | None = None


async def lifespan_startup() -> None:
    """Run startup tasks — called from the FastAPI lifespan context manager."""
    global _sip_notifier

    gpkg_path = os.environ.get("MCS_GPKG_PATH")
    if gpkg_path:
        # GIS load is handled by gis_provisioning.load() in the lifespan;
        # here we just set ElementState based on outcome.
        if not runtime_state.rcl.empty:
            runtime_state.element_notifier.set_state(ElementState.NORMAL, "GIS data loaded")
        else:
            runtime_state.element_notifier.set_state(
                ElementState.SERVICE_DISRUPTION,
                "GIS data unavailable",
            )
    else:
        runtime_state.element_notifier.set_state(
            ElementState.SERVICE_DISRUPTION,
            "MCS_GPKG_PATH not configured",
        )

    # Start SIP notifier if enabled
    enable_sip = os.environ.get("MCS_ENABLE_SIP", "true").lower() != "false"
    sip_port = int(os.environ.get("MCS_SIP_PORT", "5060"))

    if enable_sip and sip_port > 0:
        sip_host = os.environ.get("MCS_SIP_HOST", "0.0.0.0")
        _sip_notifier = SipWireAdapter(
            runtime_state.element_notifier,
            runtime_state.service_notifier,
            host=sip_host,
            port=sip_port,
        )
        await _sip_notifier.start()
    else:
        log.info("SIP notifier disabled (MCS_ENABLE_SIP=false or MCS_SIP_PORT=0)")


async def lifespan_shutdown() -> None:
    """Run shutdown cleanup — called from the FastAPI lifespan context manager."""
    global _sip_notifier
    if _sip_notifier is not None:
        await _sip_notifier.stop()
        _sip_notifier = None
