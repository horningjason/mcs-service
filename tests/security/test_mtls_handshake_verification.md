# mTLS handshake verification — gunicorn + McsUvicornWorker

Referenced from `src/app/mcs_uvicorn_worker.py`'s module docstring
(VERIFICATION PROVENANCE). Records the live-handshake measurement behind that
module's `gunicorn_mode=False` (genuine `ssl.CERT_REQUIRED`) default, and the
real bug found and fixed while producing it.

**This document records the original one-off measurement.** The same coverage
is now committed as an automated suite in
`tests/security/test_mtls_handshake.py` (ported from `lvf-service`), which is
the thing to run going forward:

```
python -m pytest tests/security -v          # 7 gunicorn cases SKIP on Windows
```

Gunicorn is POSIX-only, so on Windows that reports `6 passed, 7 skipped` — and
a skip is not a pass. To actually exercise the gunicorn path:

```
docker build -t mcs-service:test .
docker run --rm -v "$PWD/tests:/app/tests:ro" \
  -v "$PWD/pyproject.toml:/app/pyproject.toml:ro" \
  -w /app mcs-service:test python -m pytest tests/security -v
```

(`.dockerignore` excludes `**/tests/` from the image on purpose — production
images should not ship tests — hence the mounts.) Last run 2026-12-06,
after the move to `python:3.14-slim` (Python 3.14.10, OpenSSL 3.5.10):
**13 passed** in the container. The previous run, 2026-08-23 on Python
3.12.14, was also 13 passed; 6 passed / 7 skipped on Windows.

## Why this exists as a written record rather than just a docstring claim

`lvf-service` and `gcs-service` each ship the same class of worker
(`LvfUvicornWorker`/`GcsUvicornWorker`) with `gunicorn_mode=False` as their
default, each backed by their own live-handshake verification on their own
toolchain. This repository's `McsUvicornWorker` does not inherit that
conclusion on trust — it reproduces the verification independently, on this
repository's own toolchain, in a Linux container (gunicorn is POSIX-only;
this cannot run natively on the Windows development machine this repo is
otherwise built on).

## What was actually found

**The siblings' `__init__()`-based injection pattern does not work.**
Copying it verbatim into `McsUvicornWorker` and running it against a real
`gunicorn --worker-class ... src.server:app` produced every accepted
connection returning `HTTP 500: TypeError: 'NoneType' object is not
callable`, and gunicorn logging `ASGI 'lifespan' protocol appears
unsupported` at worker boot — while the TLS handshake accept/reject decision
itself was already correct.

Root cause, traced directly in the installed `uvicorn`/`gunicorn` source
inside the verification container:

- `uvicorn.workers.UvicornWorker.__init__` builds `self.config =
  Config(app=None, ...)` — the real ASGI application is not resolved yet.
- It is only assigned later, in `UvicornWorker._serve()`:
  `self.config.app = self.wsgi` (itself set earlier by gunicorn's own
  `load_wsgi()`).
