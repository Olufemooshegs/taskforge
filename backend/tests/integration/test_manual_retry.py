"""Manual retry endpoint: POST /jobs/{id}/retry.

Only 'failed' and 'dead_lettered' jobs are retryable. Everything else
(queued, running, succeeded, cancelled) gets InvalidTransitionError.
"""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text

from app.core.errors import InvalidTransitionError, JobNotFoundError
from app.db.session import SessionFactory
from app.schemas.job import JobSubmitRequest
from app.services import job_service

pytestmark = pytest.mark.integration


async def _submit(tenant_id, queue_name="test_default"):
    async with SessionFactory() as session:
        req = JobSubmitRequest(queue=queue_name, task_name="echo", payload={})
        response, _ = await job_service.submit_job(session, tenant_id, req)
    return response.job_id


async def _set_status(job_id, status: str):
    async with SessionFactory() as session:
        await session.execute(
            text("UPDATE jobs SET status = :status WHERE id = :jid"),
            {"status": status, "jid": job_id},
        )
        await session.commit()


async def test_retry_queued_job_rejected(tenant_id, queues):
    job_id = await _submit(tenant_id)
    async with SessionFactory() as session:
        with pytest.raises(InvalidTransitionError):
            await job_service.retry_job(session, tenant_id, job_id)


async def test_retry_succeeded_job_rejected(tenant_id, queues):
    job_id = await _submit(tenant_id)
    await _set_status(job_id, "succeeded")
    async with SessionFactory() as session:
        with pytest.raises(InvalidTransitionError):
            await job_service.retry_job(session, tenant_id, job_id)


async def test_retry_failed_job_resets_attempts_and_requeues(tenant_id, queues):
    job_id = await _submit(tenant_id)
    # Simulate the failed state (currently unreachable via normal flow)
    async with SessionFactory() as session:
        await session.execute(
            text(
                "UPDATE jobs SET status='failed', attempts=5, "
                "last_error='test failure' WHERE id = :jid"
            ),
            {"jid": job_id},
        )
        await session.commit()

    async with SessionFactory() as session:
        detail = await job_service.retry_job(session, tenant_id, job_id)

    assert detail.status == "queued"
    assert detail.attempts == 0
    assert detail.last_error is None
    assert detail.completed_at is None

    # Audit log written
    async with SessionFactory() as session:
        count = await session.scalar(
            text(
                "SELECT COUNT(*) FROM audit_logs "
                "WHERE resource_id = :jid AND action='manual_retry'"
            ),
            {"jid": job_id},
        )
    assert count == 1

    # Outbox event written (worker will pick it up)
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


async def test_retry_dead_lettered_job(tenant_id, queues):
    job_id = await _submit(tenant_id)
    await _set_status(job_id, "dead_lettered")

    async with SessionFactory() as session:
        detail = await job_service.retry_job(session, tenant_id, job_id)
    assert detail.status == "queued"
    assert detail.attempts == 0


async def test_retry_preserves_attempt_history(tenant_id, queues, test_workers):
    """Attempts reset to 0 but job_attempts rows remain (audit trail)."""
    from app.workers import claim_manager

    job_id = await _submit(tenant_id)
    worker = test_workers["worker_a"]
    async with SessionFactory() as session:
        claim = await claim_manager.claim_one(
            session,
            worker_id=worker,
            queue_ids=[queues["test_default"]],
        )
    assert claim is not None

    # Force to failed
    async with SessionFactory() as session:
        await session.execute(
            text("UPDATE jobs SET status='failed' WHERE id = :jid"),
            {"jid": job_id},
        )
        await session.commit()

    # Count attempts before
    async with SessionFactory() as session:
        before = await session.scalar(
            text("SELECT COUNT(*) FROM job_attempts WHERE job_id = :jid"),
            {"jid": job_id},
        )

    # Retry
    async with SessionFactory() as session:
        await job_service.retry_job(session, tenant_id, job_id)

    # Attempts unchanged (history preserved)
    async with SessionFactory() as session:
        after = await session.scalar(
            text("SELECT COUNT(*) FROM job_attempts WHERE job_id = :jid"),
            {"jid": job_id},
        )
    assert after == before
