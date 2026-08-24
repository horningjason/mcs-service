"""Custom UvicornWorker for the gunicorn+UvicornWorker deployment path.

CRITICAL DIFFERENCE FROM lvf-service/gcs-service's OWN WORKER MODULES

Both siblings inject the TLS context inside __init__() by calling
self.config.load() there, then setting self.config.ssl. That ordering is
broken — reproduced here, not inherited on trust — and this module does NOT
follow it. See "WHY __init__() INJECTION IS BROKEN" below for the full,
code-verified root cause, and this module's _serve() override for the fix.
If you are looking at LvfUvicornWorker/GcsUvicornWorker as a reference for
future changes here: their __init__-based mechanism is the thing this module
diverges from, not something it mirrors.

WHY THIS EXISTS

uvicorn.workers.UvicornWorker.__init__ builds its own uvicorn.Config from
gunicorn's ssl_options — certfile, keyfile, cert_reqs, ca_certs, ssl_version,
ciphers, all read from gunicorn.conf.py's module-level variables — and hands
them to uvicorn.Config as discrete ssl_certfile/ssl_cert_reqs/... kwargs.
uvicorn's own create_ssl_context() (uvicorn/config.py) never sets a TLS
minimum_version and has no PFS-only cipher default, so i3 §2.8.1's TLS-1.2
floor and i3-fe-core's PFS cipher suite cannot be expressed through that
surface regardless of how it's populated — the same limitation main.py's
plain-uvicorn path has (see that module's docstring). McsUvicornWorker
instead builds the context via i3_fe_core.security.tls.make_server_ssl_context()
and assigns it directly to the uvicorn.Config instance the base class already
built, bypassing gunicorn's ssl_options -> uvicorn ssl_* kwargs ->
create_ssl_context() chain entirely.

WHY gunicorn_mode=False (genuine CERT_REQUIRED) IS THE SHIPPED DEFAULT

lvf-service and gcs-service both ship this same mechanism (direct context
injection onto uvicorn.Config.ssl) with gunicorn_mode=False as their default,
each backed by its own live-handshake verification against its own toolchain.
lvf-service also carries a specific caution worth restating here: this repo's
own sibling once tried a DIFFERENT mechanism for the same problem — assigning
a hand-built ssl.SSLContext to gunicorn.conf.py's own `ssl_context` setting —
and reverted it after six minutes, because that setting is a server hook
(`validate_callable(2)`) UvicornWorker never reads at all, so the assignment
was a silent no-op two ways over. That history is not evidence against
DIRECT INJECTION (this module's mechanism, which bypasses gunicorn's
ssl_options forwarding entirely rather than trying to repurpose it) — see
lvf-service/src/app/lvf_uvicorn_worker.py's docstring for the full account.

VERIFICATION PROVENANCE (MCS-specific)

Unlike inheriting that conclusion, this repository ran its own live-handshake
verification of THIS mechanism, in a Linux container, before shipping
gunicorn_mode=False as the default — see
tests/security/test_mtls_handshake_verification.md for the full methodology
and results, including a real bug that verification found and fixed (see
"WHY __init__() INJECTION IS BROKEN" below). Summary: across workers ∈
{1, 3, 4}, 100 sequential + 80 concurrent no-certificate attempts and 30
sequential untrusted-CA-certificate attempts per worker count (630 total)
produced 0 genuine accepts; 20 sequential + 20 concurrent valid CA-signed
client-certificate attempts per worker count (120 total) were all genuinely
accepted with a real HTTP 200 from /health, not merely a non-exception
response. Measured 2026-08-23 on Python 3.12.14 / gunicorn 23.0.0 / uvicorn
0.46.0 / OpenSSL 3.5.6 (Debian 13 "trixie"), matching requirements.txt's
pins.

Two standing caveats on that result, same as both siblings carry: it was
produced in a container on a development machine, not the deployment host —
re-run before relying on this default in production. And gunicorn cannot run
on Windows at all (fcntl/os.fork) — this mechanism is Linux/Docker-only by
construction; the plain-uvicorn path in main.py is what runs on Windows, and
its gunicorn_mode=False default needs no equivalent verification (see that
module's docstring — there is no gunicorn arbiter in front of it to strip the
client certificate, so the failure mode this verification is checking for
does not apply there).

WHY __init__() INJECTION IS BROKEN (found running this module's own live
handshake verification — see tests/security/test_mtls_handshake_verification.md)

uvicorn.workers.UvicornWorker.__init__ builds self.config = Config(app=None,
...) — the ASGI app is NOT resolved yet at __init__ time. It is only assigned
later, in UvicornWorker._serve(): `self.config.app = self.wsgi`, where
self.wsgi was itself set earlier by gunicorn's own load_wsgi() (called from
init_process(), after __init__() has already returned).

Calling self.config.load() inside __init__(), while self.config.app is still
None, runs uvicorn.config.Config.load()'s `self.loaded_app =
import_from_string(self.app)` against None, then
`self.loaded_app = self.loaded_app()` — calling None() — which raises
TypeError. Config.load() SWALLOWS that TypeError silently whenever
self.factory is False (uvicorn's default, and never set otherwise by this
worker or gunicorn.conf.py): the `except TypeError` branch only acts when
self.factory is True; otherwise nothing happens, and loaded_app is left as
None from the assignment that failed to complete. The interface-detection
code that follows then wraps that None in ASGI2Middleware, and
`self.loaded = True` is set at the end — regardless of the swallowed error.

Later, when _serve() correctly sets self.config.app = self.wsgi (the real
app) and constructs Server(config=self.config), uvicorn.server.Server._serve()
only calls config.load() `if not config.loaded` — and it's already True from
the broken early call, so the real app is never loaded. Every request then
hits ASGI2Middleware wrapping None: `TypeError: 'NoneType' object is not
callable`.

This is invisible to a verification that only measures TLS-layer accept/
reject: a rejected handshake (no cert, or an untrusted-CA cert) never reaches
the ASGI app at all, so it rejects correctly regardless of this bug. An
ACCEPTED handshake reaches the broken app and returns HTTP 500 — which is
still a non-empty, non-exception HTTP response, so a measurement counting
"non-exception + non-empty response" as an accept (matching gcs-service's own
documented TLS-1.3 correction, which fixed a DIFFERENT false positive but
used exactly that criterion) would report this as a passing "accepted"
case without ever checking that the response was actually a working 200.

THE FIX: this module does not call config.load() in __init__() at all — only
make_server_ssl_context() and stashes the result. _serve() is overridden
(mirroring UvicornWorker._serve()'s own five lines, reproduced here rather
than left as an un-interceptable single super() call) to inject the context
AFTER self.config.app = self.wsgi has run and BEFORE Server(config=...) is
constructed — the one point in the lifecycle where the real app is already
set and config.load() has not yet run.

MCS_GUNICORN_CERT_OPTIONAL_FALLBACK reverts to core's own gunicorn_mode=True
acknowledgment (CERT_OPTIONAL, no handshake-level enforcement) for an
operator who hits a real, reproduced problem with direct injection in their
own environment. It IS documented (.env.example's transport-security
section, alongside the other MCS_TLS_* variables) because an undocumented
switch that silently disables i3 §5.4 enforcement is the same species of
problem this module exists to fix: a service that reads as compliant while
something quietly turns compliance off. Setting it disables i3 §5.4 mutual
authentication under gunicorn+UvicornWorker entirely and MUST NOT happen in
production — see .env.example for the full warning text, which this module's
startup log deliberately echoes.
"""
from __future__ import annotations

