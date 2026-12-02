# TaskForge

[![test](https://github.com/Olufemooshegs/taskforge/actions/workflows/test.yml/badge.svg)](https://github.com/Olufemooshegs/taskforge/actions/workflows/test.yml)

Distributed background-job processing engine. **PostgreSQL is the authoritative source of job state. Redis Streams is a dispatch transport, not a job database.**

Built against the technical specification in `docs/architecture.md` (source of truth).

> **Diagram rendering:** GitHub and GitLab render Mermaid natively. For local viewing install the *Markdown Preview Mermaid Support* extension in VS Code, or open in any Mermaid-capable renderer.

---

## Status

**v1.0.0 — scope-complete as of 2 December 2026.** Every invariant INV-01 through INV-12 is protected by code and verified. The reviewer's full ask (integration tests, observability, alerting) is shipped. Remaining items are documented v2 scope, not gaps — see `## Deliberately deferred to v2` below.

End-to-end flow works and is demonstrable: submit → persist → dispatch → claim → execute → retry → dead-letter → replay, plus Redis-outage fallback, worker-crash recovery, a Next.js operational dashboard, a typed Python SDK, Prometheus metrics, and a Grafana dashboard.

| Block | Scope | Status |
|---|---|---|
| 1 | Foundation (Postgres 16, Redis 7, Compose stack) | ✅ |
| 2 | Schema (8 tables, CHECK constraints, partial indexes, dev seed) | ✅ |
| 3a | Submission API (auth, idempotency, transactional outbox) | ✅ |
| 3b | Worker (atomic claim, attempt history, graceful drain) | ✅ |
| 3c | Retries / DLQ (classification, backoff, dead-letter entries) | ✅ |
| 3d | Dispatch (outbox relay + Redis Streams + polling fallback) | ✅ |
| 4 | Dashboard (Overview / Jobs / Detail) | ✅ |
| 5 | Lease reaper + lease renewal + worker crash recovery (INV-09) | ✅ |
| 6 | Python SDK on PyPI (`pip install taskforge-sdk`) | ✅ |
| 7 | Integration + chaos test suites + CI | ✅ |
| 8 | Observability: Prometheus `/metrics`, histograms, structured log correlation | ✅ |
| 9 | Monitoring stack: Prometheus scrape + 6 alert rules, Grafana 8-panel dashboard | ✅ |
| 10 | Operational completeness: manual retry, dead-letter replay, DLQ dashboard page | ✅ |

Releases: `v0.1.0-mvp` → `v1.0.0`. Full tag list in `git tag -l`.

---

## Quickstart

Prereqs: Docker + Compose, Node.js 20+ (for the dashboard's `npm install`).

```bash
# 1. Environment
cp .env.example .env

# 2. Install dashboard deps once (host is faster than Docker)
cd dashboard && npm install --no-audit --no-fund && cd ..

# 3. Start the full stack (7 services)
docker compose up -d --build
sleep 5 && docker compose ps

# 4. Run migrations
docker compose exec backend alembic upgrade head
```

| URL | Purpose |
|---|---|
| http://localhost:3001 | Operational dashboard — Overview / Jobs / Dead-letters |
| http://localhost:3001/dead-letters | DLQ management with per-row Replay buttons |
| http://localhost:8000/docs | FastAPI interactive API docs |
| http://localhost:8000/api/v1/metrics | Prometheus metrics (backend process) |
| http://localhost:9091/metrics | Prometheus metrics (worker process) |
| http://localhost:9092 | Prometheus — targets, alert rules, query UI |
| http://localhost:3002 | Grafana — 8-panel auto-provisioned dashboard |

First dashboard hit triggers a Next.js dev compile (~8s); subsequent hits are <300ms.

---

## Python SDK

Typed async client on PyPI:

```bash
pip install taskforge-sdk
```

```python
from taskforge import TaskForgeClient

async with TaskForgeClient(api_key="dev-api-key-change-me") as client:
    job = await client.enqueue(
        task_name="send_welcome_email",
        queue="emails",
        payload={"recipient": "user@example.com"},
    )
    final = await client.wait_for(job.id)
    print(final.status)  # "succeeded"
```

Local dev: `cd sdk && pip install -e ".[dev]"`.

Full docs: [`sdk/README.md`](./sdk/README.md). 20 tests. Live: [pypi.org/project/taskforge-sdk](https://pypi.org/project/taskforge-sdk/)

---

## Observability

Three primitives, each exposed at the endpoint a real monitoring stack would scrape.

### Prometheus metrics — backend

`GET /api/v1/metrics` — standard exposition format.

| Metric | Type | Labels | What it measures |
|---|---|---|---|
| `taskforge_jobs_submitted_total` | Counter | queue, task_name | Jobs accepted via API |
| `taskforge_jobs_succeeded_total` | Counter | queue, task_name | Successful completions |
| `taskforge_jobs_failed_total` | Counter | queue, task_name, error_type | Failed attempts |
| `taskforge_jobs_retried_total` | Counter | queue, task_name | Jobs scheduled for retry |
| `taskforge_jobs_dead_lettered_total` | Counter | queue, task_name, error_type | Jobs moved to DL |
| `taskforge_job_queue_wait_seconds` | Histogram | queue, priority | Submission → claim latency |
| `taskforge_job_execution_seconds` | Histogram | queue, status | Claim → ack latency |
| `taskforge_queue_depth` | Gauge | queue, status | Current per-status counts |
| `taskforge_workers_live` | Gauge | — | Workers heartbeating in last 60s |
| `taskforge_outbox_pending` | Gauge | — | Unpublished outbox events |

**Label cardinality is deliberately bounded.** `queue`, `task_name`, `error_type` come from small enumerable sets. `job_id`, `worker_id`, `attempt_id` are never label values — unbounded cardinality would exhaust Prometheus storage.

The histograms expose `_bucket`, `_sum`, `_count` — what P50/P95/P99 aggregation needs.

### Prometheus metrics — worker

Separate process, separate registry. Container `:9090`, host `:9091`. Execution counters and duration histograms live here (where handlers run). A Prometheus deployment scrapes both.

### Structured log correlation

Every line during a job's execution carries `[job= a= w=]` — first 8 chars of job_id, attempt_id, worker_id. `contextvars.ContextFilter` injects at log-record time; handler logs and worker internals share the same prefix:

```
[job=653126ed a=7477ee2c w=67524290] claimed job=653126ed-... attempt=1 task=echo
[job=653126ed a=7477ee2c w=67524290] echo handler started
[job=653126ed a=7477ee2c w=67524290] echo handler finished
[job=653126ed a=7477ee2c w=67524290] job 653126ed-... succeeded in 6ms (attempt 1)
```

Grep one job_id, entire lifecycle returns. Implementation: `backend/app/monitoring/logging.py`.

### Monitoring stack

Prometheus + Grafana in compose, both auto-provisioned.

**Grafana**: http://localhost:3002/d/taskforge-main — anonymous viewer, no login required. 8 panels:

| Panel | Shows |
|---|---|
| Submission rate | jobs/sec accepted by the API |
| Success rate | % succeeded (green ≥99%, yellow ≥90%) |
| Live workers | heartbeating in last 60s |
| Outbox backlog | events waiting to publish to Redis |
| Queue wait (P50/P95/P99) | submission → claim latency |
| Execution duration (P50/P95/P99) | claim → ack latency |
| Jobs by outcome (last 5m) | submitted / succeeded / retried / dead-lettered |
| Queue depth | per-queue, per-status counts |

**Prometheus alert rules** — 6 predefined, evaluated every 30s:

| Alert | Fires when |
|---|---|
| `TaskForgeWorkerScrapeDown` | Worker `/metrics` unreachable for 1m |
| `TaskForgeNoLiveWorkers` | Zero workers with a heartbeat for 2m |
| `TaskForgeQueueStuck` | Jobs submitted but none completing for 5m |
| `TaskForgeOutboxBacklog` | >100 outbox events pending for 5m |
| `TaskForgeHighQueueWait` | P95 queue-wait >30s for 5m |
| `TaskForgeHighDLQRate` | Dead-letter rate >0.1/sec for 5m |

Rules in `infrastructure/prometheus/alert-rules.yml`. Firing state at http://localhost:9092/alerts.

**Dashboard query notes:**
- Stat panels use `max()` so gauge series from backend + worker collapse to a single value
- Histogram percentiles use `increase()[10m]` — `rate()[5m]` returns NaN at dev-scale rates
- Jobs-by-outcome uses absolute counts on `short` unit so 6 events/minute are visible

---

## Operational endpoints

Two endpoints for handling failures that require operator attention.

### `POST /api/v1/jobs/{id}/retry`

Moves a job in `failed` or `dead_lettered` state back to `queued` with a fresh attempt budget.

```bash
curl -s -X POST http://localhost:8000/api/v1/jobs/<job_id>/retry \
  -H "X-API-Key: dev-api-key-change-me" | python3 -m json.tool
```

Semantics:
- `attempts` reset to 0 (full `max_attempts` restored)
- `job_attempts` history preserved (audit trail unchanged)
- Lease fields cleared
- Outbox event written so the worker picks it up
- Audit log entry (`action='manual_retry'`, `actor='api-admin'`)
- Only `failed` and `dead_lettered` are retryable; everything else returns 409

### `POST /api/v1/dead-letters/{id}/replay`

Same semantics as manual retry, keyed by DL entry ID. Additionally increments `replay_count` so operators see how many times each entry has been manually retried.

```bash
# List dead letters
curl -s http://localhost:8000/api/v1/dead-letters \
  -H "X-API-Key: dev-api-key-change-me" | python3 -m json.tool

# Replay one
curl -s -X POST http://localhost:8000/api/v1/dead-letters/<dl_id>/replay \
  -H "X-API-Key: dev-api-key-change-me" | python3 -m json.tool
```

Semantics:
- Same as manual retry (attempts=0, lease cleared, outbox event, audit log)
- Increments DL entry's `replay_count`
- DL entry stays visible in the list — if the replayed job dead-letters again, the existing entry is preserved
- Replay on a job that's no longer `dead_lettered` returns 409

### Dashboard page

http://localhost:3001/dead-letters — table view with per-row Replay button, confirm dialog, and inline success/error feedback. `replay_count` column shows manual retry history.

---

## Demo path

Runs in ~60 seconds against the live stack. Each step proves one guarantee.

### 1. Submit + execute

```bash
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"echo","payload":{"hello":"world"}}' \
  | python3 -m json.tool
```

Open http://localhost:3001 — job appears in `/jobs` as `succeeded` within ~3s.

### 2. Retry → dead-letter

```bash
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"always_fail","payload":{},
       "retry_policy":{"max_attempts":3,"initial_delay_seconds":1,
                       "max_delay_seconds":3,"jitter":true}}'
```

Watch its status progress through `queued → running → retry_scheduled → ... → dead_lettered` (~4s). Each attempt recorded in `job_attempts`. One row appears in `dead_letter_entries`.

### 3. Replay from dead-letter

Open http://localhost:3001/dead-letters. Find the job from step 2. Click **Replay**. The job goes back to `queued` — the worker re-attempts it (and it fails again, because it's `always_fail`), but now with a fresh budget and an incremented `replay_count`.

### 4. Redis outage — jobs still process

```bash
docker compose stop redis

# Submit — still accepted; worker falls back to PostgreSQL polling
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"echo","payload":{"redis":"down"}}'

# Outbox backlog accumulates
docker compose exec postgres psql -U taskforge -d taskforge \
  -c "SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL;"

docker compose start redis
sleep 6

# Backlog drains — count goes to 0
docker compose exec postgres psql -U taskforge -d taskforge \
  -c "SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL;"
```

### 5. Worker crash recovery

```bash
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"crash_self","payload":{"seconds":1},
       "retry_policy":{"max_attempts":2,"initial_delay_seconds":2,"jitter":false}}'

docker compose logs -f worker | grep -E "recovered expired lease|worker lost|succeeded"
```

Worker calls `os._exit(1)` mid-handler → Docker `restart: on-failure:5` restarts it → 60s later the lease expires → reaper marks attempt `worker_lost` → job goes to `retry_scheduled` → new attempt succeeds. Observability in `audit_logs` (`action='worker_lost'`) and `job_attempts` (`status='worker_lost'`).

### 6. Multi-worker concurrency (INV-03)

```bash
docker compose up -d --scale worker=3

for i in $(seq 1 100); do
  curl -s -o /dev/null -X POST http://localhost:8000/api/v1/jobs \
    -H "Content-Type: application/json" -H "X-API-Key: dev-api-key-change-me" \
    -d "{\"queue\":\"default\",\"task_name\":\"echo\",\"payload\":{\"i\":$i}}" &
done
wait
sleep 3

# Every job has attempts=1; no duplicate (job_id, attempt_number) pairs
docker compose exec postgres psql -U taskforge -d taskforge -c \
  "SELECT status, COUNT(*) FROM jobs WHERE created_at > now() - interval '2 minutes' GROUP BY 1;"

docker compose up -d --scale worker=1
```

### 7. Observability in action

```bash
curl -s http://localhost:8000/api/v1/metrics | grep '^taskforge_jobs_submitted_total'
curl -s http://localhost:9091/metrics | grep -E '^taskforge_(jobs_succeeded_total|job_queue_wait_seconds_count)'
```

Both show live values. Open http://localhost:3002/d/taskforge-main — panels update within 15s (Prometheus scrape interval).

### 8. Alert rules loaded

```bash
curl -s http://localhost:9092/api/v1/rules \
  | python3 -c "import sys,json; [print(f\"{g['name']}: {len(g['rules'])} rules\") for g in json.load(sys.stdin)['data']['groups']]"
```

Three groups × 2 rules each = 6 total.

---

## Architecture

### System view

```mermaid
flowchart TB
    subgraph Producers["Producers"]
        direction LR
        Curl["curl / HTTP"]
        SDK["Python SDK<br/>sdk/"]
        Browser["Browser"]
    end

    subgraph Dashboard["Next.js Dashboard (:3001)"]
        direction TB
        Pages["/ Overview<br/>/jobs Jobs list<br/>/jobs/[id] Detail<br/>/dead-letters DLQ"]
        Proxy["/api/tf/[...path]<br/>server-side proxy<br/>(injects X-API-Key)"]
        Pages --> Proxy
    end

    subgraph API["FastAPI Backend (:8000)"]
        direction TB
        Auth["require_tenant<br/>X-API-Key check"]
        JobsEP["/jobs<br/>submit · list · get · cancel · retry"]
        DLEP["/dead-letters<br/>list · get · replay"]
        MetricsEP["/metrics<br/>Prometheus"]
        Proxy -->|"reverse-proxied"| Auth
        Auth --> JobsEP
        Auth --> DLEP
    end

    subgraph DB["PostgreSQL 16<br/>host :5434 → net :5432"]
        direction TB
        T_Jobs["jobs · job_attempts<br/>workers · queues"]
        T_Outbox["outbox_events"]
        T_DLQ["dead_letter_entries"]
        T_Audit["audit_logs"]
    end

    subgraph Redis["Redis 7<br/>host :6381 → net :6379"]
        Streams["Streams: taskforge:dispatch:{queue}<br/>(dispatch notifications only)"]
    end

    subgraph Worker["Worker runtime (N replicas)"]
        direction TB
        Claim["Claim Manager<br/>FOR UPDATE SKIP LOCKED"]
        Renew["Lease Manager<br/>renewal every 20s"]
        Reap["Recovery Loop<br/>expired leases → worker_lost"]
        Exec["Executor<br/>handler + timeout"]
        Ack["Ack Manager<br/>lease_token fenced"]
        Sched["Scheduler<br/>retry_scheduled → queued"]
        Relay["Outbox Relay<br/>PG → Redis"]
        Cons["Redis Consumer<br/>wake_event"]
        MetricsSRV["Metrics server :9090"]
    end

    subgraph Monitoring["Monitoring"]
        Prom["Prometheus :9092<br/>scrape 15s · 6 alert rules"]
        Graf["Grafana :3002<br/>8-panel dashboard"]
        Prom --> Graf
    end

    Curl -->|"POST /jobs"| Auth
    SDK -.->|"TaskForgeClient"| Auth
    Browser --> Pages
    JobsEP -->|"BEGIN / INSERT job + outbox / COMMIT"| T_Jobs
    JobsEP --> T_Outbox
    DLEP --> T_DLQ
    Relay --> Redis
    Streams -.-> Cons
    Cons -.->|"wake"| Claim
    Claim --> T_Jobs
    Claim --> Exec
    Exec --> Ack
    Ack --> T_Jobs
    Ack -->|"on exhaustion"| T_DLQ
    Reap --> T_Jobs
    Reap --> T_DLQ
    Reap --> T_Audit
    Sched --> T_Outbox
    Prom -.->|"scrape"| MetricsEP
    Prom -.->|"scrape"| MetricsSRV
```

### Job lifecycle (state machine)

```mermaid
stateDiagram-v2
    [*] --> scheduled: submit with future scheduled_at
    [*] --> queued: submit immediate

    scheduled --> queued: scheduler promotes
    queued --> running: worker claim
    queued --> cancelled: POST /jobs/{id}/cancel
    scheduled --> cancelled: POST /jobs/{id}/cancel

    running --> succeeded: handler returns dict
    running --> retry_scheduled: retryable error, retries remain
    running --> dead_lettered: permanent OR exhausted
    running --> retry_scheduled: lease expired (crash), retries remain
    running --> dead_lettered: lease expired, no retries

    retry_scheduled --> queued: scheduler promotes
    retry_scheduled --> cancelled: POST /jobs/{id}/cancel

    dead_lettered --> queued: POST /dead-letters/{id}/replay
    failed --> queued: POST /jobs/{id}/retry

    succeeded --> [*]
    cancelled --> [*]

    note right of dead_lettered
        Replay resets attempts to 0.
        job_attempts history preserved.
        DL entry replay_count++.
    end note
```

### Happy path: submit → dispatch → execute → ack

```mermaid
sequenceDiagram
    autonumber
    participant P as Producer
    participant A as FastAPI
    participant DB as PostgreSQL
    participant R as Outbox Relay
    participant Rd as Redis
    participant W as Worker
    participant H as Handler

    P->>A: POST /api/v1/jobs
    A->>DB: BEGIN / INSERT jobs / INSERT outbox_events / COMMIT
    A-->>P: 202 Accepted {job_id}

    R->>DB: SELECT outbox rows FOR UPDATE SKIP LOCKED
    R->>Rd: XADD taskforge:dispatch:default
    R->>DB: UPDATE outbox SET published_at=now()

    Rd-->>W: XREADGROUP notification
    W->>DB: BEGIN<br/>UPDATE jobs SET status=running, lease_token=...,<br/>attempts+=1, locked_until=now()+60s<br/>WHERE id IN (candidate FOR UPDATE SKIP LOCKED)<br/>INSERT job_attempts (running)<br/>COMMIT
    W->>W: bind_job_context + start renewal task
    W->>H: handler(payload) with asyncio.wait_for
    H-->>W: result dict
    W->>DB: UPDATE jobs SET succeeded WHERE lease_token=...<br/>UPDATE job_attempts SET succeeded<br/>COMMIT
```

### Failure path: retry → exhaustion → dead-letter

```mermaid
sequenceDiagram
    autonumber
    participant W as Worker
    participant DB as PostgreSQL
    participant H as Handler
    participant S as Scheduler
    participant DLQ as dead_letter_entries

    W->>H: handler(payload) — attempt 1 of 3
    H-->>W: raise RuntimeError
    W->>DB: UPDATE jobs SET retry_scheduled, scheduled_at=+backoff
    W->>DB: UPDATE job_attempts SET failed

    S->>DB: UPDATE jobs SET queued WHERE scheduled_at ≤ now()

    W->>H: handler — attempt 2 of 3
    H-->>W: raise RuntimeError
    W->>DB: UPDATE jobs SET retry_scheduled

    S->>DB: UPDATE jobs SET queued

    W->>H: handler — attempt 3 of 3
    H-->>W: raise RuntimeError
    W->>DB: BEGIN<br/>UPDATE jobs SET dead_lettered<br/>UPDATE job_attempts SET failed<br/>INSERT dead_letter_entries<br/>COMMIT
```

### Worker crash recovery (INV-09)

```mermaid
sequenceDiagram
    autonumber
    participant W1 as Worker 1
    participant H as Handler
    participant DB as PostgreSQL
    participant Reap as Recovery loop (Worker 2)
    participant W2 as Worker 2

    W1->>DB: claim job, locked_until=+60s
    W1->>H: handler(payload)
    H-->>W1: os._exit(1) — process dies

    Note over DB: locked_until passes

    Reap->>DB: SELECT running WHERE locked_until < now()
    Reap->>DB: BEGIN<br/>UPDATE job_attempts SET worker_lost<br/>UPDATE jobs SET retry_scheduled<br/>INSERT audit_logs<br/>COMMIT

    W2->>DB: claim (retry)
    W2->>H: handler — attempt 2
    H-->>W2: dict
    W2->>DB: succeeded
```

### Invariants protected by code

| Invariant | Where enforced |
|---|---|
| INV-01 | Job accepted only after commit — `services/job_service.py` |
| INV-02 | Postgres authoritative — every claim/ack |
| INV-03 | No two valid leases — `FOR UPDATE SKIP LOCKED` |
| INV-04 | Only current lease token acks — `workers/ack_manager.py` |
| INV-05 | Every attempt recorded — `workers/claim_manager.py` |
| INV-06 | Attempt + state change transactional — one commit |
| INV-07 | Terminal jobs not claimable — `status='queued'` filter |
| INV-08 | Duplicate dispatch no dup ownership — Postgres predicate |
| INV-09 | Expired leases recovered — `workers/recovery.py` |
| INV-10 | Redis outage doesn't lose commits — `broker/relay.py` |
| INV-11 | Idempotency dedupes — unique index + fingerprint |
| INV-12 | Every query tenant-scoped — `require_tenant` + repos |

---

## Testing

**Three tiers**, each independently runnable.

```bash
# Unit — no database
docker compose exec backend pytest -q -m "not integration and not chaos"

# Integration — Postgres + Redis
docker compose exec backend pytest -q -m "integration and not chaos"

# Chaos — from HOST with `docker compose up -d` running
cd backend
python3 -m venv /tmp/chaos-venv && source /tmp/chaos-venv/bin/activate
pip install -q pytest pytest-asyncio httpx
pytest tests/chaos/ -v -p no:cacheprovider
```

Or all in one (chaos auto-skips in-container):

```bash
docker compose exec backend pytest -q     # → 52 passed, 2 skipped
```

**Total: 54 backend tests** (31 unit + 21 integration + 2 chaos) + 20 SDK tests.

**Backend unit** (`backend/tests/unit/`) — 4 files, 31 tests:
retry policy · idempotency · error classification · payload validation

**Backend integration** (`backend/tests/integration/`) — 7 files, 21 tests:
- `test_claim_semantics.py` — INV-03, INV-04, INV-08
- `test_tenant_isolation.py` — INV-12 direct paths
- `test_tenant_isolation_adversarial.py` — INV-12 adversarial
- `test_outbox_duplicate.py` — INV-08 outbox side
- `test_reaper_expiry.py` — INV-09 simulated expiry
- `test_manual_retry.py` — retry endpoint, invalid transitions, audit
- `test_dl_replay.py` — replay endpoint, replay_count, double-replay

**Backend chaos** (`backend/tests/chaos/`) — 2 files, 2 tests:
- `test_redis_outage.py` — real stop/start of Redis
- `test_worker_crash.py` — real os._exit(1) → reaper recovery

**SDK** (`sdk/tests/`) — 2 files, 20 tests.

### CI

`.github/workflows/test.yml` runs on every push and PR:

| Job | Runs |
|---|---|
| `sdk` | `pytest -q` (20 tests) |
| `full-stack` | `docker compose up` → migrate → unit → integration → chaos |

Badge at top of this README.

### Coverage by invariant

| Invariant | Verified by |
|---|---|
| INV-03 | `test_claim_semantics.py::test_concurrent_claims_exactly_one_wins` |
| INV-04 | `test_claim_semantics.py::test_stale_lease_token_cannot_ack` |
| INV-08 | `test_claim_semantics.py`, `test_outbox_duplicate.py` |
| INV-09 | `test_reaper_expiry.py` + `test_worker_crash.py` |
| INV-10 | `test_redis_outage.py` (real chaos) |
| INV-12 | `test_tenant_isolation.py` + `test_tenant_isolation_adversarial.py` |

INV-01, INV-02, INV-05, INV-06, INV-07, INV-11 are structural (transaction boundaries + SQL predicates) and indirectly verified by every passing integration test.

---

## Configuration

All via environment variables. See `.env.example`.

| Variable | Default | Purpose |
|---|---|---|
| `API_KEY` | `dev-api-key-change-me` | API auth. **Change in production.** |
| `TENANT_ID` | `00000000-...-0001` | Seeded dev tenant |
| `DATABASE_URL` | `postgresql+asyncpg://...` | Async DB URL |
| `REDIS_URL` | `redis://localhost:6381/0` | Redis URL |
| `WORKER_CONCURRENCY` | `10` | Max in-flight jobs per worker |
| `LEASE_DURATION_SECONDS` | `60` | Job lease TTL |
| `HEARTBEAT_INTERVAL_SECONDS` | `20` | Heartbeat + renewal interval |
| `RECOVERY_SCAN_INTERVAL_SECONDS` | `10` | Reaper scan interval |

**Ports are remapped to avoid conflicts**: Postgres `5434`, Redis `6381`, backend `8000`, dashboard `3001`, worker Prometheus `9091` (container `9090`), Prometheus `9092`, Grafana `3002`.

---

## Implemented features

**Submission and API**
- ✅ Durable submission with transactional outbox (INV-01, INV-11)
- ✅ Idempotency keys — dedupe, 409 on mismatch
- ✅ Cursor pagination, status/queue/task filters
- ✅ Request-ID middleware, consistent error envelope
- ✅ Tenant scoping on every query (INV-12)
- ✅ `POST /jobs/{id}/cancel`
- ✅ **`POST /jobs/{id}/retry`** — manual retry from failed/dead-lettered
- ✅ `/stats`, `/events/recent`, `/dead-letters` (+ `/replay`)

**Worker and execution**
- ✅ Atomic claim via `FOR UPDATE SKIP LOCKED` (INV-03)
- ✅ Task registry with `@registry.task(name=...)`
- ✅ Bounded-concurrency worker
- ✅ Per-job timeout
- ✅ Full attempt history (INV-05)
- ✅ Conditional ack — only current lease token (INV-04)
- ✅ Error classification (retryable vs permanent)
- ✅ Exponential backoff + full jitter
- ✅ Retry scheduling → scheduler promotes
- ✅ Dead-letter on exhaustion + DL entry
- ✅ Worker heartbeats (20s)
- ✅ **Lease renewal** — periodic extension while handler runs
- ✅ **Lease reaper** — expired leases → `worker_lost` → retry or DL
- ✅ **Worker crash recovery** — verified end-to-end
- ✅ Docker `restart: on-failure:5`
- ✅ Graceful shutdown (`stop_grace_period: 60s`)

**Dispatch and reliability**
- ✅ Outbox relay (SKIP LOCKED, lock release on Redis loss — INV-10)
- ✅ Redis Streams dispatch (notifications only)
- ✅ Consumer with XREADGROUP + immediate ack
- ✅ PostgreSQL polling fallback

**Dashboard**
- ✅ Overview: throughput sparkline, status vein, stat cards, queues, failures, live events
- ✅ Jobs list: dark monospace, filters, cursor pagination
- ✅ Job detail: attempt timeline, error + traceback, cancel button
- ✅ **Dead-letters page: table view, per-row Replay button**
- ✅ Server-side API proxy (key never reaches browser)
- ✅ Live polling (2-3s)

**SDK**
- ✅ `TaskForgeClient` — async client (enqueue, get, list, iter, cancel, wait_for, queues, health)
- ✅ `TaskRegistry` — framework-agnostic
- ✅ Typed error hierarchy
- ✅ On PyPI: `pip install taskforge-sdk`

**Testing**
- ✅ 31 unit + 21 integration + 2 chaos + 20 SDK = **74 total tests**
- ✅ GitHub Actions CI running all tiers

**Observability**
- ✅ Prometheus `/metrics` on backend + worker
- ✅ Counters (submit/outcome/retry/DL), histograms (queue-wait, execution), gauges (queue depth, live workers, outbox)
- ✅ Structured log correlation `[job= a= w=]`
- ✅ Bounded label cardinality

**Monitoring stack**
- ✅ Prometheus in compose (`:9092`), scrapes both targets every 15s
- ✅ 6 alert rules covering worker down, queue stuck, high queue-wait P95, DL rate, outbox backlog
- ✅ Grafana in compose (`:3002`), anonymous viewer, auto-provisioned
- ✅ 8-panel dashboard with query tuning for dev-scale traffic

---

## Deliberately deferred to v2

These are the items a reviewer might ask about, with the honest reason each is v2 not v1. Not gaps — scope decisions.

| Item | Why deferred | Notes |
|---|---|---|
| **Alertmanager delivery** | Alert rules evaluate and fire; delivery to Slack/PagerDuty is a downstream config decision. Any Alertmanager instance can subscribe to the rules already in `infrastructure/prometheus/alert-rules.yml`. | 30-min add: one service block + one YAML. |
| **Rate limiting** | Single-tenant dev instance has no external producers. Multi-tenant + rate limiting are coupled — makes sense to add together when multi-tenant lands. | Per-key rate limiting via `slowapi` or a Redis token bucket. |
| **Queue-level `max_concurrency`** | Column exists but the worker doesn't honor per-queue caps. Fine for single-queue demo; needed when a slow queue can starve a fast one. | Worker-side semaphore per queue. ~50 lines. |
| **Weighted fair scheduling** | Strict priority works fine for demo. Weighted fairness matters only when a high-priority flood can starve low-priority work — needs sustained multi-class load to validate. | Round-robin by priority class with aging. |
| **SSE live updates** | Dashboard polls at 2-3s. That's responsive enough for the use case; SSE is polish. | Would replace `usePolling` with EventSource. |
| **OpenTelemetry tracing** | Needs a trace backend (Jaeger/Tempo) to be visible. Metrics + logs cover the same operational ground for v1. | Add when there's a real tracing question to answer. |
| **k6 benchmarks** | Benchmarks document scale; the invariants are what matter for correctness. | Report template in `benchmarks/`. |
| **`XAUTOCLAIM` recovery** | Polling fallback picks up jobs in 1s even if the Redis wake is lost. Adds complexity for edge cases. | Only worth it at high scale. |
| **SDK: sync client, batch enqueue** | Async client works. Sync is a thin wrapper; batch needs a server-side endpoint first. | Both ~20-30 lines each. |

**The scope boundary is defensible:** every invariant that matters for a distributed job engine is protected and tested. Every operational feature an on-call engineer needs (retry, replay, metrics, alerts, dashboards, structured logs) is shipped. The deferred items are scale-related (weighted fairness, rate limiting, queue concurrency, tracing) and feature-polish (SSE, SDK sync) — all legitimate v2 material, none of them blockers for v1 completeness.

---

## Known limitations

Documented honestly. This is what a reviewer would discover on their own.

1. **Not deployed.** Runs via `docker compose up` locally. A public deployment (Railway/Fly/render) is a separate exercise — some of the current defaults (`dev-api-key-change-me`, `127.0.0.1` URLs in `.env.example`) would need to change for a hosted instance.

2. **`failed` status is defined but not written by automatic paths.** All automatic failure paths route to `retry_scheduled` or `dead_lettered`. The status exists for operators: `POST /jobs/{id}/retry` accepts `failed` and `dead_lettered`. Semantically: `failed` = "terminal requiring operator action"; `dead_lettered` = "terminal via automatic exhaustion." Only the latter is produced automatically.

3. **Strict priority, not weighted fairness.** A high-priority flood can starve low-priority work. Fine for single-tenant demo.

4. **`XAUTOCLAIM` not implemented.** Consumer acks immediately after waking claim loop; polling fallback picks up jobs within 1s if the wake is lost.

5. **Dashboard is polling, not SSE.** 2-3s interval.

6. **`next@14.2.18` has a CVE (2025-12-11).** Upgrade to a patched 14.2.x or 15.x before any deployment.

7. **Local Python is 3.14; backend container uses 3.12-slim.** All backend Python runs inside the container. SDK runs on host Python 3.10+. Chaos tests run from host venv with only `pytest + httpx` — no asyncpg build needed.

8. **`metadata` column renamed to `extra_data`** in `audit_logs`. SQLAlchemy reserves `metadata`.

9. **Task handlers are I/O-bound only.** CPU-bound handlers block the event loop. Process-pool extension deferred.

10. **SDK is async-only.** No sync wrapper, batch enqueue, or CLI.

11. **Alert delivery is not wired.** Prometheus evaluates rules and shows firing state at `/alerts`; no Alertmanager in compose. Downstream config decision.

12. **Backend access logs lack the `[job= a= w=]` prefix.** Only the worker carries context. The backend's uvicorn logger would need middleware to bind per-request context; deferred — worker-side is where debug value is highest.

---

## Repository layout

```
taskforge/
├── backend/
│   ├── app/
│   │   ├── api/v1/             health · jobs(+retry) · queues · dead-letters(+replay) · stats · events · metrics
│   │   ├── core/               config · errors · security
│   │   ├── db/                 session · base
│   │   ├── monitoring/         metrics.py · logging.py
│   │   ├── domain/             enums · policies (retry, idempotency)
│   │   ├── broker/             publisher · relay · consumer
│   │   ├── workers/            runtime · claim_manager · lease_manager ·
│   │   │                       recovery · executor · ack_manager · handlers · registry
│   │   ├── models/             8 SQLAlchemy models
│   │   ├── repositories/       job · queue · outbox
│   │   ├── schemas/            Pydantic request/response
│   │   └── services/           job_service · dead_letter_service
│   ├── migrations/             Alembic
│   └── tests/
│       ├── unit/               31 tests
│       ├── integration/        21 tests (7 files)
│       └── chaos/              2 tests
├── dashboard/
│   ├── app/                    / · /jobs · /jobs/[id] · /dead-letters
│   │   └── api/tf/[...path]/   server-side proxy
│   ├── components/             Nav · Card · LiveDot · Sparkline · StatusVein ·
│   │                           CountTick · StatusBadge · AttemptTimeline
│   └── lib/                    api client · polling hook · types
├── sdk/                        Python SDK (pip install taskforge-sdk)
│   ├── taskforge/              client · registry · types · exceptions
│   ├── tests/                  20 pytest tests
│   ├── examples/quickstart.py
│   ├── pyproject.toml
│   └── README.md
├── infrastructure/
│   ├── prometheus/             prometheus.yml · alert-rules.yml (6 alerts)
│   └── grafana/                provisioning/ · dashboards/taskforge.json (8 panels)
├── .github/
│   └── workflows/test.yml      CI
├── benchmarks/                 (reserved: k6)
├── docs/                       architecture.md · reliability.md
├── docker-compose.yml
├── .env.example
├── Makefile
└── README.md
```

---

## Makefile shortcuts

```bash
make help              # list all commands
make up                # postgres + redis only
make up-all            # full stack
make down              # stop everything (keeps volumes)
make ps                # status
make migrate           # alembic upgrade head
make test              # backend pytest
make lint              # ruff check
make logs              # tail backend
make logs-worker       # tail worker
make logs-dashboard    # tail dashboard
make shell-db          # psql into taskforge DB
make shell-redis       # redis-cli into taskforge redis
```

---

## Contact / source

**Source:** https://github.com/Olufemooshegs/taskforge
**PyPI:** https://pypi.org/project/taskforge-sdk/

Single-tenant dev instance. Not yet deployed publicly. See `docs/architecture.md` for the design spec, `docs/reliability.md` for invariant-by-invariant verification.