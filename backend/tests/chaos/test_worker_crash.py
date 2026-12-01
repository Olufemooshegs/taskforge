"""INV-09 chaos: worker crashes mid-execution is recovered by the reaper.

Uses the `crash_self` handler, which calls os._exit(1) after a short sleep.
That's a realistic crash (non-zero exit code) — the Docker `restart:
on-failure:5` policy kicks in and brings the worker back automatically.

External `docker kill` (SIGKILL) is treated by Docker as a manual stop and
does NOT trigger restart policy — testing that path would prove less about
self-healing, so we test the process-crash path instead.

Flow:
  1. Submit `crash_self` (2s sleep, then os._exit(1))
  2. Wait for job to reach `running` (worker claimed it)
  3. Wait ~4s for crash + docker auto-restart cycle
  4. Force-expire the lease (skip 60s natural wait)
  5. Reaper (now running in the restarted worker) marks attempt `worker_lost`
  6. With max_attempts=1, job → dead_lettered
  7. Verify attempt history shows the worker_lost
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


def _psql_exec(sql: str) -> None:
    subprocess.run(
        ["docker", "compose", "exec", "-T", "postgres",
         "psql", "-U", "taskforge", "-d", "taskforge", "-c", sql],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )


async def _submit(task_name: str, payload: dict) -> str:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.post(
            f"{API}/api/v1/jobs",
            headers=HEADERS,
            json={
                "queue": "default",
                "task_name": task_name,
                "payload": payload,
                "retry_policy": {
                    "max_attempts": 1,   # single attempt → crash → DL
                    "initial_delay_seconds": 1,
                    "max_delay_seconds": 2,
                    "jitter": False,
                },
            },
        )
    assert r.status_code == 202, f"submit failed: {r.status_code} {r.text}"
    return r.json()["job_id"]


async def _get_job(job_id: str) -> dict:
    async with httpx.AsyncClient(timeout=10.0) as client:
        r = await client.get(f"{API}/api/v1/jobs/{job_id}", headers=HEADERS)
    assert r.status_code == 200, f"get failed: {r.status_code} {r.text}"
    return r.json()


def _attempt_statuses(job: dict) -> list[str]:
    return [a["status"] for a in job.get("attempt_records", [])]


def _force_expire_lease(job_id: str) -> None:
    _psql_exec(
        f"UPDATE jobs SET locked_until = now() - interval '1 minute' "
        f"WHERE id = '{job_id}'"
    )


async def _wait(predicate, timeout: float, label: str) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.5)
    return False


async def test_worker_crashes_mid_execution_is_recovered(worker_control):
    # 1. Submit a job that crashes the worker from inside
    job_id = await _submit("crash_self", {"seconds": 2, "chaos": "worker-crash"})

    # 2. Wait for the worker to claim it
    async def is_running() -> bool:
        return (await _get_job(job_id))["status"] == "running"

    assert await _wait(is_running, timeout=15, label="job running"), (
        f"job {job_id} never reached 'running'"
    )

    # 3. Wait for the crash (2s handler sleep) + docker auto-restart (~2s)
    await asyncio.sleep(4)

    # 4. Force-expire the lease (skip the 60s natural wait)
    _force_expire_lease(job_id)

    # 5. Reaper in the restarted worker marks the attempt worker_lost
    async def has_worker_lost() -> bool:
        return "worker_lost" in _attempt_statuses(await _get_job(job_id))

    recovered = await _wait(has_worker_lost, timeout=25, label="worker_lost attempt")
    attempts_now = _attempt_statuses(await _get_job(job_id))
    assert recovered, f"reaper never marked worker_lost; attempts: {attempts_now}"

    # 6. Job reaches a terminal state (with max_attempts=1, it's dead_lettered)
    async def terminal() -> bool:
        return (await _get_job(job_id))["status"] in ("succeeded", "dead_lettered")

    finished = await _wait(terminal, timeout=25, label="terminal state")
    final = await _get_job(job_id)
    assert finished, f"job stuck in {final['status']} after reaper recovery"
    assert final["status"] == "dead_lettered", (
        f"crash_self always fails, so with max_attempts=1 expected "
        f"dead_lettered, got {final['status']}"
    )

    # 7. Attempt history intact
    statuses = _attempt_statuses(final)
    assert "worker_lost" in statuses, f"no worker_lost in {statuses}"
