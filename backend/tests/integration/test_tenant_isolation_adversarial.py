"""INV-12 adversarial: tenant scoping holds under non-obvious attack shapes.

Complements test_tenant_isolation.py (which covers the direct read paths).
These target cases where isolation could accidentally be lost:

  1. Two tenants with identically-named queues must not collide.
  2. Cross-tenant submit to another tenant's queue must fail (not silently
     write to the other tenant's queue).
"""

import pytest
from sqlalchemy import text

from app.core.errors import QueueNotFoundError
from app.db.session import SessionFactory
from app.models.queue import Queue
from app.schemas.job import JobSubmitRequest
from app.services import job_service

pytestmark = pytest.mark.integration


async def test_same_queue_name_across_tenants_isolated(
    tenant_id, second_tenant_id
):
    """Queue names are unique per-tenant, not globally.

    Both tenants create a queue named "shared". Jobs submitted by tenant A to
    "shared" belong to tenant A's queue ID; jobs from tenant B belong to
    tenant B's queue ID. Names are the same; rows are distinct.
    """
    async with SessionFactory() as session:
        q_a = Queue(tenant_id=tenant_id, name="shared", max_concurrency=10, is_active=True)
        q_b = Queue(tenant_id=second_tenant_id, name="shared", max_concurrency=10, is_active=True)
        session.add_all([q_a, q_b])
        await session.commit()
        queue_a_id = q_a.id
        queue_b_id = q_b.id

    assert queue_a_id != queue_b_id

    # Tenant A submits to its own "shared"
    async with SessionFactory() as session:
        resp_a, _ = await job_service.submit_job(
            session, tenant_id,
            JobSubmitRequest(queue="shared", task_name="echo", payload={"from": "A"}),
        )

    # Tenant B submits to its own "shared"
    async with SessionFactory() as session:
        resp_b, _ = await job_service.submit_job(
            session, second_tenant_id,
            JobSubmitRequest(queue="shared", task_name="echo", payload={"from": "B"}),
        )

    # Each job correctly lives in its tenant's queue
    async with SessionFactory() as session:
        row_a = (await session.execute(
            text("SELECT tenant_id, queue_id FROM jobs WHERE id = :jid"),
            {"jid": resp_a.job_id},
        )).one()
        row_b = (await session.execute(
            text("SELECT tenant_id, queue_id FROM jobs WHERE id = :jid"),
            {"jid": resp_b.job_id},
        )).one()

    assert str(row_a.tenant_id) == str(tenant_id)
    assert str(row_a.queue_id) == str(queue_a_id)
    assert str(row_b.tenant_id) == str(second_tenant_id)
    assert str(row_b.queue_id) == str(queue_b_id)


async def test_tenant_cannot_submit_to_other_tenants_queue(
    tenant_id, second_tenant_id, queues
):
    """Submitting to a queue that only exists for another tenant must fail.

    "test_default" is created for tenant_id only (the `queues` fixture). If
    tenant B submits to "test_default", resolution must fail with
    QueueNotFoundError — not silently create a job under tenant A.
    """
    async with SessionFactory() as session:
        with pytest.raises(QueueNotFoundError):
            await job_service.submit_job(
                session,
                second_tenant_id,
                JobSubmitRequest(
                    queue="test_default", task_name="echo", payload={}
                ),
            )

    # Critical: no job was written, even though tenant A's queue exists
    async with SessionFactory() as session:
        count = await session.scalar(
            text("SELECT COUNT(*) FROM jobs WHERE tenant_id = :tid"),
            {"tid": second_tenant_id},
        )
    assert count == 0
