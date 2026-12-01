"""Prometheus metrics for TaskForge.

Label cardinality discipline:
  - queue: bounded (configured queues)
  - task_name: bounded (registered handlers)
  - status: bounded enum
  - error_type: bounded (exception class names)

We deliberately never use job_id, worker_id, or attempt_id as label
values — those are unbounded and would blow up Prometheus storage.
"""

from prometheus_client import Counter, Gauge, Histogram, REGISTRY

# Submission counters --------------------------------------------------

jobs_submitted = Counter(
    "taskforge_jobs_submitted_total",
    "Total jobs submitted",
    ["queue", "task_name"],
)

# Outcome counters -----------------------------------------------------

jobs_succeeded = Counter(
    "taskforge_jobs_succeeded_total",
    "Total jobs that completed successfully",
    ["queue", "task_name"],
)

jobs_failed = Counter(
    "taskforge_jobs_failed_total",
    "Total job attempts that failed (before deciding retry vs DL)",
    ["queue", "task_name", "error_type"],
)

jobs_retried = Counter(
    "taskforge_jobs_retried_total",
    "Total jobs scheduled for retry",
    ["queue", "task_name"],
)

jobs_dead_lettered = Counter(
    "taskforge_jobs_dead_lettered_total",
    "Total jobs moved to the dead-letter queue",
    ["queue", "task_name", "error_type"],
)

# Timing histograms ----------------------------------------------------
# Bucket choices: fast handlers are <1s; slow are 10s-5min; stuck are >5min.
# Covers the 4 orders of magnitude a job engine actually sees.

_QUEUE_WAIT_BUCKETS = (0.05, 0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0)
_EXEC_BUCKETS = (0.01, 0.05, 0.1, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 300.0)

job_queue_wait_seconds = Histogram(
    "taskforge_job_queue_wait_seconds",
    "Time from scheduled_at (or submission time) to claim by a worker",
    ["queue", "priority"],
    buckets=_QUEUE_WAIT_BUCKETS,
)

job_execution_seconds = Histogram(
    "taskforge_job_execution_seconds",
    "Time spent executing a handler, from claim to ack",
    ["queue", "status"],
    buckets=_EXEC_BUCKETS,
)

# Gauges (populated by /metrics scrapes via callback) -----------------

queue_depth = Gauge(
    "taskforge_queue_depth",
    "Jobs in each queue per status",
    ["queue", "status"],
)

workers_live = Gauge(
    "taskforge_workers_live",
    "Workers with a heartbeat in the last 60 seconds",
)

outbox_pending = Gauge(
    "taskforge_outbox_pending",
    "Outbox events waiting to be published to Redis",
)


def _clear_labelled(gauge: Gauge, label_name: str) -> None:
    """Remove all existing label values for a gauge before refresh.

    Prevents ghost labels from queues that were deleted after a job was
    submitted under them.
    """
    for metric in list(gauge._metrics.values()):
        try:
            metric.remove(*[list(metric._labelvalues)])
        except Exception:
            pass


async def refresh_gauges(session) -> None:
    """Refresh all gauge metrics from the database. Called on /metrics scrape."""
    from sqlalchemy import text

    # Worker liveness
    live = await session.scalar(
        text(
            "SELECT COUNT(*) FROM workers "
            "WHERE status = 'active' AND last_heartbeat_at > now() - interval '60 seconds'"
        )
    )
    workers_live.set(live or 0)

    # Outbox backlog
    pending = await session.scalar(
        text("SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL")
    )
    outbox_pending.set(pending or 0)

    # Queue depth per status — single query, group by both columns
    rows = (
        await session.execute(
            text(
                """
                SELECT q.name, j.status, COUNT(j.id)
                FROM queues q
                LEFT JOIN jobs j ON j.queue_id = q.id
                  AND j.status IN ('queued', 'running', 'retry_scheduled', 'scheduled')
                GROUP BY q.name, j.status
                """
            )
        )
    ).all()

    # Reset the gauge to drop stale labels, then repopulate
    _clear_labelled(queue_depth, "queue")
    for queue_name, status, count in rows:
        if status is not None:
            queue_depth.labels(queue=queue_name, status=status).set(count)
