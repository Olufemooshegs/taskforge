"""Structured log correlation via contextvars.

Sets `job_id`, `attempt_id`, and `worker_id` on every log record emitted
from within a claimed job's execution context. The log formatter injects
them as a prefix so handler-emitted logs can be traced back to the exact
job attempt that produced them.

Why contextvars (not thread locals):
  - asyncio.create_task() copies the current context into each child
    task. Two jobs running concurrently in the same event loop have
    isolated contexts, even though they share threads.
  - contextvars are the standard-library-blessed mechanism for exactly
    this — "what job am I processing" as ambient state.

Log line before this module:
  2026-12-01 21:08:43,451 INFO [taskforge.worker] claimed job=...
  2026-12-01 21:08:43,455 INFO [taskforge.worker] job ... succeeded
  (no way to correlate a handler log to a specific job)

Log line after:
  ... [job=0ba64eaa a=f8b8996a w=bc0ed0c8] claimed job=...
  ... [job=0ba64eaa a=f8b8996a w=bc0ed0c8] handler started
  ... [job=0ba64eaa a=f8b8996a w=bc0ed0c8] handler finished
  ... [job=0ba64eaa a=f8b8996a w=bc0ed0c8] job ... succeeded
  (every line during a job's lifetime carries the correlation triple)
"""

import contextvars
import logging
import os
import sys

_job_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "job_id", default=None
)
_attempt_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "attempt_id", default=None
)
_worker_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "worker_id", default=None
)


def bind_worker_context(*, worker_id: str) -> None:
    """Set the worker_id for the process lifetime. Called once at startup."""
    _worker_id_var.set(worker_id)


def bind_job_context(*, job_id: str, attempt_id: str) -> None:
    """Set the job_id + attempt_id for the current task's execution scope."""
    _job_id_var.set(job_id)
    _attempt_id_var.set(attempt_id)


def clear_job_context() -> None:
    """Clear the job_id + attempt_id. Called in the task's finally block."""
    _job_id_var.set(None)
    _attempt_id_var.set(None)


def _short(value: str | None) -> str:
    """First 8 chars of a UUID, or '-' if unset. Keeps log lines readable."""
    return value[:8] if value else "-"


class ContextFilter(logging.Filter):
    """Injects context fields into every log record.

    Every log line gets `.job_id`, `.attempt_id`, `.worker_id` attributes,
    each set to a short UUID or '-'. The formatter reads them from the
    format string. Filter always returns True — it only adds fields.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        record.job_id = _short(_job_id_var.get())
        record.attempt_id = _short(_attempt_id_var.get())
        record.worker_id = _short(_worker_id_var.get())
        return True


LOG_FORMAT = (
    "%(asctime)s %(levelname)s [%(name)s] "
    "[job=%(job_id)s a=%(attempt_id)s w=%(worker_id)s] "
    "%(message)s"
)


def setup_worker_logging() -> None:
    """Configure the root logger for the worker process.

    Uses a StreamHandler to stdout (Docker-friendly), with a formatter
    that includes the context triple on every line. Called once from
    _main() before any application code runs.
    """
    root = logging.getLogger()
    root.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())

    # Remove existing handlers (uvicorn or prior basicConfig) so our
    # formatter is the single source of log output
    for handler in list(root.handlers):
        root.removeHandler(handler)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handler.addFilter(ContextFilter())
    root.addHandler(handler)
