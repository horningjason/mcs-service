"""Prometheus metrics for the MCS service — operations tooling, not a wire
protocol concern (no spec/.docx changes; this stays out of the MCS algorithm
spec entirely).

Multiprocess plumbing (PROMETHEUS_MULTIPROC_DIR setup, the /metrics ASGI app,
and the gunicorn child_exit hook) lives in i3_fe_core.observability.metrics —
see that module's docstring for the multiprocess-mode mechanics. This module
holds only MCS's metric definitions.
"""

from __future__ import annotations

from dotenv import load_dotenv

load_dotenv()

from i3_fe_core.observability.metrics import (
    clear_multiproc_dir,  # noqa: F401
    ensure_multiproc_dir,
    mark_worker_dead,  # noqa: F401
    metrics_app,  # noqa: F401
)

# Must happen before the prometheus_client import below — see core module docstring.
ensure_multiproc_dir("/tmp/mcs_prometheus_multiproc")

from prometheus_client import Counter, Histogram

# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

http_requests_total = Counter(
    "mcs_http_requests_total",
    "Total HTTP requests handled, by endpoint and status code.",
    ["endpoint", "status"],
)

http_request_duration_seconds = Histogram(
    "mcs_http_request_duration_seconds",
    "HTTP request handling duration in seconds, by endpoint.",
    ["endpoint"],
)

conversion_outcomes_total = Counter(
    "mcs_conversion_outcomes_total",
    "Total MsagToPidfLo outcomes, by HTTP status code (200/307/454/468).",
    ["http_status"],
)

reload_events_total = Counter(
    "mcs_reload_events_total",
    "GIS dataset load/reload events, by trigger and outcome.",
    ["trigger", "outcome"],
)
