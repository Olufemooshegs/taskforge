from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.schemas.job import JobDetail

from uuid import UUID, uuid4

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import InvalidTransitionError, NotFoundError
from app.domain.enums import JobStatus
from app.models.dead_letter import DeadLetterEntry
from app.models.audit_log import AuditLog
from app.models.job import Job
from app.models.job import Job
from app.repositories.job_repository import decode_cursor, encode_cursor
from app.schemas.dead_letter import (
    DeadLetterDetail,
    DeadLetterListResponse,
    DeadLetterSummary,
)


async def list_dead_letters(
    session: AsyncSession,
    tenant_id: UUID,
    *,
    cursor_str: str | None = None,
    limit: int = 50,
) -> DeadLetterListResponse:
    stmt = select(DeadLetterEntry).where(DeadLetterEntry.tenant_id == tenant_id)
    if cursor_str:
        c_ts, c_id = decode_cursor(cursor_str)
        stmt = stmt.where(
            or_(
                DeadLetterEntry.dead_lettered_at < c_ts,
                and_(
                    DeadLetterEntry.dead_lettered_at == c_ts,
                    DeadLetterEntry.id < c_id,
                ),
            )
        )
    stmt = stmt.order_by(
        DeadLetterEntry.dead_lettered_at.desc(), DeadLetterEntry.id.desc()
    ).limit(limit + 1)

    rows = list((await session.execute(stmt)).scalars().all())
    next_cursor = None
    if len(rows) > limit:
        last = rows[limit - 1]
        next_cursor = encode_cursor(last.dead_lettered_at, last.id)
        rows = rows[:limit]

    return DeadLetterListResponse(
        items=[DeadLetterSummary.model_validate(r) for r in rows],
        next_cursor=next_cursor,
    )


async def get_dead_letter(
    session: AsyncSession, tenant_id: UUID, dl_id: UUID
) -> DeadLetterDetail:
    row = (
        await session.execute(
            select(DeadLetterEntry, Job)
            .join(Job, Job.id == DeadLetterEntry.job_id)
            .where(
                DeadLetterEntry.tenant_id == tenant_id,
                DeadLetterEntry.id == dl_id,
            )
        )
    ).one_or_none()
    if row is None:
        raise NotFoundError(f"Dead letter {dl_id} not found")
    dl, job = row
    return DeadLetterDetail(
        id=dl.id,
        job_id=dl.job_id,
        failure_reason=dl.failure_reason,
        final_error_type=dl.final_error_type,
        dead_lettered_at=dl.dead_lettered_at,
        replay_count=dl.replay_count,
        resolved_at=dl.resolved_at,
        job={
            "id": str(job.id),
            "task_name": job.task_name,
            "payload": job.payload,
            "attempts": job.attempts,
            "max_attempts": job.max_attempts,
            "last_error": job.last_error,
            "created_at": job.created_at.isoformat(),
        },
    )

async def replay_dead_letter(
    session: AsyncSession, tenant_id: UUID, dl_id: UUID
) -> "JobDetail":
    """Replay a dead-lettered job: DL entry → job requeued with fresh attempts.

    Semantics:
      - DL entry's replay_count incremented (preserves audit trail)
      - job's attempts reset to 0 (fresh max_attempts budget for the replay)
      - job_attempts history preserved
      - outbox event written so the worker picks it up
      - audit log entry with actor='api-admin'

    The DL entry stays visible in the list after replay — replay_count
    shows how many times it's been manually retried. If the replayed job
    dead-letters again, the existing entry is preserved (UNIQUE on job_id
    with ON CONFLICT DO NOTHING on reaper insert), so the history stays
    intact.
    """
    from datetime import UTC, datetime

    from sqlalchemy import select

    from app.repositories import outbox_repository
    from app.repositories import queue_repository
    from app.services.job_service import _job_to_detail

    dl = (
        await session.execute(
            select(DeadLetterEntry)
            .where(
                DeadLetterEntry.tenant_id == tenant_id,
                DeadLetterEntry.id == dl_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if dl is None:
        raise NotFoundError(f"Dead letter {dl_id} not found")

    job = (
        await session.execute(
            select(Job)
            .where(Job.id == dl.job_id, Job.tenant_id == tenant_id)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if job is None:
        raise NotFoundError(
            f"Job {dl.job_id} for dead letter {dl_id} not found (inconsistent state)"
        )

    if job.status != JobStatus.DEAD_LETTERED.value:
        raise InvalidTransitionError(
            f"Cannot replay: job {job.id} is in status '{job.status}', "
            f"expected '{JobStatus.DEAD_LETTERED.value}'"
        )

    now = datetime.now(UTC)
    job.status = JobStatus.QUEUED.value
    job.attempts = 0
    job.completed_at = None
    job.last_error = None
    job.scheduled_at = now
    job.updated_at = now
    job.locked_by = None
    job.lease_token = None
    job.locked_until = None

    dl.replay_count = (dl.replay_count or 0) + 1

    event_id = uuid4()
    await outbox_repository.create(
        session,
        event_id=event_id,
        tenant_id=tenant_id,
        event_type="job.available",
        payload={
            "event_id": str(event_id),
            "event_type": "job.available",
            "tenant_id": str(tenant_id),
            "queue_id": str(job.queue_id),
            "created_at": now.isoformat(),
        },
    )

    session.add(
        AuditLog(
            id=uuid4(),
            tenant_id=tenant_id,
            actor="api-admin",
            action="dl_replay",
            resource_type="dead_letter",
            resource_id=dl_id,
            extra_data={
                "job_id": str(job.id),
                "replay_count": dl.replay_count,
            },
        )
    )

    await session.commit()

    q = await queue_repository.get_by_id(session, tenant_id, job.queue_id)
    queue_name = q.name if q else "unknown"

    from app.repositories import job_repository
    attempts = await job_repository.get_attempts(session, job.id)
    return _job_to_detail(job, queue_name, attempts)
