"""Gunicorn config for tests/security's live-handshake tests.

Structurally identical to gunicorn.conf.py (same worker_class, same
validate_tls_files() gate) but binds tests/security/_tls_test_app:app on a
test-controlled port (MCS_TEST_PORT) instead of src.server:app on 8000 — see
_run_uvicorn_test_server.py's docstring for why the plain-uvicorn side of
this test suite avoids the real app too.

MCS_TEST_WORKERS (default 1) sets the worker count, and the tests exercising
the injection mechanism deliberately pass more than one: this repo's own
verification (tests/security/test_mtls_handshake_verification.md) records
that a single worker handling a single attempt looks clean regardless of
whether the mechanism underneath is sound.

WHY THIS DOES NOT CARRY gunicorn.conf.py's workers-above-1 FAIL-FAST GUARD

The real gunicorn.conf.py hardcodes `workers = 1` and exits if MCS_WORKERS>1,
because src.server:app starts a SIP notifier and a GIS reload watcher that
have no leader gate. That constraint is a property of the *application*, not
of the TLS mechanism: tests/security/_tls_test_app.py is a bare Starlette
route with neither, so running it under several workers races nothing. This
config reads MCS_TEST_WORKERS — a separate variable — precisely so raising it
here can never be mistaken for raising MCS_WORKERS there.

It also omits the real config's on_starting/child_exit Prometheus hooks: the
test app publishes no metrics, and clearing the multiprocess directory as a
side effect of a security test would reach outside the test's own scope.

Run as a subprocess:
    gunicorn -c tests/security/_gunicorn_test.conf.py tests.security._tls_test_app:app
"""
import os
import sys

from src.core_components import build_tls_settings, validate_tls_files

bind = f"127.0.0.1:{os.environ.get('MCS_TEST_PORT', '8443')}"
worker_class = "src.app.mcs_uvicorn_worker.McsUvicornWorker"
workers = int(os.environ.get("MCS_TEST_WORKERS", "1"))
timeout = 30
graceful_timeout = 5
loglevel = "warning"

_tls_error = validate_tls_files(build_tls_settings())
if _tls_error is not None:
    print(f"ERROR: {_tls_error}", file=sys.stderr)
    sys.exit(1)
