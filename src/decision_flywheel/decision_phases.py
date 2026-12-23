"""One log line at each step of a decision job, so a job that stalls names the step it stalled in.

The worker opens a job's scope (``job``); every step inside it, on the event loop or in a thread that copied
the context, writes ``{"event": "decision_phase", "jobId", "phase", "atMs"}`` with milliseconds since the claim.
Ids and timings only: never item text, payloads or credentials. Outside a job nothing is written, so storage
used by anything else stays quiet.
"""

import faulthandler
import json
import sys
import time
from contextlib import contextmanager
from contextvars import ContextVar

_job = ContextVar("decision_phase_job", default=None)


STALL_SECONDS = (
    120  # A decision normally takes seconds. Past this, every thread's stack is written to the log, and again each interval.
)


@contextmanager
def job(job_id, *, clock=time.monotonic, stall_seconds=STALL_SECONDS):
    """Scope a job. A job still running after ``stall_seconds`` writes the code location of every thread (no values),
    so a stall names the call it is stuck in even when that call never returns and logs nothing itself."""
    token = _job.set((job_id, clock(), clock))
    if stall_seconds:
        faulthandler.dump_traceback_later(stall_seconds, repeat=True, file=sys.__stderr__)
    try:
        yield
    finally:
        if stall_seconds:
            faulthandler.cancel_dump_traceback_later()
        _job.reset(token)


def phase(name, **ids):
    """Log that the current job reached step ``name``. ``ids`` are short identifiers or counts, never content."""
    current = _job.get()
    if current is None:
        return
    job_id, started, clock = current
    print(
        json.dumps(
            {"event": "decision_phase", "jobId": job_id, "phase": name, "atMs": round((clock() - started) * 1000), **ids},
            separators=(",", ":"),
        )
    )
