"""INV-09: expired leases recovered — tested via simulated expiry.

This exercises `recovery.run_one_cycle` directly instead of waiting for the
periodic 10-second scan. Realistic outcome states (retry_scheduled vs.
dead_lettered) are both covered.

The chaos variant (killing an actual worker process) lives in chaos_tests/.
"""

import pytest
from sqlalchemy import text

from app.db.session import SessionFactory
from app.schemas.job import JobSubmitRequest
from app.services import job_service
from app.workers import claim_manager, recovery

pytestmark = pytest.mark.integration


async def _expire_lease(job_id):
    async with SessionFactory() as session:
        await session.execute(
            text("UPDATE jobs SET locked_until = now() - interval '1 minute' WHERE id = :jid"),
            {"jid": job_id},
        )
        await session.commit()


async def test_reaper_moves_expired_lease_to_retry_scheduled(
    tenant_id, queues, test_workers
):
    """First expiry with retries remaining → attempt worker_lost, job retry_scheduled."""
    async with SessionFactory() as session:
        req = JobSubmitRequest(
            queue="test_default",
            task_name="echo",
            payload={},
            retry_policy={"max_attempts": 3, "initial_delay_seconds": 1, "jitter": False},
        )
        response, _ = await job_service.submit_job(session, tenant_id, req)
        job_id = response.job_id

    # Worker A claims
    worker_a = test_workers["worker_a"]
    async with SessionFactory() as session:
        claim = await claim_manager.claim_one(
            session,
            worker_id=worker_a,
            queue_ids=[queues["test_default"]],
        )
    assert claim is not None

    # Simulate worker death: force the lease into the past
    await _expire_lease(job_id)

    # Run one recovery cycle immediately (no 10s wait)
    recovered = await recovery.run_one_cycle([queues["test_default"]])
    assert recovered == 1

    # Verify attempt + job state
    async with SessionFactory() as session:
        attempt_status = await session.scalar(
            text("SELECT status FROM job_attempts WHERE job_id = :jid"),
            {"jid": job_id},
        )
        job_status = await session.scalar(
            text("SELECT status FROM jobs WHERE id = :jid"),
            {"jid": job_id},
        )
        # Job must be unlocked
        locked_until = await session.scalar(
            text("SELECT locked_until FROM jobs WHERE id = :jid"),
            {"jid": job_id},
        )
        audit_count = await session.scalar(
            text("SELECT COUNT(*) FROM audit_logs WHERE resource_id = :jid AND action='worker_lost'"),
            {"jid": job_id},
        )

    assert attempt_status == "worker_lost"
    assert job_status == "retry_scheduled"
    assert locked_until is None
    assert audit_count == 1


async def test_reaper_dead_letters_when_retries_exhausted(
    tenant_id, queues, test_workers
):
    """First expiry with max_attempts=1 → job dead_lettered, DL entry created."""
    async with SessionFactory() as session:
        req = JobSubmitRequest(
            queue="test_default",
            task_name="echo",
            payload={},
            retry_policy={"max_attempts": 1, "initial_delay_seconds": 1, "jitter": False},
        )
        response, _ = await job_service.submit_job(session, tenant_id, req)
        job_id = response.job_id

    worker_a = test_workers["worker_a"]
    async with SessionFactory() as session:
        claim = await claim_manager.claim_one(
            session,
            worker_id=worker_a,
            queue_ids=[queues["test_default"]],
        )
    assert claim is not None

    await _expire_lease(job_id)

    recovered = await recovery.run_one_cycle([queues["test_default"]])
    assert recovered == 1

    async with SessionFactory() as session:
        job_status = await session.scalar(
            text("SELECT status FROM jobs WHERE id = :jid"),
            {"jid": job_id},
        )
        dl_count = await session.scalar(
            text("SELECT COUNT(*) FROM dead_letter_entries WHERE job_id = :jid"),
            {"jid": job_id},
        )
        dl_error_type = await session.scalar(
            text("SELECT final_error_type FROM dead_letter_entries WHERE job_id = :jid"),
            {"jid": job_id},
        )

    assert job_status == "dead_lettered"
    assert dl_count == 1
    assert dl_error_type == "worker_lost"
