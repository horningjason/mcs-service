"""MCS-owned container for i3-fe-core components.

Holds the ElementIdentity + CoreSettings built from MCS's environment, plus the
core component instances built here (StateStore, notifiers, LoggingClient).
ntp_client and sip_notifier are populated separately in server.py/app/lifecycle.py.
Hung on app.state so handlers reach it via request.app.state.core.

No DiscrepancyReporting instance is built here — NENA §3.7 DR is deferred for
MCS. Recorded in CLAUDE.md's "Deferred for MCS" list (present in lvf-service,
not yet ported here) and in the MCS_Algorithm_Specification_v14.docx §12.2
"Work Not Yet Started" list ("Discrepancy Report behavior — normative MCS
response when DR is filed (referenced in §10 but not specified)") — the spec
itself defers the behavior a DR responder would need to implement, not just
this repo's wiring of it. ServiceStateNotifier is built (i3_fe_core.notify.
SipNotifier requires one) but MCS never transitions it away from Normal —
service-state aggregation remains an ESInet-aggregate concern, deferred per
§12.2, same as today. Only the emergency-ElementState event package sees real
state changes.

TRANSPORT SECURITY (EGRESS)

CoreSettings.tls is built from the same MCS_TLS_* variables main.py and
gunicorn.conf.py already validate for the listener (see tests/security/ and
README.md's Transport Security section for what has and has not been
verified about that inbound side). build_core_components() below reuses it
for LoggingClient's outbound HTTP POSTs to MCS_LOGGING_SERVICE_URI, so that
traffic carries the same TLS 1.2 floor and PFS cipher enforcement as the
listener instead of httpx's plaintext-capable defaults — following
i3_fe_core/src/i3_fe_core/app/factory.py's own wiring
(`make_client_ssl_context(settings.tls)`, gated on
`settings.tls.mode != TLSMode.OFF`; confirmed by reading factory.py directly
rather than inferred from a sibling's docstring), matching gcs-service's
pattern rather than lvf-service's hand-rolled
src/utils.py::outbound_ssl_context()/outbound_client_cert(), which exists to
serve LVF's peer-federation role (child<->parent sync, recursion) that MCS
does not have, same reasoning gcs-service gives for its own choice. In
`mtls` mode this also presents MCS_TLS_CERT_FILE/KEY_FILE as the outbound
client identity — MCS's own element certificate doubling as both server and
client identity, mirroring factory.py exactly, not a second identity.

There is no DiscrepancyReporting egress to gate the same way (see above) —
LoggingClient is currently the only outbound httpx consumer this module
builds.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import httpx

from i3_fe_core.config.identity import ElementIdentity
from i3_fe_core.config.settings import CoreSettings, TLSMode, TLSSettings
from i3_fe_core.logging.logging_client import LoggingClient
from i3_fe_core.security.tls import make_client_ssl_context
from i3_fe_core.time.ntp import NtpClient
from i3_fe_core.state.store import InProcessStateStore, StateStore
from i3_fe_core.state.element_state import ElementStateNotifier
from i3_fe_core.state.service_state import ServiceStateNotifier

log = logging.getLogger(__name__)

_TLS_MODES = {"disabled": TLSMode.OFF, "tls": TLSMode.TLS, "mtls": TLSMode.MTLS}


def build_tls_settings() -> TLSSettings:
    """Build TLSSettings from MCS_TLS_* (mirrors main.py/gunicorn.conf.py's own
    listener TLS config). Does not re-validate file existence — see
    validate_tls_files() for that.

    No proxy-terminated-mTLS fields are populated here (proxy_terminated_tls,
    client_cert_header, pca_trust_anchors, trusted_proxies) — those back
    i3_fe_core.security.peer_auth's compensating control for a deployment
    where TLS terminates at a reverse proxy in front of MCS, which is not a
    topology MCS ships (see README.md's Transport Security section for the
    full reasoning). That is distinct from build_core_components()'s own use
    of mode/cert_path/key_path/ca_path below, for egress TLS on the
    LoggingClient's outbound httpx calls — those fields ARE consumed, just not
    the four proxy-specific ones. Add the proxy fields only when an actual
    proxy-terminated deployment needs them, not speculatively — see the GCS's
    own two-orphan-variable history for why.
    """
    mode_raw = os.environ.get("MCS_TLS_MODE", "disabled").strip().lower()
    mode = _TLS_MODES.get(mode_raw, TLSMode.OFF)

    cert_file = os.environ.get("MCS_TLS_CERT_FILE", "").strip()
    key_file = os.environ.get("MCS_TLS_KEY_FILE", "").strip()
    ca_file = os.environ.get("MCS_TLS_CA_FILE", "").strip()

    return TLSSettings(
        mode=mode,
        cert_path=Path(cert_file) if cert_file else None,
        key_path=Path(key_file) if key_file else None,
        ca_path=Path(ca_file) if ca_file else None,
    )


def validate_tls_files(tls_settings: TLSSettings) -> str | None:
    """Fail-fast file-existence check for *tls_settings*. Returns an error
    message naming the missing/misconfigured variable, or None when
    *tls_settings* is valid for its mode. Callers decide how to fail
    (sys.exit, RuntimeError, ...)."""
    if tls_settings.mode not in (TLSMode.TLS, TLSMode.MTLS):
        return None

    if tls_settings.cert_path is None or not tls_settings.cert_path.exists():
        return (
            "MCS_TLS_CERT_FILE must be set and the file must exist "
            f"(got: {tls_settings.cert_path!r})"
        )
    if tls_settings.key_path is None or not tls_settings.key_path.exists():
        return (
            "MCS_TLS_KEY_FILE must be set and the file must exist "
            f"(got: {tls_settings.key_path!r})"
        )
    if tls_settings.mode == TLSMode.MTLS:
        if tls_settings.ca_path is None or not tls_settings.ca_path.exists():
            return (
                "MCS_TLS_CA_FILE must be set and the file must exist for "
                f"mtls mode (got: {tls_settings.ca_path!r})"
            )
    return None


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
        tls=build_tls_settings(),
    )

    state_store = InProcessStateStore()

    # Egress TLS: LoggingClient's outbound POSTs to MCS_LOGGING_SERVICE_URI
    # carry the same TLS 1.2 floor and PFS cipher enforcement as the
    # listener, instead of httpx's plaintext-capable defaults. Built only
    # when MCS_TLS_MODE != disabled, matching
    # i3_fe_core.app.factory.create_app()'s own gating. See module docstring
    # (TRANSPORT SECURITY) for the full reasoning.
    _outbound_http: httpx.AsyncClient | None = None
    if settings.tls.mode != TLSMode.OFF:
        _outbound_http = httpx.AsyncClient(verify=make_client_ssl_context(settings.tls))

    logging_client = LoggingClient(
        identity=identity,
        logging_service_uri=os.environ.get("MCS_LOGGING_SERVICE_URI", "") or None,
        http_client=_outbound_http,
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
