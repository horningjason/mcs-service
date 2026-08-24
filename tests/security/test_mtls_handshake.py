"""Live-handshake verification for MCS's TLS/mTLS listener (i3 §2.8.1, §5.4).

These tests attempt real TLS connections against real subprocesses (plain
uvicorn via main.py's mechanism, and gunicorn+UvicornWorker via
McsUvicornWorker's) and assert on the OBSERVED handshake outcome — not on
`ssl.SSLContext` attributes or environment variables. The sibling repo this
suite is ported from records why that distinction matters: lvf-service's
commit b36d4f8 ("mTLS gunicorn") once assigned a hand-built CERT_REQUIRED
ssl.SSLContext to a config variable that was never actually read by the code
serving connections, so it silently accepted anonymous clients while looking
compliant; d22c312 ("Reverting mTLS work") backed it out six minutes later.
A test that only inspects `make_server_ssl_context(...).verify_mode` would
have passed throughout that episode.

MCS's own history added a second reason, and it shaped this file — see
"ACCEPT-PATH ASSERTIONS ARE STRONGER HERE" below.

Coverage matrix — every case runs against BOTH launch paths:

    case                          uvicorn   gunicorn+McsUvicornWorker
    no client certificate         reject    reject (sequential + concurrent,
                                            multi-worker)
    untrusted client certificate  reject    reject
    valid client certificate      accept    accept
    TLS 1.1 or lower              reject    reject
    non-PFS cipher                reject    reject

Plus two path-specific cases: MCS_TLS_MODE=disabled still serves plaintext
(uvicorn), and MCS_GUNICORN_CERT_OPTIONAL_FALLBACK genuinely does not
enforce (gunicorn) — the break-glass switch must behave exactly as
documented, in both directions.

The no-certificate case is exercised both sequentially and concurrently
under multiple workers because that is precisely where the sibling repos'
original bug lived: a single worker handling a single attempt looks clean
whether or not the underlying mechanism is sound. See those two tests'
docstrings.

ACCEPT-PATH ASSERTIONS ARE STRONGER HERE THAN IN THE SIBLING SUITES

lvf-service's and gcs-service's `test_gunicorn_trusted_client_cert_is_accepted`
assert only `ok` — that *something* came back. This suite additionally
requires a real HTTP 200. That is not gratuitous strictness: porting those
repos' `__init__()`-based context injection verbatim into McsUvicornWorker
produced a listener whose TLS decisions were all correct while every accepted
request returned `HTTP 500` (`TypeError: 'NoneType' object is not callable`),
because calling `self.config.load()` in `__init__()` resolves the ASGI app
while it is still None and latches `config.loaded = True`. `_attempt_handshake`
returns ok=True for a 500 — it is a genuine, non-empty HTTP response — so an
`assert ok` alone passes against a completely broken application.
src/app/mcs_uvicorn_worker.py's module docstring has the full root cause;
tests/security/test_mtls_handshake_verification.md has the measurement.

gunicorn is POSIX-only (fcntl, os.fork) — the gunicorn-marked cases are
skipped on Windows, matching gunicorn.conf.py's own documented constraint.
A SKIP IS NOT A PASS: on Windows the gunicorn path is unverified, not
verified-good. Run this suite on Linux/Docker before trusting mTLS
enforcement in production. The repo's own Dockerfile is a convenient way to
do that:

    docker build -t mcs-service:test .
    docker run --rm mcs-service:test python -m pytest tests/security -v

(that image has no dev dependencies installed by default — see
requirements.txt, which pins pytest.)
"""
from __future__ import annotations

import contextlib
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

try:
    import fcntl  # noqa: F401

    _HAS_FCNTL = True
except ImportError:
    _HAS_FCNTL = False

requires_gunicorn = pytest.mark.skipif(
    not _HAS_FCNTL,
    reason="gunicorn requires POSIX (fcntl/os.fork) — see gunicorn.conf.py's own constraint",
)


