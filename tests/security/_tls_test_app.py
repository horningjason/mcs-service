"""Minimal ASGI app for tests/security's live-handshake tests.

Deliberately not src.server:app: the handshake tests exercise the TLS
context-construction and injection mechanism (main.py / McsUvicornWorker),
not MCS business logic, which needs GIS data and .env configuration that
would only add unrelated failure modes to a security test.

Being a bare Starlette app is also what makes the multi-worker gunicorn cases
in test_mtls_handshake.py safe to run. The real src.server:app starts a SIP
notifier and a GIS reload watcher with no leader gate, which is exactly why
gunicorn.conf.py hardcodes workers = 1 and fails fast above it (see that
file's module docstring). This app has neither, so nothing races when the
test suite runs 3-4 workers to exercise the injection mechanism.

Returning a distinguishable body matters: the accept-path tests assert on a
real HTTP 200 with this body, not merely on "some bytes came back". See
test_mtls_handshake.py's `test_gunicorn_trusted_client_cert_is_accepted`
for why that distinction caught a real bug in this repo.
"""
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route


async def _ok(request):
    return PlainTextResponse("ok")


app = Starlette(routes=[Route("/", _ok)])