- Calling `self.config.load()` inside `__init__()` — before that assignment
  — runs `uvicorn.config.Config.load()`'s `self.loaded_app =
  import_from_string(self.app)` against `None`, then `self.loaded_app =
  self.loaded_app()`, i.e. calling `None()`. This raises `TypeError`.
- `Config.load()` **silently swallows that `TypeError`** when
  `self.factory` is `False` (uvicorn's default, never overridden here or by
  either sibling): the `except TypeError` branch only acts when
  `self.factory` is `True`. `loaded_app` is left as `None` from the
  assignment that never completed, then wrapped in `ASGI2Middleware`, and
  `self.loaded = True` is set regardless.
- Later, `_serve()` sets `self.config.app` to the real application and
  constructs `Server(config=self.config)`. `uvicorn.server.Server._serve()`
  only calls `config.load()` `if not config.loaded` — already `True` from
  the broken early call — so the real application is never loaded. Every
  request hits `ASGI2Middleware(None)`.

**Why the siblings' own verification did not catch this:** their
methodology (and this repo's) measures TLS-layer accept/reject by checking
for a non-empty HTTP response, specifically correcting for a TLS 1.3
subtlety (client-certificate authentication is a *post-handshake* exchange
per RFC 8446 §4.3.2, so a client-side `wrap_socket()` success alone doesn't
prove server-side acceptance). A rejected handshake (no cert, or an
untrusted-CA cert) never reaches the ASGI application at all, so it rejects
correctly regardless of this bug — but an *accepted* handshake reaches the
broken application and returns `HTTP 500`, which is still a non-empty,
non-exception HTTP response. A pass criterion of "non-exception + non-empty
response" — exactly the criterion documented in `gcs-service`'s own
handshake-verification history — counts that 500 as a passing accept without
ever checking the response was a working `200`.

**The fix:** `McsUvicornWorker` does not call `config.load()` in
`__init__()` at all — it only builds the `ssl.SSLContext` there and stashes
it. `_serve()` is overridden (reproducing `UvicornWorker._serve()`'s own five
lines rather than leaving no seam to intercept) to inject the context after
`self.config.app = self.wsgi` has run and before `Server(config=...)` is
constructed — the one point in the worker lifecycle where the real
application is already set and `config.load()` has not yet run. See
`src/app/mcs_uvicorn_worker.py` for the implementation and full inline
account.

### Negative control: the committed suite provably catches this

Claiming a test catches a bug is worth less than demonstrating it, so this
was measured too. The broken `__init__()`-injection variant was reconstructed
and mounted over the container's copy of `src/app/mcs_uvicorn_worker.py`
(the repo file itself untouched), and the full suite re-run against it:

```
2 failed, 11 passed
FAILED test_gunicorn_trusted_client_cert_is_accepted
FAILED test_gunicorn_cert_optional_fallback_does_not_enforce
```

Both failures are `_assert_real_200()` rejecting an `HTTP/1.1 500 Internal
Server Error`. **Those are exactly — and only — the two tests carrying the
strengthened accept-path assertion.** Every other case, including all six
TLS-rejection cases on the gunicorn path, passed against the broken worker,
because rejection happens at the TLS layer above the application.

The corollary is the reason that assertion exists: `lvf-service` and
`gcs-service` assert only `ok` on those two cases, so **their suites would
report 13/13 green against a service that cannot answer a single request.**
That is an inference about their code from this repo's measurement, not a
run of their suites — but it is worth their checking, since both ship the
`__init__()` pattern on the same pins (`uvicorn==0.46.0`, `gunicorn==23.0.0`).

## Toolchain

Measured 2026-08-23 in a Debian 13 (trixie) container built from this
repository's own `Dockerfile`: Python 3.12.14, gunicorn 23.0.0, uvicorn
0.46.0, OpenSSL 3.5.6. Matches `requirements.txt`'s pins
(`gunicorn==23.0.0`, `uvicorn[standard]==0.46.0`).

## Methodology

A throwaway PKI: one CA (`ca.crt`/`ca.key`), a server certificate signed by
it (`server.crt`/`server.key`, SAN `localhost`/`127.0.0.1`), a client
certificate signed by the *same* CA (`client.crt`/`client.key` — the
positive control), and a second, independent CA with its own client
certificate (`untrusted_client.crt`/`untrusted_client.key` — a negative
control the siblings' own verification did not include).

The server ran as `gunicorn --worker-class
src.app.mcs_uvicorn_worker.McsUvicornWorker --workers {1,3,4} src.server:app`
with `MCS_TLS_MODE=mtls` pointed at the PKI above, inside a container built
from this repo's `Dockerfile`. `MCS_ENABLE_SIP=false` and no
`MCS_GPKG_PATH` — irrelevant to a TLS-layer measurement, and the service's
own documented degraded-start contract means it comes up cleanly without
either.

For each of `workers ∈ {1, 3, 4}`, a Python client (raw `ssl.SSLContext`,
`PROTOCOL_TLS_CLIENT`, verifying against `ca.crt`) made:

| Case | Attempts | Mode |
|---|---:|---|
| No client certificate | 100 | sequential |
| No client certificate | 80 | concurrent (80 threads) |
| Client cert from the untrusted CA | 30 | sequential |
| Valid CA-signed client cert (positive control) | 20 | sequential |
| Valid CA-signed client cert (positive control) | 20 | concurrent (20 threads) |

An "accept" required an actual non-empty response after a successful
handshake, not merely the absence of a client-side exception — the same
correction `gcs-service`'s own verification history documents needing.

## Results

630 malicious/invalid attempts total across the three worker counts (210 ×
3), **0 false accepts**. 120 valid-certificate attempts total, **120/120
genuine accepts** (`HTTP/1.1 200 OK` from `/health`, confirming the fixed
worker actually serves real application responses, not just a correct TLS
decision).

| workers | no-cert seq (100) | no-cert conc (80) | untrusted-CA seq (30) | valid seq (20) | valid conc (20) |
|---:|---:|---:|---:|---:|---:|
| 1 | 0 accept | 0 accept | 0 accept | 20/20 | 20/20 |
| 3 | 0 accept | 0 accept | 0 accept | 20/20 | 20/20 |
| 4 | 0 accept | 0 accept | 0 accept | 20/20 | 20/20 |

The `MCS_GUNICORN_CERT_OPTIONAL_FALLBACK=true` escape hatch was also
exercised directly: with it set, `verify_mode` was confirmed as
`ssl.CERT_OPTIONAL` (`1`) via the worker's own startup log, the documented
warning fired, and a no-certificate connection was — correctly, per that
mode's design — accepted with a real `200`.

## Standing caveats (same as both siblings carry)

Produced in a container on a development machine, not the deployment host —
re-run before relying on this default in production. Gunicorn cannot run on
Windows at all (`fcntl`/`os.fork`); this mechanism is Linux/Docker-only by
construction. The plain-uvicorn path in `main.py` needs no equivalent
verification — there is no gunicorn arbiter in front of it to strip the
client certificate, so the specific failure mode this document verifies
against does not apply there (confirmed separately, directly on the host, in
this same work: no-cert rejected, valid cert accepted, untrusted-CA cert
rejected).

This verification exercised the TLS/ASGI mechanism in isolation
(`MCS_ENABLE_SIP=false`, no GIS data). It did not exercise gunicorn's
`--workers` alongside a real deployment's other unresolved concerns —
notably, `gunicorn.conf.py` hardcodes `workers = 1` and fails fast if an
operator raises it, specifically because the SIP notifier and GIS reload
watcher have no leader gate. That is a separate, tracked gap (see
`gunicorn.conf.py`'s module docstring) and is orthogonal to what this
document verifies.