# ---------------------------------------------------------------------------
# Server process management
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_for_port(port: int, timeout: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with contextlib.suppress(OSError):
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        time.sleep(0.2)
    return False


@contextlib.contextmanager
def _uvicorn_server(env: dict):
    port = _free_port()
    full_env = {**os.environ, **env, "MCS_TEST_PORT": str(port)}
    proc = subprocess.Popen(
        [sys.executable, "-m", "tests.security._run_uvicorn_test_server"],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        if not _wait_for_port(port):
            out = proc.stdout.read().decode(errors="replace") if proc.stdout else ""
            proc.terminate()
            pytest.fail(f"uvicorn test server did not start on {port}. Output:\n{out}")
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _gunicorn_executable() -> str:
    candidate = Path(sys.executable).parent / "gunicorn"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("gunicorn")
    if found:
        return found
    raise RuntimeError("gunicorn executable not found next to sys.executable or on PATH")


@contextlib.contextmanager
def _gunicorn_server(env: dict, *, cert_optional_fallback: bool = False, workers: int = 1):
    port = _free_port()
    full_env = {
        **os.environ,
        **env,
        "MCS_TEST_PORT": str(port),
        "MCS_TEST_WORKERS": str(workers),
        "MCS_GUNICORN_CERT_OPTIONAL_FALLBACK": "true" if cert_optional_fallback else "false",
    }
    proc = subprocess.Popen(
        [
            _gunicorn_executable(),
            "-c",
            "tests/security/_gunicorn_test.conf.py",
            "tests.security._tls_test_app:app",
        ],
        cwd=str(REPO_ROOT),
        env=full_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        if not _wait_for_port(port):
            out = proc.stdout.read().decode(errors="replace") if proc.stdout else ""
            proc.terminate()
            pytest.fail(f"gunicorn test server did not start on {port}. Output:\n{out}")
        yield port
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


# ---------------------------------------------------------------------------
# Client-side raw TLS
# ---------------------------------------------------------------------------


def _client_context(
    ca_cert: Path,
    *,
    client_cert: Path | None = None,
    client_key: Path | None = None,
    maximum_version: ssl.TLSVersion | None = None,
    ciphers: str | None = None,
) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=str(ca_cert))
    if client_cert is not None:
        ctx.load_cert_chain(certfile=str(client_cert), keyfile=str(client_key))
    if maximum_version is not None:
        ctx.maximum_version = maximum_version
    if ciphers is not None:
        ctx.set_ciphers(ciphers)
    return ctx


def _attempt_handshake(port: int, ctx: ssl.SSLContext, timeout: float = 5.0) -> tuple[bool, str]:
    """Attempt a real TLS handshake + tiny HTTP request. Returns (ok, detail).

    ok is True only when an actual HTTP response came back — NOT merely when
    ctx.wrap_socket() returned without raising. Under TLS 1.3, client
    certificate authentication is a POST-handshake exchange (RFC 8446 §4.3.2):
    the client's wrap_socket() can return successfully — its own view of the
    handshake is complete — before the server has finished validating the
    certificate the client just sent, and an async server (uvicorn's asyncio
    SSL transport) can accept the connection at the transport layer and only
    abort it a moment later once verification fails server-side. From the
    client's perspective this looks like "handshake succeeded, then zero
    bytes and a reset" rather than an exception at handshake time — a real
    rejection, just a differently-shaped one. Treating any non-exception as
    acceptance would be a shallow-verification bug, so a genuine (non-empty)
    HTTP response is required before this returns ok=True.

    ok=True still means only "the TLS layer let this through and the server
    said something" — it does NOT mean the application behind it works. The
    accept-path tests assert on the response content as well; see this
    module's docstring.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname="localhost") as tls_sock:
                tls_sock.settimeout(timeout)
                tls_sock.sendall(
                    b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"
                )
                data = tls_sock.recv(200)
                if not data:
                    return False, "handshake returned but connection closed with no data (post-handshake rejection)"
                return True, data.decode(errors="replace")
    except ssl.SSLError as exc:
        return False, f"SSLError: {exc}"
    except (ConnectionResetError, ConnectionAbortedError, OSError) as exc:
        return False, f"{type(exc).__name__}: {exc}"


def _assert_real_200(detail: str, *, path: str) -> None:
    """Assert an accepted connection got a WORKING application response, not
    merely bytes.

    Split out and shared by both launch paths because this is the assertion
    that catches a broken-but-listening server. `_attempt_handshake` returns
    ok=True for an HTTP 500 — it is a real, non-empty HTTP response — so
    `assert ok` alone passes against an application that raises on every
    request. That is not hypothetical: it is exactly what the sibling repos'
    __init__()-based injection produced when it was first ported here. See
    src/app/mcs_uvicorn_worker.py's module docstring.
    """
    assert "200" in detail, (
        f"{path}: the connection was accepted but the application did not return "
        f"HTTP 200. The TLS layer is working and the app behind it is not — check "
        f"src/app/mcs_uvicorn_worker.py's injection point (a 500 with "
        f"\"'NoneType' object is not callable\" means config.load() ran before "
        f"the ASGI app was resolved; see that module's docstring). Got: {detail!r}"
    )
    assert "ok" in detail.lower(), (
        f"{path}: expected tests/security/_tls_test_app.py's body 'ok' in the "
        f"response; got: {detail!r}"
    )


def _mtls_env(pki) -> dict:
    return {
        "MCS_TLS_MODE": "mtls",
        "MCS_TLS_CERT_FILE": str(pki.server_cert),
        "MCS_TLS_KEY_FILE": str(pki.server_key),
        "MCS_TLS_CA_FILE": str(pki.ca_cert),
    }


# ---------------------------------------------------------------------------
# Plain-uvicorn path (main.py's mechanism) — runs everywhere, Windows included
# ---------------------------------------------------------------------------


def test_uvicorn_no_client_cert_is_rejected(tls_pki):
    """§5.4: an mtls listener MUST NOT accept a connection with no client
    certificate. This is the exact scenario MCS shipped for months before the
    TLS wiring: main.py hardcoded ssl.CERT_OPTIONAL with a comment conceding
    "this is not equivalent to enforcing mTLS"."""
    with _uvicorn_server(_mtls_env(tls_pki)) as port:
        ok, detail = _attempt_handshake(port, _client_context(tls_pki.ca_cert))
    assert not ok, f"expected the handshake to be rejected with no client cert; got: {detail}"


def test_uvicorn_untrusted_client_cert_is_rejected(tls_pki):
    with _uvicorn_server(_mtls_env(tls_pki)) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.untrusted_client_cert,
            client_key=tls_pki.untrusted_client_key,
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert not ok, f"expected the handshake to be rejected for an untrusted client cert; got: {detail}"


def test_uvicorn_trusted_client_cert_is_accepted(tls_pki):
    with _uvicorn_server(_mtls_env(tls_pki)) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.trusted_client_cert,
            client_key=tls_pki.trusted_client_key,
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert ok, f"expected the handshake to succeed for a CA-signed client cert; got: {detail}"
    _assert_real_200(detail, path="uvicorn")


def test_uvicorn_tls_1_1_is_rejected(tls_pki):
    """i3 §2.8.1: MUST NOT offer or accept TLS 1.0/1.1."""
    with _uvicorn_server(_mtls_env(tls_pki)) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.trusted_client_cert,
            client_key=tls_pki.trusted_client_key,
            maximum_version=ssl.TLSVersion.TLSv1_1,
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert not ok, f"expected a TLS-1.1-capped handshake to be rejected; got: {detail}"


def test_uvicorn_non_pfs_cipher_is_rejected(tls_pki):
    """i3 §2.8.1: perfect forward secrecy MUST be used within the ESInet.
    AES128-SHA is a static (non-ECDHE/DHE) TLS 1.2 cipher — no PFS."""
    try:
        weak_ctx_probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        weak_ctx_probe.set_ciphers("AES128-SHA")
    except ssl.SSLError as exc:
        pytest.skip(
            f"this OpenSSL build refuses to offer AES128-SHA at all (no PFS-less "
            f"cipher reachable client-side to probe with): {exc}"
        )

    with _uvicorn_server(_mtls_env(tls_pki)) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.trusted_client_cert,
            client_key=tls_pki.trusted_client_key,
            maximum_version=ssl.TLSVersion.TLSv1_2,
            ciphers="AES128-SHA",
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert not ok, f"expected a non-PFS-cipher-only handshake to be rejected; got: {detail}"


def test_uvicorn_disabled_mode_serves_plaintext(tls_pki):
    """Baseline: MCS_TLS_MODE=disabled must remain plaintext HTTP for local
    development — this wiring must not silently force TLS."""
    with _uvicorn_server({"MCS_TLS_MODE": "disabled"}) as port:
        with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
            sock.sendall(b"GET / HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n")
            data = sock.recv(200)
    assert b"200" in data or b"ok" in data.lower()


# ---------------------------------------------------------------------------
# gunicorn+UvicornWorker path — POSIX only
# ---------------------------------------------------------------------------


@requires_gunicorn
def test_gunicorn_no_client_cert_is_rejected_under_multiple_workers(tls_pki):
    """Shipped configuration (McsUvicornWorker's default gunicorn_mode=False,
    direct-injected CERT_REQUIRED — see that module's docstring for the full
    verification history, including gcs-service's earlier false alarm from a
    measurement bug in this same kind of test). Uses multiple workers and
    repeated attempts deliberately: a single worker + a single attempt looks
    clean regardless of whether the underlying mechanism is reliable — that
    was true of lvf-service's original CERT_REQUIRED attempt (b36d4f8) and,
    briefly, of gcs-service's own first pass at verifying this exact
    mechanism. 0 accepted out of many attempts is the bar; anything else
    means the mechanism has regressed and src/app/mcs_uvicorn_worker.py's
    default needs to be revisited before this test is loosened."""
    attempts = 24
    accepted = 0
    with _gunicorn_server(_mtls_env(tls_pki), workers=3) as port:
        for _ in range(attempts):
            ok, _detail = _attempt_handshake(port, _client_context(tls_pki.ca_cert))
            if ok:
                accepted += 1
    assert accepted == 0, (
        f"{accepted}/{attempts} no-cert connections were accepted under 3 "
        f"gunicorn workers — direct injection no longer reliably enforces "
        f"CERT_REQUIRED in this toolchain. Do not treat this as a flake; see "
        f"src/app/mcs_uvicorn_worker.py's module docstring and "
        f"tests/security/test_mtls_handshake_verification.md, which record "
        f"this mechanism measuring 0/630 false accepts when it was verified. "
        f"Either the toolchain regressed or something changed in "
        f"McsUvicornWorker — investigate before loosening this assertion, and "
        f"set MCS_GUNICORN_CERT_OPTIONAL_FALLBACK=true only as a temporary "
        f"mitigation while doing so."
    )


@requires_gunicorn
def test_gunicorn_no_client_cert_is_rejected_concurrently(tls_pki):
    """Concurrent counterpart to the sequential multi-worker case above.

    Sequential attempts arrive one at a time, so each worker handles them
    from a quiescent state. Concurrency is a materially different shape:
    several handshakes land on the same worker's event loop at once, and on
    a fresh worker some arrive before its first request has finished warming
    the process. If direct injection were racy — if `self.config.ssl` could
    be read before the override lands, or a worker could ever serve a
    connection with the base class's un-injected context — this is the
    arrangement that would expose it, and the sequential test would not.

    That risk is not purely theoretical for THIS repo's worker: unlike the
    siblings, McsUvicornWorker injects from _serve() rather than __init__(),
    i.e. later in the worker lifecycle (see its module docstring for why
    __init__() is not an option). Later injection is exactly the shape where
    "a connection arrives before the override lands" would be a real
    concern, so this concurrent case earns its keep here more than it does
    upstream.
    """
    attempts = 80
    thread_count = 20

    with _gunicorn_server(_mtls_env(tls_pki), workers=4) as port:

        def _one_attempt(_i: int) -> tuple[bool, str]:
            # A fresh client context per thread: sharing one SSLContext
            # across concurrent handshakes tests context reuse, not 80
            # independent clients arriving at once, which is the scenario
            # of interest here.
            return _attempt_handshake(port, _client_context(tls_pki.ca_cert))

        with ThreadPoolExecutor(max_workers=thread_count) as pool:
            results = list(pool.map(_one_attempt, range(attempts)))

    accepted = [detail for ok, detail in results if ok]
    assert not accepted, (
        f"{len(accepted)}/{attempts} no-cert connections were accepted under "
        f"{thread_count} concurrent threads against 4 gunicorn workers, while "
        f"the sequential case may well still pass — that combination means "
        f"CERT_REQUIRED enforcement is RACY, not merely broken, which is worse: "
        f"it will look fine in a low-traffic smoke test and admit anonymous "
        f"clients under load. Do not treat this as a flake and do not set "
        f"MCS_GUNICORN_CERT_OPTIONAL_FALLBACK to make it pass — that switch "
        f"disables the very enforcement this measures. First accepted "
        f"response: {accepted[0][:200]!r}"
    )


@requires_gunicorn
def test_gunicorn_untrusted_client_cert_is_rejected(tls_pki):
    with _gunicorn_server(_mtls_env(tls_pki), workers=3) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.untrusted_client_cert,
            client_key=tls_pki.untrusted_client_key,
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert not ok, f"expected the handshake to be rejected for an untrusted client cert; got: {detail}"


@requires_gunicorn
def test_gunicorn_trusted_client_cert_is_accepted(tls_pki):
    """Accept path under gunicorn — asserted harder than the sibling suites
    assert it, and deliberately so.

    lvf-service's and gcs-service's equivalents stop at `assert ok`. That is
    not sufficient: it passes against a listener whose TLS decisions are
    perfect and whose application raises on every request, because a 500 is
    still a real HTTP response. Porting their __init__()-injection verbatim
    into this repo produced exactly that, and this assertion is what
    distinguishes it. See src/app/mcs_uvicorn_worker.py's module docstring.
    """
    with _gunicorn_server(_mtls_env(tls_pki), workers=3) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.trusted_client_cert,
            client_key=tls_pki.trusted_client_key,
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert ok, f"a CA-signed client cert should always be accepted; got: {detail}"
    _assert_real_200(detail, path="gunicorn+McsUvicornWorker")


@requires_gunicorn
def test_gunicorn_cert_optional_fallback_does_not_enforce(tls_pki):
    """The break-glass fallback (MCS_GUNICORN_CERT_OPTIONAL_FALLBACK=true —
    documented in .env.example, see src/app/mcs_uvicorn_worker.py) reverts
    to core's own gunicorn_mode=True acknowledgment and must NOT enforce, so
    an operator who sets it as a temporary mitigation gets exactly the
    documented (lack of) behaviour, not a surprise either way.

    The 200 assertion matters on this path too, for a reason specific to what
    this switch does: it is the one configuration where an anonymous client
    reaches the application. If the application were broken, every other
    gunicorn case here would still pass (they all assert rejection, which
    happens at the TLS layer, above the app), and this case's `assert ok`
    would pass on a 500 — leaving the whole gunicorn half of the matrix green
    against a service that cannot answer a single request.
    """
    with _gunicorn_server(_mtls_env(tls_pki), cert_optional_fallback=True) as port:
        ok, detail = _attempt_handshake(port, _client_context(tls_pki.ca_cert))
    assert ok, (
        f"expected the CERT_OPTIONAL fallback to accept a no-cert connection "
        f"— if this now rejects, core's gunicorn_mode contract changed; got: {detail}"
    )
    _assert_real_200(detail, path="gunicorn+McsUvicornWorker (CERT_OPTIONAL fallback)")


@requires_gunicorn
def test_gunicorn_tls_1_1_is_rejected(tls_pki):
    """The TLS-version floor is applied by _apply_tls_constraints() before
    either gunicorn_mode branch — independent of the cert-requirement
    question, this must hold under gunicorn+UvicornWorker too, and does
    under the shipped configuration."""
    with _gunicorn_server(_mtls_env(tls_pki)) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.trusted_client_cert,
            client_key=tls_pki.trusted_client_key,
            maximum_version=ssl.TLSVersion.TLSv1_1,
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert not ok, f"expected a TLS-1.1-capped handshake to be rejected under gunicorn; got: {detail}"


@requires_gunicorn
def test_gunicorn_non_pfs_cipher_is_rejected(tls_pki):
    """i3 §2.8.1 PFS, asserted on the gunicorn path as well as the uvicorn one.

    Like the TLS-version floor, the PFS cipher list is applied by core's
    _apply_tls_constraints() before either gunicorn_mode branch, so this is
    not a second, independent enforcement decision. It is asserted separately
    anyway because on this path the whole context reaches the listener
    through McsUvicornWorker's injection rather than main.py's direct
    assignment: a regression that lost the injected context would take the
    cipher floor down with it, and this case would catch that even in a
    configuration where client certificates were not in play.
    """
    try:
        weak_ctx_probe = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        weak_ctx_probe.set_ciphers("AES128-SHA")
    except ssl.SSLError as exc:
        pytest.skip(
            f"this OpenSSL build refuses to offer AES128-SHA at all (no PFS-less "
            f"cipher reachable client-side to probe with): {exc}"
        )

    with _gunicorn_server(_mtls_env(tls_pki)) as port:
        ctx = _client_context(
            tls_pki.ca_cert,
            client_cert=tls_pki.trusted_client_cert,
            client_key=tls_pki.trusted_client_key,
            maximum_version=ssl.TLSVersion.TLSv1_2,
            ciphers="AES128-SHA",
        )
        ok, detail = _attempt_handshake(port, ctx)
    assert not ok, (
        f"expected a non-PFS-cipher-only handshake to be rejected under "
        f"gunicorn; got: {detail}"
    )
