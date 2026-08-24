"""Gunicorn configuration for the MCS service (per-machine multi-worker).

Run with:
    python prewarm.py && gunicorn -c gunicorn.conf.py src.server:app

WORKERS IS HARDCODED TO 1 — this is deliberate, not a placeholder.

Neither the SIP notifier nor the GIS reload watcher has a leader gate.
src/app/lifecycle.py's lifespan_startup() starts the SIP adapter
unconditionally on every worker, and SipWireAdapter.start() swallows a
failed UDP/TCP bind at log.info and returns — no exception, no error-level
log. Under MCS_WORKERS>1 that means: one worker wins the SIP port bind, the
rest log a single INFO line and keep serving HTTP normally, and whichever
worker won publishes its own in-process ElementState as though it were the
element's state — a silent, non-deterministic startup race. The GIS reload
watcher would independently duplicate too: every worker would run its own
polling thread against the same GeoPackage (wasteful but not corrupting,
since DatasetCache's cache writes are atomic — unlike the SIP case this one
degrades gracefully, but it's still N redundant reload cycles and N
independent ElementState views instead of one).

i3_fe_core.runtime.worker.WorkerContext is the seam for fixing this, but
wiring it is not suffient on its own: SingleWorkerContext — the only
implementation core ships — always returns is_leader()==True with no
cross-process coordination. Under real multi-worker gunicorn, N independent
SingleWorkerContext instances (one per process) would each report itself as
leader, which does not close the SIP-bind race described above; it would
require a real cross-process backend (a file lock is the natural fit for a
single-machine gunicorn deployment; Redis/etcd for anything distributed),
which core does not ship. Note also: gcs-service's own is_leader() gate only
covers its SIP notifier start — its GIS-reload watcher thread is unconditional
per-worker, same as this repo's, so wiring WorkerContext the way the GCS does
would not by itself close that half of the gap either.

TLS: file-existence validation mirrors main.py, but the actual SSL context is
NOT built here through gunicorn's own certfile/keyfile/cert_reqs/ca_certs
settings — that path cannot express i3 §2.8.1's TLS-1.2 floor or PFS cipher
suite. worker_class below points at src/app/mcs_uvicorn_worker.py's
McsUvicornWorker, which builds the context through
i3_fe_core.security.tls.make_server_ssl_context() and injects it directly —
see that module's docstring for the full mechanism and this repo's own
live-handshake verification behind its gunicorn_mode=False default.

Multi-worker requires Linux or Docker — gunicorn is POSIX-only.
"""

import os
import sys

from src.core_components import build_tls_settings, validate_tls_files
from src.observability import metrics

bind = "0.0.0.0:8000"
worker_class = "src.app.mcs_uvicorn_worker.McsUvicornWorker"
workers = 1  # See module docstring — not MCS_WORKERS-configurable yet, deliberately.
timeout = int(os.environ.get("MCS_WORKER_TIMEOUT", "120"))
graceful_timeout = 30


def on_starting(server):
    """Runs once in the gunicorn master, before any worker forks — the only
    safe place to clear the Prometheus multiprocess directory (clearing it
    per-worker would race with siblings writing to it). Normally prewarm.py
    already did this; this is a defense-in-depth, harmless-if-redundant
    re-run for anyone invoking gunicorn directly without prewarm.py first."""
    metrics.clear_multiproc_dir()


def child_exit(server, worker):
    """Official prometheus_client multiprocess pattern: remove a dead
    worker's metric files on exit. See src/observability/metrics.py."""
    metrics.mark_worker_dead(worker.pid)


# -- Fail fast if an operator tries to raise workers before the leader gate --
# exists. See module docstring for the exact failure mode this prevents. This
# is not a placeholder for a future MCS_WORKERS variable — MCS_WORKERS does
# not exist yet. It's here so that whenever it IS introduced, this guard is
# already in place rather than being an easy thing to forget to add at the
# same time.
_workers_requested = int(os.environ.get("MCS_WORKERS", "1"))
if _workers_requested > 1:
    print(
        "ERROR: MCS_WORKERS>1 is not yet safe to run. No leader gate exists "
        "for the SIP notifier or the GIS reload watcher (see this file's "
        "module docstring and src/app/lifecycle.py). Every worker would race "
        "to bind the SIP port — the loser logs one INFO line and silently "
        "keeps serving HTTP with no SIP notifier, no error raised — and run "
        "an independent GIS reload watcher. Wire "
        "i3_fe_core.runtime.worker.WorkerContext with a real cross-process "
        "backend (SingleWorkerContext alone does not solve this — see module "
        "docstring) before raising this above 1.",
        file=sys.stderr,
    )
    sys.exit(1)

# -- TLS file-existence validation (mirrors main.py) --------------------------
# Fails fast in the gunicorn master before any worker forks. The actual TLS
# context is built per-worker by McsUvicornWorker (see module docstring
# above) — this block only validates the files it will read exist.
_tls_error = validate_tls_files(build_tls_settings())
if _tls_error is not None:
    print(f"ERROR: {_tls_error}", file=sys.stderr)
    sys.exit(1)