import logging
import os
import sys

from gunicorn.arbiter import Arbiter
from i3_fe_core.security.tls import make_server_ssl_context
from uvicorn.server import Server
from uvicorn.workers import UvicornWorker

from src.core_components import build_tls_settings

log = logging.getLogger(__name__)

_FALLBACK_VAR = "MCS_GUNICORN_CERT_OPTIONAL_FALLBACK"
_CERT_OPTIONAL_FALLBACK = os.environ.get(_FALLBACK_VAR, "").strip().lower() == "true"
if _CERT_OPTIONAL_FALLBACK:
    # Fires once per gunicorn worker process (module import time), matching
    # src/app/lifecycle.py's house style for loud config-validation warnings.
    log.warning(
        "%s=true — i3 §5.4 mutual authentication is NOT enforced on this "
        "worker. The gunicorn+UvicornWorker listener is running CERT_OPTIONAL "
        "instead of CERT_REQUIRED: a client presenting no certificate is "
        "accepted. This is a break-glass fallback for a reproduced problem "
        "with direct injection, not a supported deployment configuration — "
        "MUST NOT be set in production. See .env.example and this module's "
        "docstring.",
        _FALLBACK_VAR,
    )


class McsUvicornWorker(UvicornWorker):
    """UvicornWorker with a directly-injected i3_fe_core TLS context.

    See module docstring for why the default (gunicorn_mode=False, genuine
    CERT_REQUIRED via direct injection) was chosen and the verification
    evidence behind that choice.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        # Only build the context here — do NOT touch self.config. self.config.app
        # is None until _serve() sets it from self.wsgi; see module docstring
        # ("WHY __init__() INJECTION IS BROKEN") for what calling config.load()
        # at this point actually does.
        tls_settings = build_tls_settings()
        self._mcs_gunicorn_mode = _CERT_OPTIONAL_FALLBACK
        self._mcs_ssl_context = make_server_ssl_context(
            tls_settings, gunicorn_mode=self._mcs_gunicorn_mode
        )

    async def _serve(self) -> None:
        """Mirrors uvicorn.workers.UvicornWorker._serve() exactly (five lines:
        set self.config.app, construct Server, install the SIGQUIT handler,
        serve, check server.started), with the TLS context injected in the one
        spot in the worker lifecycle where that's actually safe: after
        self.config.app is set to the real application and before Server(...)
        is constructed, so config.load() (called by Server._serve() itself,
        `if not config.loaded`) resolves the real app rather than None. See
        module docstring for why __init__() cannot do this.
        """
        self.config.app = self.wsgi
        if not self.config.loaded:
            self.config.load()
        if self._mcs_ssl_context is not None:
            self.config.ssl = self._mcs_ssl_context
            log.info(
                "McsUvicornWorker: injected i3_fe_core TLS context "
                "(gunicorn_mode=%s, verify_mode=%s)",
                self._mcs_gunicorn_mode,
                self._mcs_ssl_context.verify_mode,
            )
        server = Server(config=self.config)
        self._install_sigquit_handler()
        await server.serve(sockets=self.sockets)
        if not server.started:
            sys.exit(Arbiter.WORKER_BOOT_ERROR)
