"""
MCS server lifecycle: GIS initialization and FastAPI lifespan startup/shutdown.
Extracted from server.py to mirror the LVF's app/lifecycle.py pattern.

GIS loading lives here rather than in src/server.py's _lifespan(), matching both
siblings. Before the DatasetCache port the load happened inline in _lifespan()
and this module separately re-inspected runtime_state.rcl.empty to decide
ElementState — two halves of one decision, split across two files.

This module owns what a load or reload MEANS: ElementState transitions and the
reload metric. src/gis/provisioning.py owns only the mechanism and reports
outcomes back through the on_success/on_failure callbacks passed to watch().
"""

from __future__ import annotations

import logging
import os
import threading

from i3_fe_core.state.element_state import ElementState
from i3_fe_core.state.service_state import ServiceState

from src import runtime_state
from src.gis import provisioning as gis_provisioning
from src.notify.sip_notifier import SipWireAdapter
from src.observability import metrics as _metrics

log = logging.getLogger(__name__)

_sip_notifier: SipWireAdapter | None = None


def _resolved_gpkg_path() -> str | None:
    """Resolve MCS_GPKG_PATH to a concrete, existing .gpkg file, or None.

    None covers every "no usable GeoPackage" case: the variable is unset, the
    directory holds zero or multiple .gpkg files, or the resolved path does not
    exist. The existence check matters — DatasetCache.load() calls
    os.path.getmtime() unguarded, so a missing file would otherwise surface as
    an OSError from inside core rather than as this module's own degraded-start
    branch.
    """
    gpkg_path = os.environ.get("MCS_GPKG_PATH")
    if not gpkg_path:
        return None
    resolved = gis_provisioning.resolve_gpkg_path(gpkg_path)
    if resolved is None or not os.path.exists(resolved):
        return None
    return resolved


def prewarm() -> None:
    """Build the GIS JSON cache once, before any workers fork.

    Loading here means workers start against a warm cache instead of each
    cold-building the GeoPackage concurrently. Safe to call standalone: it
    touches no state notifier and starts no thread.
    """
    resolved = _resolved_gpkg_path()
    if resolved is None:
        log.info("Pre-warm skipped — no usable GeoPackage at MCS_GPKG_PATH")
        return
    gis_provisioning.load(resolved, runtime_state.now())
    log.info("Pre-warm complete — %d RCL records", gis_provisioning.rcl_count())


def _on_gpkg_reload_success() -> None:
    """on_success callback for gis_provisioning.watch(). GIS code only signals
    "a reload succeeded"; deciding what that means for ElementState and metrics
    is this layer's job."""
    _metrics.reload_events_total.labels(trigger="gpkg_watcher", outcome="success").inc()
    log.info(
        "GIS data reload complete — %d RCL records — resuming normal service",
        gis_provisioning.rcl_count(),
    )
    runtime_state.element_notifier.set_state(ElementState.NORMAL, "GIS reload succeeded")


def _on_gpkg_reload_failure(exc: Exception) -> None:
    """on_failure callback for gis_provisioning.watch().

    The previously-loaded dataset is still in place — McsDatasetSpec publishes
    to runtime_state only after a read fully succeeds — so the service keeps
    converting against it. This reports the disruption rather than emptying the
    data: degraded and visible, not stopped.
    """
    _metrics.reload_events_total.labels(trigger="gpkg_watcher", outcome="failure").inc()
    log.error("GIS data reload failed — serving previously loaded data", exc_info=exc)
    runtime_state.element_notifier.set_state(
        ElementState.SERVICE_DISRUPTION, "GIS reload failed"
    )


async def lifespan_startup() -> None:
    """Run startup tasks — called from the FastAPI lifespan context manager."""
    global _sip_notifier

    resolved = _resolved_gpkg_path()

    if resolved is None:
        # Degraded start, not a crash: the MCS comes up with empty GIS data and
        # Gate 1 returns 468 for every state. Documented contract — see
        # .env.example, README.md and CLAUDE.md.
        runtime_state.element_notifier.set_state(
            ElementState.SERVICE_DISRUPTION,
            "GIS data unavailable",
        )
        log.warning(
            "No usable GeoPackage at MCS_GPKG_PATH=%r — starting with empty GIS "
            "data; Gate 1 will return 468 for every state",
            os.environ.get("MCS_GPKG_PATH"),
        )
    else:
        try:
            gis_provisioning.load(resolved, runtime_state.now())
        except Exception as exc:
            # Same degraded-start contract as the branch above: an unreadable
            # GeoPackage or an absent RoadCenterLine layer leaves the service
            # up and answering /health, /elementstate and /metrics. Both
            # siblings re-raise here and abort startup; MCS deliberately does
            # not, because its documented behaviour is to start empty.
            _metrics.reload_events_total.labels(trigger="startup", outcome="failure").inc()
            log.error("GIS data load failed from %s: %s", resolved, exc, exc_info=True)
            runtime_state.element_notifier.set_state(
                ElementState.SERVICE_DISRUPTION,
                "GIS data load failed",
            )
        else:
            _metrics.reload_events_total.labels(trigger="startup", outcome="success").inc()
            runtime_state.element_notifier.set_state(
                ElementState.NORMAL, "GIS data loaded"
            )
            poll_interval = int(os.environ.get("MCS_GPKG_POLL_INTERVAL_SECONDS", "60"))
            if poll_interval > 0:
                threading.Thread(
                    target=gis_provisioning.watch,
                    args=(
                        runtime_state.now,
                        _on_gpkg_reload_success,
                        _on_gpkg_reload_failure,
                    ),
                    daemon=True,
                ).start()
                log.info("GeoPackage watcher started (poll interval: %ds)", poll_interval)
            else:
                log.info(
                    "GeoPackage watcher disabled "
                    "(MCS_GPKG_POLL_INTERVAL_SECONDS=%d)", poll_interval
                )

    # Start SIP notifier if enabled
    enable_sip = os.environ.get("MCS_ENABLE_SIP", "true").strip().lower() == "true"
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
    """Run shutdown cleanup — called from the FastAPI lifespan context manager.

    Order matters: the GoingDown announcements go out BEFORE the SIP transport
    closes, since the NOTIFYs travel over that transport. Both use
    immediate=True to bypass the RFC 6446 rate filter — a deferred dispatch
    would never fire once the loop stops, and subscribers would be left to
    infer "Unreachable" (§2.4.1 / §2.4.2) instead of being told.

    MCS otherwise never moves ServiceState off Normal (aggregation is an ESInet
    concern, deferred per §12.2); this shutdown announcement is the one
    exception, and it reports only this node going down.

    The GeoPackage watcher is a daemon thread and exits on process termination;
    it needs no explicit cancellation.
    """
    global _sip_notifier

    if runtime_state.element_notifier is not None:
        runtime_state.element_notifier.set_state(
            ElementState.GOING_DOWN, "graceful shutdown", immediate=True
        )
    if runtime_state.service_notifier is not None:
        runtime_state.service_notifier.set_state(
            ServiceState.GOING_DOWN, "graceful shutdown", immediate=True
        )

    if _sip_notifier is not None:
        await _sip_notifier.stop()
        _sip_notifier = None
