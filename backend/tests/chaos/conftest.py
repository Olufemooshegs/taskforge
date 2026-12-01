"""Chaos test fixtures.

Chaos tests run from the HOST, not inside the backend container. They use
`docker compose` to stop/start services mid-test, which requires host-side
docker control. From inside the container, docker isn't available and there's
no way to stop the parent process's own dependencies.

Skipped automatically if running inside a container (`/.dockerenv` exists).
"""

import os
import subprocess
import time
from pathlib import Path
from typing import Callable

import pytest

IN_CONTAINER = os.path.exists("/.dockerenv")
REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent


def pytest_collection_modifyitems(config, items):
    """Skip all chaos tests when running inside the backend container."""
    if not IN_CONTAINER:
        return
    skip = pytest.mark.skip(reason="chaos tests require host-side docker control")
    for item in items:
        if "chaos" in item.keywords:
            item.add_marker(skip)


def compose(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Run `docker compose <args>` from the repo root."""
    result = subprocess.run(
        ["docker", "compose", *args],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if check and result.returncode != 0:
        raise RuntimeError(
            f"docker compose {' '.join(args)} failed: "
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )
    return result


def wait_for(
    predicate: Callable[[], bool],
    timeout: float = 15.0,
    interval: float = 0.5,
    label: str = "condition",
) -> None:
    """Poll `predicate` until True or timeout. Raises AssertionError on timeout."""
    deadline = time.monotonic() + timeout
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception as exc:
            last_exc = exc
        time.sleep(interval)
    raise AssertionError(
        f"timeout waiting for {label} after {timeout}s"
        + (f" (last exception: {last_exc})" if last_exc else "")
    )


def wait_service_up(name: str, timeout: float = 20.0) -> None:
    """Wait until `docker compose ps <name>` shows the service running."""

    def is_up() -> bool:
        result = compose("ps", "--format", "{{.State}}", name, check=False)
        return result.stdout.strip().lower().startswith("running")

    wait_for(is_up, timeout=timeout, label=f"service {name} up")


def ensure_service_up(name: str) -> None:
    """Idempotently start a service. Used in fixture teardown after failures."""
    compose("start", name, check=False)
    try:
        wait_service_up(name, timeout=20.0)
    except AssertionError:
        # Best-effort on teardown
        pass


@pytest.fixture
def redis_control():
    """Provides stop() / start() for Redis with automatic teardown."""
    ensure_service_up("redis")

    class Control:
        @staticmethod
        def stop() -> None:
            compose("stop", "redis")

        @staticmethod
        def start() -> None:
            compose("start", "redis")
            wait_service_up("redis")

        @staticmethod
        def is_healthy() -> bool:
            result = compose("ps", "--format", "{{.Health}}", "redis", check=False)
            return "healthy" in result.stdout.lower()

    yield Control()
    ensure_service_up("redis")


@pytest.fixture
def worker_control():
    """Provides kill() / up() for Worker with automatic teardown."""
    ensure_service_up("worker")

    class Control:
        @staticmethod
        def kill() -> None:
            # SIGKILL — no graceful drain, simulates hard crash
            compose("kill", "worker")

        @staticmethod
        def up() -> None:
            # Docker restart policy kicks in automatically; ensure it's up
            wait_service_up("worker", timeout=20.0)

        @staticmethod
        def restart() -> None:
            compose("restart", "worker")
            wait_service_up("worker")

    yield Control()
    ensure_service_up("worker")


@pytest.fixture(scope="session", autouse=True)
def _verify_stack_up():
    """Fail loudly if the stack isn't running before chaos tests begin."""
    if IN_CONTAINER:
        return  # will be skipped anyway
    result = compose("ps", "--format", "{{.Service}}:{{.State}}", check=False)
    if "backend" not in result.stdout:
        pytest.skip(f"full stack not running; start with `docker compose up -d`")
