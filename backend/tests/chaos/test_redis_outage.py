"""INV-10 chaos: Redis outage does not destroy committed jobs.

Runs from the HOST with only httpx + pytest. No backend dependency imports.

DB state (outbox pending count) is read via `docker compose exec -T postgres
psql -tAc`. Redis is stopped/started via `docker compose stop/start redis`.
"""

import asyncio
import subprocess
import time
from pathlib import Path

import httpx
import pytest

pytestmark = [pytest.mark.integration, pytest.mark.chaos]

API = "http://localhost:8000"
HEADERS = {
    "Content-Type": "application/json",
    "X-API-Key": "dev-api-key-change-me",
}
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


def _psql_scalar(sql: str) -> str:
    """Run a scalar psql query inside the postgres container; return stdout."""
    result = subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres",
         "psql", "-U", "taskforge", "-d", "taskforge", "-tAc", sql],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return result.stdout.strip()


async def _submit(payload: dict) -> str:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{API}/api/v1/jobs",
            headers=HEADERS,
            json={"queue": "default", "task_name": "echo", "payload": payload},
        )
    assert r.status_code == 202, f"submit failed: {r.status_code} {r.text}"
    return r.json()["job_id"]


async def _get_status(job_id: str) -> str:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{API}/api/v1/jobs/{job_id}", headers=HEADERS)
    assert r.status_code == 200, f"get failed: {r.status_code} {r.text}"
    return r.json()["status"]


async def _wait_status(job_id: str, target: str, timeout: float = 15.0) -> str:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = await _get_status(job_id)
        if last == target:
            return last
        await asyncio.sleep(0.3)
    raise AssertionError(f"job {job_id}: expected {target}, last status={last}")


def _outbox_pending() -> int:
    return int(_psql_scalar(
        "SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL"
    ))


async def test_redis_outage_does_not_lose_jobs(redis_control):
    # Baseline: Redis up, job succeeds normally
    baseline_id = await _submit({"stage": "baseline"})
    assert await _wait_status(baseline_id, "succeeded", timeout=10) == "succeeded"

    # Stop Redis
    redis_control.stop()

    # Submit while Redis is down — must still get 202
    chaos_id = await _submit({"stage": "redis-down"})

    # Job must still succeed via polling fallback
    assert await _wait_status(chaos_id, "succeeded", timeout=15) == "succeeded"

    # Outbox backlog: at least 1 row waiting to publish
    assert _outbox_pending() >= 1

    # Restart Redis — relay reconnects and drains
    redis_control.start()

    deadline = time.monotonic() + 15.0
    pending = 1
    while time.monotonic() < deadline:
        pending = _outbox_pending()
        if pending == 0:
            break
        await asyncio.sleep(0.5)
    assert pending == 0, f"outbox backlog did not drain; still {pending} pending"

    # Post-recovery: new job succeeds with normal Redis-driven dispatch
    post_id = await _submit({"stage": "post-recovery"})
    assert await _wait_status(post_id, "succeeded", timeout=10) == "succeeded"
