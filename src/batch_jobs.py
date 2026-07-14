"""
In-memory job registry for asynchronous batch processing with real
per-record progress reporting, used by the web upload page (src/web/index.html).

Not part of any i3/NENA-normative interface, and not a replacement for
POST /MsagToPidfLoBatch (src/batch.py's process_batch), which remains the
synchronous, spec-external extension documented in README.md for scripted
callers such as submit_batch.py. This module exists purely so the browser
can poll real progress instead of guessing.

Jobs live only in process memory — a restart drops all in-flight and
completed jobs, and nothing here is written to disk. That is an acceptable
trade for a single-operator, single-process dev/ops tool; do not treat job
state as durable.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable

from fastapi import UploadFile

from src.batch import build_batch_zip

log = logging.getLogger(__name__)

# Completed/errored jobs older than this are pruned on the next submission,
# so a long-running server doesn't accumulate result ZIP bytes in memory
# forever from clients that never called the download endpoint.
_JOB_TTL_SECONDS = 30 * 60


class BatchCancelled(Exception):
    """Raised from within the on_progress callback to unwind build_batch_zip
    early when a job's cancellation has been requested."""


@dataclass
class BatchJob:
    id: str
    total: int
    processed: int = 0
    success: int = 0
    failed: int = 0
    status: str = "running"          # running | done | error | cancelled
    error: str | None = None
    result: bytes | None = None
    cancel_requested: bool = False
    created: float = field(default_factory=time.time)


_jobs: dict[str, BatchJob] = {}
_lock = threading.Lock()


def _prune_old_jobs() -> None:
    cutoff = time.time() - _JOB_TTL_SECONDS
    with _lock:
        stale = [jid for jid, job in _jobs.items() if job.status != "running" and job.created < cutoff]
        for jid in stale:
            del _jobs[jid]


def _count_insert_records(raw: bytes) -> int:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    return sum(1 for line in text.splitlines() if line and line[0] == "I")


def _run_job(job_id: str, raw: bytes, converter: Callable[..., tuple[int, dict]]) -> None:
    """Runs on a worker thread (via asyncio.to_thread) so the event loop
    stays free to serve status polls while a batch is processing."""

    def on_progress(processed: int, _total: int, record_status: int) -> None:
        with _lock:
            job = _jobs.get(job_id)
            if job is None:
                raise BatchCancelled()
            job.processed = processed
            if record_status == 200:
                job.success += 1
            else:
                job.failed += 1
            if job.cancel_requested:
                raise BatchCancelled()

    try:
        zip_bytes = build_batch_zip(raw, converter, on_progress=on_progress)
        with _lock:
            job = _jobs.get(job_id)
            if job is not None:
                job.result = zip_bytes
                job.processed = job.total
                job.status = "done"
    except BatchCancelled:
        with _lock:
            job = _jobs.get(job_id)
            if job is not None:
                job.status = "cancelled"
    except Exception as exc:
        log.exception("Batch job %s failed", job_id)
        with _lock:
            job = _jobs.get(job_id)
            if job is not None:
                job.status = "error"
                job.error = str(exc)


async def submit_job(file: UploadFile, converter: Callable[..., tuple[int, dict]]) -> BatchJob:
    filename = file.filename or ""
    if not filename.lower().endswith(".dat"):
        raise ValueError("Only .dat files are accepted by this endpoint.")

    raw = await file.read()
    total = _count_insert_records(raw)

    _prune_old_jobs()

    job = BatchJob(id=uuid.uuid4().hex, total=total)
    with _lock:
        _jobs[job.id] = job

    asyncio.create_task(asyncio.to_thread(_run_job, job.id, raw, converter))

    return job


def get_job(job_id: str) -> BatchJob | None:
    with _lock:
        return _jobs.get(job_id)


def cancel_job(job_id: str) -> BatchJob | None:
    """Requests cancellation of a running job. Cooperative — the worker
    thread notices on the next record's on_progress call, so a job stops
    within roughly one record's processing time rather than instantly."""
    with _lock:
        job = _jobs.get(job_id)
        if job is not None and job.status == "running":
            job.cancel_requested = True
        return job
