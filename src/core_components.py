"""MCS-owned container for i3-fe-core components.

Holds the ElementIdentity + CoreSettings built from MCS's environment, plus the
core component instances built here (StateStore, notifiers, LoggingClient).
ntp_client and sip_notifier are populated separately in server.py/app/lifecycle.py.
Hung on app.state so handlers reach it via request.app.state.core.

No DiscrepancyReporting instance is built here — NENA §3.7 DR is deferred for
MCS (see CLAUDE.md). ServiceStateNotifier is built (i3_fe_core.notify.SipNotifier
requires one) but MCS never transitions it away from Normal — service-state
aggregation remains an ESInet-aggregate concern, deferred per §12.2, same as
today. Only the emergency-ElementState event package sees real state changes.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

from i3_fe_core.config.identity import ElementIdentity
from i3_fe_core.config.settings import CoreSettings
from i3_fe_core.logging.logging_client import LoggingClient
from i3_fe_core.time.ntp import NtpClient
from i3_fe_core.state.store import InProcessStateStore, StateStore
from i3_fe_core.state.element_state import ElementStateNotifier
from i3_fe_core.state.service_state import ServiceStateNotifier

log = logging.getLogger(__name__)


@dataclass
class CoreComponents:
    identity: ElementIdentity
    settings: CoreSettings
    ntp_client: NtpClient | None = None
    state_store: StateStore | None = None
    element_notifier: ElementStateNotifier | None = None
    service_notifier: ServiceStateNotifier | None = None
    sip_notifier: object | None = None   # set in app/lifecycle.py
    logging_client: LoggingClient | None = None


def build_core_components() -> CoreComponents:
    server_uri = os.environ.get("MCS_SERVER_URI", "mcs.example.com")

    identity = ElementIdentity(
        element_id=server_uri,
        agency_id=os.environ.get("MCS_AGENCY_ID") or server_uri,  # dev default
        service_name="MCS",  # IANA serviceNames token, §10.11
    )
    if not os.environ.get("MCS_AGENCY_ID"):
        log.warning(
            "MCS_AGENCY_ID is not set — using %r as a dev-default agencyId, "
            "which is non-conformant per NENA-STA-010.3.1 §4.12.3.1 for production use",
            identity.agency_id,
        )

    settings = CoreSettings(
        log_level=os.environ.get("MCS_LOG_LEVEL", "INFO"),
        ntp_servers=[os.environ.get("MCS_NTP_SERVER", "pool.ntp.org")],
    )

    state_store = InProcessStateStore()

    logging_client = LoggingClient(
        identity=identity,
        logging_service_uri=os.environ.get("MCS_LOGGING_SERVICE_URI", "") or None,
    )

    element_notifier = ElementStateNotifier(
        identity, state_store, min_notify_interval=1.0, logging_client=logging_client,
    )

    service_domain = os.environ.get("MCS_SERVICE_DOMAIN", identity.element_id)
    service_notifier = ServiceStateNotifier(
        service=service_domain,
        name="MCS",
        domain=service_domain,
        service_id=service_domain,
        store=state_store,
        min_notify_interval=1.0,
        supports_security_posture=False,
        logging_client=logging_client,
    )

    return CoreComponents(
        identity=identity,
        settings=settings,
        state_store=state_store,
        element_notifier=element_notifier,
        service_notifier=service_notifier,
        logging_client=logging_client,
    )
