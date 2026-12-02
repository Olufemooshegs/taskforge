"""Dead-letter replay endpoint: POST /dead-letters/{id}/replay."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.core.errors import InvalidTransitionError, NotFoundError
from app.db.session import SessionFactory
from app.models.dead_letter import DeadLetterEntry
from app.schemas.job import JobSubmitRequest
from app.services import dead_letter_service, job_service

pytestmark = pytest.mark.integration


async def _submit_and_dl(tenant_id, queue_name="test_default"):
    """Submit a job and force it into dead_lettered state + DL entry."""
    async with SessionFactory() as session:
        req = JobSubmitRequest(queue=queue_name, task_name="echo", payload={})
        response, _ = await job_service.submit_job(session, tenant_id, req)
        job_id = response.job_id

    async with SessionFactory() as session:
        await session.execute(
            text(
                "UPDATE jobs SET status='dead_lettered', attempts=3, "
                "last_error='forced' WHERE id = :jid"
            ),
            {"jid": job_id},
        )
        # Insert DL entry
        dl = DeadLetterEntry(
            id=uuid.uuid4(),
            job_id=job_id,
            tenant_id=tenant_id,
            failure_reason="test forced",
            final_error_type="RuntimeError",
        )
        session.add(dl)
        await session.commit()
        dl_id = dl.id

    return job_id, dl_id


async def test_replay_nonexistent_dl_raises(tenant_id, queues):
    fake = uuid.uuid4()
    async with SessionFactory() as session:
        with pytest.raises(NotFoundError):
            await dead_letter_service.replay_dead_letter(
                session, tenant_id, fake
            )


async def test_replay_requeues_job_and_increments_count(tenant_id, queues):
    job_id, dl_id = await _submit_and_dl(tenant_id)

    async with SessionFactory() as session:
        detail = await dead_letter_service.replay_dead_letter(
            session, tenant_id, dl_id
        )

    assert detail.status == "queued"
    assert detail.attempts == 0
    assert detail.id == job_id

    # DL entry: replay_count incremented, resolved_at still NULL
    async with SessionFactory() as session:
        dl = (
            await session.execute(
                text(
                    "SELECT replay_count, resolved_at FROM dead_letter_entries "
                    "WHERE id = :dlid"
                ),
                {"dlid": dl_id},
            )
        ).one()
    assert dl.replay_count == 1
    assert dl.resolved_at is None

    # Audit log written
    async with SessionFactory() as session:
        count = await session.scalar(
            text(
                "SELECT COUNT(*) FROM audit_logs "
                "WHERE resource_id = :dlid AND action='dl_replay'"
            ),
            {"dlid": dl_id},
        )
    assert count == 1

    # Outbox event written
    async with SessionFactory() as session:
        outbox_count = await session.scalar(
            text(
                "SELECT COUNT(*) FROM outbox_events "
                "WHERE tenant_id = :tid AND payload->>'queue_id' = "
                "(SELECT queue_id::text FROM jobs WHERE id = :jid)"
            ),
            {"tid": tenant_id, "jid": job_id},
        )
    assert outbox_count >= 1


async def test_replay_twice_second_fails(tenant_id, queues):
    job_id, dl_id = await _submit_and_dl(tenant_id)

    async with SessionFactory() as session:
        await dead_letter_service.replay_dead_letter(session, tenant_id, dl_id)

    # Job is queued now — replay again should fail
    async with SessionFactory() as session:
        with pytest.raises(InvalidTransitionError):
            await dead_letter_service.replay_dead_letter(
                session, tenant_id, dl_id
            )


async def test_replay_after_manual_retry_fails(tenant_id, queues):
    """If someone manually retried the job first, replay should fail cleanly."""
    job_id, dl_id = await _submit_and_dl(tenant_id)

    # Manual retry first
    async with SessionFactory() as session:
        await job_service.retry_job(session, tenant_id, job_id)

    # Replay now fails (job no longer dead_lettered)
    async with SessionFactory() as session:
        with pytest.raises(InvalidTransitionError):
            await dead_letter_service.replay_dead_letter(
                session, tenant_id, dl_id
            )
