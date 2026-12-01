"""INV-08: duplicate dispatch must not cause duplicate ownership.

Two scenarios:
  1. The outbox has two rows for the same job (relay crashed after publish,
     restarted, published again). Workers that wake from both notifications
     must still only get one claim.
  2. Idempotent submission (same idempotency_key, same payload) returns the
     same job and produces exactly one outbox event — no duplicate exists.
"""

import asyncio

import pytest
from sqlalchemy import text

from app.db.session import SessionFactory
from app.schemas.job import JobSubmitRequest
from app.services import job_service
from app.workers import claim_manager

pytestmark = pytest.mark.integration


async def _submit_one(tenant_id, queue_name: str = "test_default"):
    async with SessionFactory() as session:
        req = JobSubmitRequest(queue=queue_name, task_name="echo", payload={"x": 1})
        response, _ = await job_service.submit_job(session, tenant_id, req)
    return response.job_id


async def test_duplicate_outbox_events_do_not_double_claim(
    tenant_id, queues, test_workers
):
    """Two outbox rows for the same job → workers race → one wins, one attempt."""
    job_id = await _submit_one(tenant_id)
    worker_a = test_workers["worker_a"]
    worker_b = test_workers["worker_b"]

    # Baseline: exactly one outbox event exists
    async with SessionFactory() as session:
        baseline = await session.scalar(
            text("SELECT COUNT(*) FROM outbox_events WHERE tenant_id = :tid"),
            {"tid": tenant_id},
        )
    assert baseline == 1

    # Simulate the crash-before-ack scenario: insert a duplicate outbox event
    # pointing to the same queue. The relay will publish both, waking the claim
    # loop twice — but claim_one must still return the job only once.
    async with SessionFactory() as session:
        await session.execute(
            text("""
                INSERT INTO outbox_events (id, tenant_id, event_type, payload)
                SELECT gen_random_uuid(), tenant_id, event_type, payload
                FROM outbox_events
                WHERE tenant_id = :tid
                LIMIT 1
            """),
            {"tid": tenant_id},
        )
        await session.commit()

    # Now the invariant: two workers race → exactly one claim
    async def _claim(worker_id):
        async with SessionFactory() as session:
            return await claim_manager.claim_one(
                session,
                worker_id=worker_id,
                queue_ids=[queues["test_default"]],
            )

    claim_a, claim_b = await asyncio.gather(_claim(worker_a), _claim(worker_b))
    claimed = [c for c in (claim_a, claim_b) if c is not None]

    assert len(claimed) == 1
    assert claimed[0].job_id == job_id

    # Exactly one attempt row — no double execution
    async with SessionFactory() as session:
        attempts = await session.scalar(
            text("SELECT COUNT(*) FROM job_attempts WHERE job_id = :jid"),
            {"jid": job_id},
        )
    assert attempts == 1


async def test_idempotent_submit_produces_one_outbox_event(tenant_id, queues):
    """Same idempotency key + same payload → one job, one outbox event."""
    async with SessionFactory() as session:
        req = JobSubmitRequest(
            queue="test_default",
            task_name="echo",
            payload={"k": "v"},
            idempotency_key="test-outbox-dedup-key",
        )
        r1, replay1 = await job_service.submit_job(session, tenant_id, req)

    async with SessionFactory() as session:
        r2, replay2 = await job_service.submit_job(session, tenant_id, req)

    # Same job returned both times
    assert r1.job_id == r2.job_id
    assert replay1 is False
    assert replay2 is True

    # Exactly one job and one outbox event — the replay did not duplicate either
    async with SessionFactory() as session:
        jobs = await session.scalar(
            text("SELECT COUNT(*) FROM jobs WHERE tenant_id = :tid"),
            {"tid": tenant_id},
        )
        outbox = await session.scalar(
            text("SELECT COUNT(*) FROM outbox_events WHERE tenant_id = :tid"),
            {"tid": tenant_id},
        )
    assert jobs == 1
    assert outbox == 1
