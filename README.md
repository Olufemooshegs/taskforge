# TaskForge

[![test](https://github.com/Olufemooshegs/taskforge/actions/workflows/test.yml/badge.svg)](https://github.com/Olufemooshegs/taskforge/actions/workflows/test.yml)

Distributed background-job processing engine. **PostgreSQL is the authoritative source of job state. Redis Streams is a dispatch transport, not a job database.**

Built against the technical specification in `docs/architecture.md` (source of truth).

> **Diagram rendering:** GitHub and GitLab render Mermaid natively. For local viewing install the *Markdown Preview Mermaid Support* extension in VS Code, or open in any Mermaid-capable renderer.

---

## Status

**MVP complete as of 12 November 2026.** Every invariant INV-01 through INV-12 is protected by code and verified.

End-to-end flow works and is demonstrable: submit → persist → dispatch → claim → execute → retry → dead-letter → recover-after-Redis-outage → recover-after-worker-crash, plus a Next.js operational dashboard and a typed Python SDK.

**Post-MVP hardening**: integration + chaos test suites, CI, Prometheus observability, Grafana dashboards.

| Block | Scope | Status |
|---|---|---|
| 1 | Foundation (Postgres 16, Redis 7, Compose stack) | ✅ |
| 2 | Schema (8 tables, CHECK constraints, partial indexes, dev seed) | ✅ |
| 3a | Submission API (auth, idempotency, transactional outbox) | ✅ |
| 3b | Worker (atomic claim, attempt history, graceful drain) | ✅ |
| 3c | Retries / DLQ (classification, backoff, dead-letter entries) | ✅ |
| 3d | Dispatch (outbox relay + Redis Streams + polling fallback) | ✅ |
| 4 | Dashboard (Overview / Jobs / Detail) + backend tests + this README | ✅ |
| 5 | Lease reaper + lease renewal + worker crash recovery (INV-09) | ✅ |
| 6 | Python SDK (`sdk/`) — typed async client + task registry | ✅ |
| 7 | Integration + chaos test suites + CI (post-MVP) | ✅ |
| 8 | Observability: Prometheus `/metrics`, queue-wait + execution histograms, structured log correlation | ✅ |
| 9 | Monitoring stack: Prometheus scrape + alert rules, Grafana auto-provisioned dashboard | ✅ |

Tagged releases: `v0.1.0-mvp`, `v0.1.1-redesign`, `v0.1.2-resilient`, `v0.1.3-sdk`, `v0.1.4-pypi`, `v0.1.6-sdk-0.1.4`, `v0.2.0-reliability-tested`, `v0.3.0-observability`, `v0.3.1-monitoring`.

---

## Quickstart

Prereqs: Docker + Compose, and Node.js 20+ on the host (only for the dashboard's `npm install`).

```bash
# 1. Environment
cp .env.example .env

# 2. Install dashboard dependencies once (host is faster than Docker)
cd dashboard && npm install --no-audit --no-fund && cd ..

# 3. Start the full stack
docker compose up -d --build
sleep 5 && docker compose ps

# 4. Run migrations (creates schema + seeds dev tenant and default queues)
docker compose exec backend alembic upgrade head
```

You should see 7 services `Up`: `postgres`, `redis`, `backend`, `worker`, `dashboard`, `prometheus`, `grafana`.

First dashboard hit triggers a Next.js dev compile (~8s); subsequent hits are <300ms.

| URL | Purpose |
|---|---|
| http://localhost:3001 | Operational dashboard (Overview / Jobs / Job Detail) |
| http://localhost:8000/docs | FastAPI interactive API docs |
| http://localhost:8000/api/v1/health/ready | Readiness probe |
| http://localhost:8000/api/v1/stats | Overview stats JSON (dashboard consumes via proxy) |
| http://localhost:8000/api/v1/metrics | Prometheus metrics (backend process) |
| http://localhost:9091/metrics | Prometheus metrics (worker process) |
| http://localhost:9092 | Prometheus — scrape UI, targets, alert rules |
| http://localhost:3002 | Grafana — auto-provisioned dashboard, anonymous viewer |

---

## Python SDK

A typed async client for the HTTP API. Installable from PyPI:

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

Or, for development from a local checkout:

```bash
git clone https://github.com/Olufemooshegs/taskforge.git
cd taskforge/sdk
pip install -e ".[dev]"
```

Full SDK docs: [`sdk/README.md`](./sdk/README.md). 20 tests via `pytest`.

Live package: [pypi.org/project/taskforge-sdk](https://pypi.org/project/taskforge-sdk/)

---

## Observability

Three primitives, each exposed at the endpoint a real monitoring stack would scrape.

### Prometheus metrics — backend

`GET /api/v1/metrics` in standard Prometheus exposition format:

```bash
curl -s http://localhost:8000/api/v1/metrics | grep '^taskforge_'
```

Metrics declared in `backend/app/monitoring/metrics.py`:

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

**Label cardinality is deliberately bounded.** `queue`, `task_name`, and `error_type` come from small enumerable sets. `job_id`, `worker_id`, and `attempt_id` are never label values — unbounded cardinality would exhaust Prometheus storage.

The two histograms expose `_bucket`, `_sum`, `_count` per label combination, which is what P50/P95/P99 aggregation needs.

### Prometheus metrics — worker

Separate process, separate Prometheus registry. Inside container: `:9090`. Host-mapped: `9091`.

```bash
curl -s http://localhost:9091/metrics | grep '^taskforge_job'
```

Execution counters and duration histograms live here, not in the API — the worker is where handlers run. A Prometheus deployment scrapes both endpoints.

### Structured log correlation

Every line emitted during a job's execution carries `[job= a= w=]` — first 8 chars of job_id, attempt_id, worker_id. `contextvars.ContextFilter` injects them at log-record time, so handler-authored logs and worker internals share the same prefix:

```
[job=653126ed a=7477ee2c w=67524290] claimed job=653126ed-... attempt=1 task=echo
[job=653126ed a=7477ee2c w=67524290] echo handler started
[job=653126ed a=7477ee2c w=67524290] echo handler finished
[job=653126ed a=7477ee2c w=67524290] job 653126ed-... succeeded in 6ms (attempt 1)
```

The value: grep one job_id and the entire lifecycle returns. No chronological correlation guesswork across concurrent workers. Implementation in `backend/app/monitoring/logging.py`.

### Monitoring stack

Prometheus and Grafana are wired up in compose. Both are auto-provisioned — no manual clicking.

| Service | URL | What |
|---|---|---|
| Prometheus | http://localhost:9092 | Scrapes backend + worker every 15s, evaluates 6 alert rules |
| Grafana | http://localhost:3002 | Auto-provisioned Prometheus datasource + TaskForge dashboard |

**Grafana** is open with anonymous viewer access — no login required. Open the dashboard directly:

```
http://localhost:3002/d/taskforge-main
```

Eight panels:

| Panel | Shows |
|---|---|
| Submission rate | jobs/sec accepted by the API |
| Success rate | % of completed that succeeded (green ≥99%, yellow ≥90%) |
| Live workers | workers heartbeating in the last 60s |
| Outbox backlog | events waiting to publish to Redis |
| Queue wait (P50/P95/P99) | submission → claim latency |
| Execution duration (P50/P95/P99) | claim → ack latency |
| Jobs by outcome (last 5m) | submitted / succeeded / retried / dead-lettered |
| Queue depth | current per-queue, per-status counts |

**Prometheus alert rules** — six predefined, evaluated every 30s:

| Alert | Fires when |
|---|---|
| `TaskForgeWorkerScrapeDown` | Worker `/metrics` unreachable for 1m |
| `TaskForgeNoLiveWorkers` | Zero workers with a heartbeat for 2m |
| `TaskForgeQueueStuck` | Jobs submitted but none completing for 5m |
| `TaskForgeOutboxBacklog` | >100 outbox events pending for 5m |
| `TaskForgeHighQueueWait` | P95 queue-wait >30s for 5m |
| `TaskForgeHighDLQRate` | Dead-letter rate >0.1/sec for 5m |

Alert rules live in `infrastructure/prometheus/alert-rules.yml`. Prometheus's own UI at `http://localhost:9092/alerts` shows current firing/pending state.

**Dashboard query notes** (why the panels are tuned the way they are):
- Stat panels use `max()` aggregator so gauge series from backend + worker collapse to a single value, not a duplicated pair
- Histogram percentiles use `increase()[10m]` rather than `rate()[5m]` — `rate()` returns NaN at dev-scale event rates; `increase()` returns integer counts `histogram_quantile` can rank correctly
- Jobs-by-outcome uses absolute counts (`increase()[5m]`) so 6 events are visible on the Y-axis (a `rate()` expression would render as 0.1 req/s, invisible on a 0-100 scale)

**Watch panels update live:**

```bash
# Start a workload in one terminal
for i in $(seq 1 30); do
  curl -s -o /dev/null -X POST http://localhost:8000/api/v1/jobs \
    -H "Content-Type: application/json" -H "X-API-Key: dev-api-key-change-me" \
    -d "{\"queue\":\"default\",\"task_name\":\"echo\",\"payload\":{\"i\":$i}}"
  sleep 0.2
done
```

Watch on `http://localhost:3002/d/taskforge-main`: submission rate spikes, success rate stays green, queue-wait percentiles stay sub-second, live workers unchanged.

---

## Demo path

Runs in ~60 seconds against the live stack. Each command proves one guarantee.

### 1. Submit a job

```bash
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"echo","payload":{"hello":"world"}}' \
  | python3 -m json.tool
```

Returns `202 Accepted` with `job_id` and `status: "queued"`. Job **and** outbox event persisted in one transaction.

### 2. Watch it succeed

Open http://localhost:3001 — Total jobs +1, job appears in `/jobs` as `succeeded` within ~3s. Or:

```bash
docker compose exec postgres psql -U taskforge -d taskforge \
  -c "SELECT status, attempts, result FROM jobs ORDER BY created_at DESC LIMIT 1;"
```

### 3. Controlled failure → retry → dead-letter

```bash
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" \
  -H "X-API-Key: dev-api-key-change-me" \
  -d '{
    "queue":"default",
    "task_name":"always_fail",
    "payload":{"reason":"demo"},
    "retry_policy":{
      "max_attempts":3,
      "initial_delay_seconds":1,
      "max_delay_seconds":3,
      "jitter":true
    }
  }'
```

Watch its `status` progress through `queued → running → retry_scheduled → running → retry_scheduled → running → dead_lettered` (~4s total). Each attempt is recorded in `job_attempts`. One row appears in `dead_letter_entries`.

```bash
curl -s http://localhost:8000/api/v1/dead-letters \
  -H "X-API-Key: dev-api-key-change-me" | python3 -m json.tool
```

### 4. Redis outage — jobs still process

```bash
# Stop Redis
docker compose stop redis

# Submit and verify it still succeeds via PostgreSQL polling fallback
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"echo","payload":{"redis":"down"}}'

# Outbox backlog builds up
docker compose exec postgres psql -U taskforge -d taskforge \
  -c "SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL;"

# Bring Redis back
docker compose start redis

# Backlog drains within ~5s (relay reconnect window)
sleep 6
docker compose exec postgres psql -U taskforge -d taskforge \
  -c "SELECT COUNT(*) FROM outbox_events WHERE published_at IS NULL;"
```

**Committed jobs are never lost.** The relay releases outbox locks on connection loss, then retries after reconnect.

### 5. Worker crash recovery

```bash
# Submit a job that hard-kills the worker mid-execution
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"crash_self","payload":{"seconds":1},"retry_policy":{"max_attempts":2,"initial_delay_seconds":2,"jitter":false}}'

# Watch worker logs — crash, restart, reaper fires on the expired lease
docker compose logs -f worker | grep -E "recovered expired lease|worker lost|succeeded"
```

**What happens:** worker calls `os._exit(1)` mid-handler → Docker `restart: on-failure:5` restarts it within ~2s → 60s later the lease expires → reaper marks attempt `worker_lost` → job goes to `retry_scheduled` → new worker attempt succeeds. All observability in `audit_logs` (`action='worker_lost'`) and `job_attempts` (`status='worker_lost'`).

### 6. Multi-worker concurrency (INV-03)

```bash
docker compose up -d --scale worker=3

# Submit 100 jobs in parallel
for i in $(seq 1 100); do
  curl -s -X POST http://localhost:8000/api/v1/jobs \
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
# Submit a job then watch the metrics update
curl -s -X POST http://localhost:8000/api/v1/jobs \
  -H "Content-Type: application/json" -H "X-API-Key: dev-api-key-change-me" \
  -d '{"queue":"default","task_name":"echo","payload":{"observe":"metrics"}}'
sleep 3

# Backend: submission counter
curl -s http://localhost:8000/api/v1/metrics | grep '^taskforge_jobs_submitted_total'

# Worker: execution counters + queue-wait histogram
curl -s http://localhost:9091/metrics | grep -E '^taskforge_(jobs_succeeded_total|job_execution_seconds_count|job_queue_wait_seconds_count)'
```

**Expected:**

```
taskforge_jobs_submitted_total{queue="default",task_name="echo"} 1.0
taskforge_jobs_succeeded_total{queue="default",task_name="echo"} 1.0
taskforge_job_execution_seconds_count{queue="default",status="succeeded"} 1.0
taskforge_job_queue_wait_seconds_count{queue="default",priority="2"} 1.0
```

### 8. Dashboard + alerts

Open http://localhost:3002/d/taskforge-main. All 8 panels render against live data. Submit a few jobs and watch submission-rate spike, success-rate recompute, queue-wait percentiles update, and jobs-by-outcome track the submission.

Check Prometheus's view:

```bash
# Both targets healthy?
curl -s http://localhost:9092/api/v1/targets \
  | python3 -c "import sys,json; [print(f\"{t['scrapePool']:20s} {t['health']}\") for t in json.load(sys.stdin)['data']['activeTargets']]"

# Alert rules loaded?
curl -s http://localhost:9092/api/v1/rules \
  | python3 -c "import sys,json; [print(f\"{g['name']}: {len(g['rules'])} rules\") for g in json.load(sys.stdin)['data']['groups']]"
```

**Expected:**

```
taskforge-backend    up
taskforge-worker     up
taskforge.availability: 2 rules
taskforge.stuck: 2 rules
taskforge.slo: 2 rules
```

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
        Pages["/ Overview<br/>/jobs Jobs list<br/>/jobs/[id] Detail"]
        Proxy["/api/tf/[...path]<br/>server-side proxy<br/>(injects X-API-Key)"]
        Pages --> Proxy
    end

    subgraph API["FastAPI Backend (:8000)"]
        direction TB
        Auth["require_tenant<br/>X-API-Key check"]
        JobsEP["/jobs endpoints<br/>submit · list · get · cancel"]
        QueueEP["/queues"]
        StatsEP["/stats"]
        DLEP["/dead-letters"]
        EventsEP["/events/recent"]
        MetricsEP["/metrics<br/>Prometheus exposition"]
        Proxy -->|"reverse-proxied"| Auth

        subgraph Services["Service layer"]
            JobSvc["job_service<br/>submit_job · cancel_job<br/>transactional outbox"]
            DLSvc["dead_letter_service"]
        end
        Auth --> JobsEP
        Auth --> QueueEP
        Auth --> StatsEP
        Auth --> DLEP
        Auth --> EventsEP
        JobsEP --> JobSvc
        DLEP --> DLSvc
    end

    subgraph DB["PostgreSQL 16<br/>host :5434 to net :5432"]
        direction TB
        T_Tenants["tenants"]
        T_Queues["queues"]
        T_Jobs["jobs<br/>status · priority · attempts<br/>lease_token · lease_generation<br/>locked_until · scheduled_at"]
        T_Attempts["job_attempts<br/>one row per claim<br/>(job_id, attempt_number) unique"]
        T_Workers["workers<br/>heartbeat · concurrency"]
        T_Outbox["outbox_events<br/>published_at · locked_by<br/>next_attempt_at"]
        T_DLQ["dead_letter_entries"]
        T_Audit["audit_logs"]
    end

    subgraph Redis["Redis 7<br/>host :6381 to net :6379"]
        Streams["Streams (dispatch notifications only):<br/>taskforge:dispatch:default<br/>taskforge:dispatch:emails"]
        Groups["Consumer group:<br/>taskforge-workers"]
        Streams --- Groups
    end

    subgraph Worker["Worker runtime (N replicas)"]
        direction TB
        Claim["Claim Manager<br/>UPDATE ... FOR UPDATE SKIP LOCKED<br/>+ INSERT job_attempts"]
        Renew["Lease Manager<br/>renewal every 20s<br/>conditional on lease_token"]
        Reap["Recovery Loop<br/>every 10s<br/>expired leases to worker_lost"]
        Exec["Executor<br/>asyncio.wait_for(handler, timeout)<br/>classify retryable vs permanent"]
        Ack["Ack Manager<br/>conditional UPDATE on<br/>lease_token + locked_by"]
        Reg["Task Registry<br/>@registry.task(name=...)"]
        Sched["Scheduler loop<br/>scheduled/retry_scheduled to queued<br/>writes outbox event"]
        Relay["Outbox Relay<br/>claims SKIP LOCKED · publishes<br/>releases locks on Redis loss"]
        Cons["Redis Consumer<br/>XREADGROUP to wake_event"]
        HB["Heartbeat loop<br/>workers.last_heartbeat_at · 20s"]
        MetricsSRV["Metrics HTTP server<br/>:9090/metrics"]

        Cons -.->|"wake_event"| Claim
        Claim --> Exec
        Claim --> Renew
        Exec --> Reg
        Ack --> DB
        Reap --> DB
        Sched --> DB
        Relay --> Redis
        HB --> DB
    end

    subgraph Monitoring["Monitoring stack"]
        direction TB
        Prom["Prometheus :9092<br/>scrape every 15s<br/>6 alert rules"]
        Graf["Grafana :3002<br/>auto-provisioned dashboard"]
        Prom --> Graf
    end

    Curl -->|"POST /api/v1/jobs"| Auth
    SDK -.->|"TaskForgeClient"| Auth
    Browser --> Pages

    JobSvc -->|"BEGIN / INSERT job / INSERT outbox / COMMIT"| T_Jobs
    JobSvc --> T_Outbox
    DLSvc --> T_DLQ
    StatsEP --> T_Jobs
    StatsEP --> T_Workers
    StatsEP --> T_Queues
    EventsEP --> T_Attempts

    T_Outbox -.->|"unpublished rows"| Relay
    Streams -.-> Cons
    Claim -->|"claim + attempt insert"| T_Jobs
    Claim --> T_Attempts
    Ack --> T_Jobs
    Ack --> T_Attempts
    Ack -->|"on exhaustion"| T_DLQ
    Reap --> T_Attempts
    Reap -->|"retry or dead_letter"| T_Jobs
    Sched --> T_Outbox

    Prom -.->|"scrape /api/v1/metrics"| MetricsEP
    Prom -.->|"scrape :9090/metrics"| MetricsSRV
```

### Job lifecycle (state machine)

```mermaid
stateDiagram-v2
    [*] --> scheduled: submit with future scheduled_at
    [*] --> queued: submit immediate

    scheduled --> queued: scheduler promotes<br/>scheduled_at lte now()
    scheduled --> cancelled: POST /jobs/{id}/cancel

    queued --> running: worker claim<br/>FOR UPDATE SKIP LOCKED
    queued --> cancelled: POST /jobs/{id}/cancel

    running --> succeeded: handler returns dict<br/>(lease_token matches)
    running --> retry_scheduled: retryable error<br/>AND attempts lt max_attempts
    running --> dead_lettered: permanent error<br/>OR attempts gte max_attempts
    running --> retry_scheduled: lease expired (worker crash)<br/>AND attempts lt max_attempts
    running --> dead_lettered: lease expired<br/>AND attempts gte max_attempts

    retry_scheduled --> queued: scheduler promotes<br/>scheduled_at lte now()
    retry_scheduled --> cancelled: POST /jobs/{id}/cancel

    succeeded --> [*]
    dead_lettered --> [*]
    cancelled --> [*]

    note right of running
        Running jobs cannot be cancelled in v1.
        Cooperative cancellation of arbitrary
        async code is out of scope.
    end note

    note right of dead_lettered
        Inserts dead_letter_entries row in the
        same transaction as the job update.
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
    participant Rd as Redis Streams
    participant W as Worker
    participant H as Handler

    P->>A: POST /api/v1/jobs
    A->>A: validate · fingerprint payload
    A->>DB: BEGIN
    A->>DB: INSERT jobs (status='queued')
    A->>DB: INSERT outbox_events (published_at=NULL)
    A->>DB: COMMIT
    A-->>P: 202 Accepted {job_id}

    Note over DB,R: Relay poll: 500ms
    R->>DB: SELECT outbox rows<br/>FOR UPDATE SKIP LOCKED
    R->>R: lease 30s
    R->>Rd: XADD taskforge:dispatch:default
    R->>DB: UPDATE outbox SET published_at=now()

    Rd-->>W: XREADGROUP notification
    W->>W: wake_event.set()

    W->>DB: BEGIN<br/>UPDATE jobs SET status='running',<br/>lease_token=..., attempts+=1,<br/>locked_until=now()+60s<br/>WHERE id IN (candidate FOR UPDATE SKIP LOCKED)
    W->>DB: INSERT job_attempts (running)
    W->>DB: COMMIT
    W->>W: bind_job_context + start renewal task

    W->>H: handler(payload) with asyncio.wait_for
    H-->>W: result dict

    W->>DB: BEGIN<br/>UPDATE jobs SET status='succeeded',<br/>result=..., completed_at=now()<br/>WHERE lease_token=... AND status='running'<br/>UPDATE job_attempts SET status='succeeded'<br/>COMMIT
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

    Note over W,H: Attempt 1 of 3
    W->>H: handler(payload)
    H-->>W: raise RuntimeError
    W->>W: classify: retryable=true
    W->>DB: BEGIN<br/>SELECT attempts, max_attempts FOR UPDATE<br/>attempts(1) lt max(3) to retry
    W->>DB: UPDATE jobs SET status='retry_scheduled',<br/>scheduled_at=now()+backoff (jittered)
    W->>DB: UPDATE job_attempts SET status='failed'
    W->>DB: COMMIT

    Note over S: Scheduler loop (1s tick)
    S->>DB: UPDATE jobs SET status='queued'<br/>WHERE status IN ('scheduled','retry_scheduled')<br/>AND scheduled_at lte now()
    S->>DB: INSERT outbox_events (job.available)

    Note over W,H: Attempt 2 of 3 - same cycle repeats

    Note over W,DLQ: Attempt 3 of 3 - retries exhausted
    W->>H: handler(payload)
    H-->>W: raise RuntimeError
    W->>DB: BEGIN<br/>attempts(3) gte max(3) to DLQ
    W->>DB: UPDATE jobs SET status='dead_lettered',<br/>completed_at=now()
    W->>DB: UPDATE job_attempts SET status='failed',<br/>error_type · error_message · traceback
    W->>DLQ: INSERT dead_letter_entries<br/>(failure_reason, final_error_type)
    W->>DB: COMMIT
```

### Worker crash recovery (INV-09)

```mermaid
sequenceDiagram
    autonumber
    participant W1 as Worker 1
    participant H as Handler
    participant DB as PostgreSQL
    participant L as Lease renewal
    participant W2 as Worker 2
    participant Reap as Recovery loop

    W1->>DB: claim job, status=running<br/>locked_until=now()+60s
    W1->>L: start renewal task (20s)
    W1->>H: handler(payload)
    H-->>W1: os._exit(1) - process dies
    Note over W1: process terminated
    Note over L: renewal task dies with process

    Note over DB: locked_until passes (60s from claim)
    Note over W2,Reap: another worker is running recovery loop every 10s
    Reap->>DB: SELECT ... WHERE status='running'<br/>AND locked_until lt now()
    Reap->>DB: BEGIN<br/>UPDATE job_attempts SET status='worker_lost',<br/>error_type='worker_lost'<br/>UPDATE jobs SET status='retry_scheduled',<br/>scheduled_at=now()+backoff<br/>INSERT audit_logs (action='worker_lost')<br/>COMMIT

    Note over DB: scheduled_at passes
    W2->>DB: scheduler promotes to queued
    W2->>DB: claim (same SKIP LOCKED logic)
    W2->>H: handler(payload) - attempt 2
    H-->>W2: returns dict
    W2->>DB: status=succeeded, attempts=2
```

### Invariants protected by code

| Invariant | Where enforced |
|---|---|
| INV-01 Job accepted only after commit | `services/job_service.py` (transactional outbox) |
| INV-02 Postgres authoritative | Every worker claim/ack goes through Postgres |
| INV-03 No two valid leases | `workers/claim_manager.py` uses `FOR UPDATE SKIP LOCKED` |
| INV-04 Only current lease token acks | `workers/ack_manager.py` conditional UPDATE on `lease_token + locked_by` |
| INV-05 Every attempt recorded | `workers/claim_manager.py` inserts `job_attempts` in claim transaction |
| INV-06 Attempt + state change transactional | `record_success/failure` and `recovery._recover_one` in one commit each |
| INV-07 Terminal jobs not claimable | Claim SQL filters `status='queued'` |
| INV-08 Duplicate dispatch no dup ownership | Postgres `status='queued'` predicate |
| INV-09 Expired leases recovered | `workers/recovery.py` reaper + `workers/lease_manager.py` renewal |
| INV-10 Redis outage does not destroy committed jobs | `broker/relay.py` releases locks on connection loss |
| INV-11 Idempotency dedupes | Partial unique index `(tenant_id, idempotency_key)` + fingerprint check |
| INV-12 Every query tenant-scoped | `core/security.py::require_tenant` + every repository `WHERE` |

---

## Testing

### Automated tests

**Three tiers**, each independently runnable:

```bash
# 1. Unit only — no database, no chaos
docker compose exec backend pytest -q -m "not integration and not chaos"

# 2. Integration only — needs Postgres + Redis (via docker compose)
docker compose exec backend pytest -q -m "integration and not chaos"

# 3. Chaos only — from HOST, needs `docker compose up -d` running
cd backend
python3 -m venv /tmp/chaos-venv && source /tmp/chaos-venv/bin/activate
pip install -q pytest pytest-asyncio httpx
pytest tests/chaos/ -v -p no:cacheprovider
```

Or, all in one (chaos tests skip automatically inside the container):

```bash
docker compose exec backend pytest -q     # → 43 passed, 2 skipped
```

**Total: 45 backend tests** (31 unit + 12 integration + 2 chaos) + 20 SDK tests.

**Backend unit** (`backend/tests/unit/`) — 4 files, 31 tests:
- `test_retry_policy.py` — backoff computation, jitter bounds, cap, defaults
- `test_idempotency.py` — fingerprint determinism, dict-order invariance, uniqueness
- `test_error_classification.py` — retryable vs permanent via real executor
- `test_payload_validation.py` — task-name regex, priority, timeout, retry policy bounds

**Backend integration** (`backend/tests/integration/`) — 5 files, 12 tests,
marked `@pytest.mark.integration`, require live Postgres:
- `test_claim_semantics.py` — INV-03 (concurrent claims), INV-04 (stale lease token), INV-08 (duplicate dispatch)
- `test_tenant_isolation.py` — INV-12: `get_job`, `list_jobs`, `cancel_job` all reject cross-tenant
- `test_tenant_isolation_adversarial.py` — INV-12 under adversarial shapes
- `test_outbox_duplicate.py` — INV-08: duplicate outbox rows → single claim; idempotent submit → single outbox row
- `test_reaper_expiry.py` — INV-09 via forced lease expiry

**Backend chaos** (`backend/tests/chaos/`) — 2 files, 2 tests, marked
`@pytest.mark.chaos`, require host-side `docker compose` control:
- `test_redis_outage.py` — INV-10: real stop/start of Redis
- `test_worker_crash.py` — INV-09 via `crash_self` handler (os._exit(1) mid-execution)

Chaos tests auto-skip inside the backend container (detected via `/.dockerenv`). They only depend on `pytest + httpx` on the host — no `asyncpg` build required.

**SDK** (`sdk/tests/`) — 2 files, 20 tests:
- `test_client.py` — 16 tests via `httpx.MockTransport`
- `test_registry.py` — 4 tests for decorator forms

### Continuous integration

`.github/workflows/test.yml` runs on every push to `main` and every PR:

| Job | What it does |
|---|---|
| `sdk` | `pip install -e ./sdk` + `pytest -q` (20 tests) |
| `full-stack` | `docker compose up -d` → migrate → unit (31) → integration (12) → chaos (2) from host |

Live status: [![test](https://github.com/Olufemooshegs/taskforge/actions/workflows/test.yml/badge.svg)](https://github.com/Olufemooshegs/taskforge/actions/workflows/test.yml)

### Coverage by invariant

| Invariant | Verified by |
|---|---|
| INV-03 (no two valid leases) | `test_claim_semantics.py::test_concurrent_claims_exactly_one_wins` |
| INV-04 (lease token fencing) | `test_claim_semantics.py::test_stale_lease_token_cannot_ack` |
| INV-08 (duplicate dispatch) | `test_claim_semantics.py`, `test_outbox_duplicate.py` |
| INV-09 (expired leases recovered) | `test_reaper_expiry.py` (simulated) + `test_worker_crash.py` (real crash) |
| INV-10 (Redis outage doesn't lose jobs) | `test_redis_outage.py` (real stop/start) |
| INV-12 (tenant-scoped queries) | `test_tenant_isolation.py` + `test_tenant_isolation_adversarial.py` |

INV-01, INV-02, INV-05, INV-06, INV-07, INV-11 are structural (transaction boundaries and SQL predicates) and indirectly verified by every passing integration test.

---

## Configuration

All configuration via environment variables. See `.env.example` for the full list.

| Variable | Default | Purpose |
|---|---|---|
| `API_KEY` | `dev-api-key-change-me` | API auth. **Change in production.** |
| `TENANT_ID` | `00000000-...-0001` | Seeded dev tenant (must match DB) |
| `DATABASE_URL` | `postgresql+asyncpg://...` | Async DB URL |
| `REDIS_URL` | `redis://localhost:6381/0` | Redis URL |
| `WORKER_CONCURRENCY` | `10` | Max in-flight jobs per worker |
| `LEASE_DURATION_SECONDS` | `60` | Job lease TTL |
| `HEARTBEAT_INTERVAL_SECONDS` | `20` | Worker heartbeat + lease renewal interval |
| `RECOVERY_SCAN_INTERVAL_SECONDS` | `10` | Lease reaper scan interval |

**Ports are remapped to avoid conflicts** with other local projects: Postgres host `5434`, Redis host `6381`, backend `8000`, dashboard `3001`, worker Prometheus `9091` (container `9090`), Prometheus server `9092`, Grafana `3002`.

---

## Implemented features (v1 MVP)

**Submission and API**
- ✅ Durable job submission with transactional outbox (INV-01, INV-11)
- ✅ Idempotency keys — dedupe on same payload, 409 on mismatch
- ✅ Cursor pagination, status/queue/task filters
- ✅ Request-ID middleware, consistent error envelope
- ✅ Tenant scoping on every query (INV-12)
- ✅ `POST /jobs/{id}/cancel` for queued/scheduled/retry_scheduled jobs
- ✅ `/stats` overview endpoint (with status_vein + throughput_60s)
- ✅ `/events/recent` for live-activity feeds
- ✅ `/dead-letters` inspection endpoints

**Worker and execution**
- ✅ Atomic claim via `FOR UPDATE SKIP LOCKED` (INV-03 verified under 3-worker load)
- ✅ Explicit task registry with `@registry.task(name=...)`
- ✅ Bounded-concurrency async worker (`WORKER_CONCURRENCY`)
- ✅ Per-job timeout (`asyncio.wait_for`)
- ✅ Full attempt history — one row per claim (INV-05)
- ✅ Conditional ack — only current lease token can write (INV-04)
- ✅ Error classification (retryable vs permanent)
- ✅ Exponential backoff + full jitter (unit-tested)
- ✅ Retry scheduling → `retry_scheduled` → scheduler promotes to `queued`
- ✅ Dead-letter on exhaustion with `dead_letter_entries` row
- ✅ Worker heartbeats (20s)
- ✅ **Lease renewal** — periodic `locked_until` extension while handler runs
- ✅ **Lease reaper** — recovers jobs with expired leases
- ✅ **Worker crash recovery** — verified end-to-end via `crash_self` handler
- ✅ Docker `restart: on-failure:5` on worker service
- ✅ Graceful worker shutdown (`stop_grace_period: 60s`)

**Dispatch and reliability**
- ✅ Outbox relay (SKIP LOCKED, batch publish, lock release on Redis loss — INV-10)
- ✅ Redis Streams dispatch (notifications only, no payloads)
- ✅ Consumer with XREADGROUP + immediate ack
- ✅ PostgreSQL polling fallback (verified: jobs process with Redis down)

**Dashboard**
- ✅ Overview page: live throughput sparkline, status vein, asymmetric stat cards, queues, recent failures, live events rail
- ✅ Jobs list: dark monospace table, status filter chips, queue/task-name filters, cursor pagination
- ✅ Job detail: attempt timeline with per-attempt error + expandable traceback, cancel button
- ✅ Server-side API proxy (API key never reaches the browser)
- ✅ Live polling (3s overview / 2s detail)

**SDK**
- ✅ `TaskForgeClient` — async client with enqueue, get, list, iter, cancel, wait_for, queues, health
- ✅ `TaskRegistry` — framework-agnostic handler registration with three decorator forms
- ✅ Typed error hierarchy mapping HTTP statuses
- ✅ Published to PyPI (`pip install taskforge-sdk`)
- ✅ Runnable quickstart against live backend

**Testing**
- ✅ 31 unit tests (retry policy, idempotency, error classification, payload validation)
- ✅ 12 integration tests (INV-03, INV-04, INV-08, INV-09, INV-12)
- ✅ 2 chaos tests (INV-09 via real worker crash, INV-10 via real Redis stop/start)
- ✅ 20 SDK tests
- ✅ GitHub Actions CI running all tiers on every push

**Observability**
- ✅ Prometheus `/metrics` endpoint on backend (`:8000/api/v1/metrics`)
- ✅ Prometheus `/metrics` on worker (`:9090` in container, published as `9091` on host)
- ✅ Counters for submission/outcome/retry/DL; histograms for queue-wait and execution-duration
- ✅ Gauges for queue depth, live workers, outbox backlog
- ✅ Structured log correlation — `[job= a= w=]` prefix on every line during a job's lifecycle
- ✅ Bounded label cardinality (`job_id`, `worker_id` never used as labels)

**Monitoring stack**
- ✅ Prometheus server in compose (`:9092`), scrapes backend + worker every 15s
- ✅ 6 alert rules: WorkerScrapeDown, NoLiveWorkers, QueueStuck, OutboxBacklog, HighQueueWait, HighDLQRate
- ✅ Grafana in compose (`:3002`), anonymous viewer, auto-provisioned datasource + dashboard
- ✅ 8-panel TaskForge dashboard (throughput, success rate, workers, outbox, queue-wait percentiles, exec percentiles, jobs by outcome, queue depth)
- ✅ Dashboard queries tuned for sparse dev traffic (`increase()` over `rate()`, `max()` for gauge disambiguation)

---

## Planned features

| # | Item | Notes |
|---|---|---|
| 1 | **Alertmanager delivery** | Rules evaluate and show firing alerts at `/alerts`, but no Alertmanager service in compose yet. Delivery to Slack/PagerDuty is downstream config. |
| 2 | **Manual retry from `failed` state** | `POST /jobs/{id}/retry`. Currently `failed` is defined but no API action produces it. |
| 3 | **Dead-letter replay** | `POST /dead-letters/{id}/replay`. Row + inspection exist; replay action doesn't. |
| 4 | **Dead-letter dashboard page** | API exists. UI page not built. |
| 5 | **Weighted fair scheduling** | Spec §10. Currently strict priority. |
| 6 | **SSE live updates in dashboard** | Replaces 2-3s polling. |
| 7 | **k6 benchmark report** | Spec §15. |
| 8 | **Rate limiting** | Spec §14. |
| 9 | **Queue-level `max_concurrency` enforcement** | Column exists, worker doesn't honor per-queue caps. |
| 10 | **`XAUTOCLAIM` for pending dispatch messages** | Spec §3.3 explicitly deferred. |
| 11 | **OpenTelemetry tracing** | Low priority — needs a trace backend (Jaeger/Tempo) to be visible. Metrics + logs cover the same operational ground for v1. |
| 12 | **SDK: batch enqueue** | Submit N jobs in one HTTP call. |
| 13 | **SDK: sync client** | Currently async-only. |

---

## Known limitations

Documented honestly per spec §0 and §20.

1. **Strict priority, not weighted fairness.** Spec §10 target is weighted fair scheduling. MVP uses strict priority — a high-priority flood starves low-priority work.

2. **`failed` status is defined but never written.** All failure paths route to `retry_scheduled` or `dead_lettered`. `POST /jobs/{id}/retry` is planned.

3. **`XAUTOCLAIM` not implemented.** Consumer acks immediately after waking claim loop; if wake is lost, PostgreSQL polling picks up the job within 1s.

4. **Dead-letter replay endpoint not wired.** `dead_letter_entries` rows exist and are queryable. Replay action is planned.

5. **Dashboard is polling, not SSE.** 2-3s interval. Spec §13 explicitly allows this for MVP.

6. **`next@14.2.18` CVE (2025-12-11).** npm warns on this version. Post-deadline upgrade pending. Upgrade to patched `14.2.x` or `15.x` before any deployment.

7. **Local Python is 3.14; backend container uses 3.12-slim.** All backend Python runs inside the container. SDK runs on host Python 3.10+. Chaos tests run from a host venv with only `pytest + httpx` — no `asyncpg` build required.

8. **`metadata` column renamed to `extra_data`** in `audit_logs`. SQLAlchemy reserves `metadata` on declarative models.

9. **Task handlers are I/O-bound only.** CPU-bound handlers block the event loop (per spec §8). Process-pool extension deferred.

10. **SDK is async-only.** No sync client wrapper. Also missing: batch enqueue, client-side retries, CLI. See [`sdk/README.md`](./sdk/README.md#whats-not-here-yet).

11. **Alert delivery is not wired.** Prometheus evaluates six rules and shows firing alerts at `http://localhost:9092/alerts`, but no Alertmanager service is included in compose. Alert routing to Slack/PagerDuty is a downstream config decision — the alerts exist and can be delivered to any Alertmanager endpoint.

12. **Backend access logs don't carry the `[job= a= w=]` prefix.** Only the worker does. The backend's uvicorn logger would need a FastAPI middleware to bind context per-request; deferred — worker-side correlation is where the debug value is highest.

---

## Repository layout

```
taskforge/
├── backend/                    FastAPI + worker + engine
│   ├── app/
│   │   ├── api/v1/             health · jobs · queues · dead-letters · stats · events · metrics
│   │   ├── core/               config · errors · security
│   │   ├── db/                 session · base
│   │   ├── monitoring/         metrics.py · logging.py (Prometheus + contextvars)
│   │   ├── domain/
│   │   │   ├── enums.py        JobStatus · Priority · WorkerStatus · ...
│   │   │   └── policies/       retry (backoff+jitter) · idempotency (fingerprint)
│   │   ├── broker/             publisher · relay (outbox) · consumer (streams)
│   │   ├── workers/            runtime · claim_manager · lease_manager · recovery ·
│   │   │                       executor · ack_manager · handlers · registry
│   │   ├── models/             8 SQLAlchemy models
│   │   ├── repositories/       job · queue · outbox
│   │   ├── schemas/            Pydantic request/response
│   │   └── services/           job_service · dead_letter_service
│   ├── migrations/             Alembic
│   └── tests/
│       ├── unit/               31 tests
│       ├── integration/        12 tests
│       └── chaos/              2 tests
├── dashboard/                  Next.js 14 (App Router) + Tailwind
│   ├── app/                    / · /jobs · /jobs/[id]
│   │   └── api/tf/[...path]/   server-side API-key proxy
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
│   └── workflows/test.yml      CI (sdk + full-stack jobs)
├── benchmarks/                 (reserved: k6 scripts, reports)
├── docs/                       architecture.md, reliability.md
├── docker-compose.yml
├── .env.example
├── Makefile
└── README.md                   (this file)
```

---

## Makefile shortcuts

```bash
make help              # list all commands
make up                # start postgres + redis only
make up-all            # start full stack
make down              # stop everything (keeps volumes)
make ps                # show service status
make migrate           # run alembic upgrade head
make test              # run backend pytest
make lint              # ruff check
make logs              # tail backend logs
make logs-worker       # tail worker logs
make logs-dashboard    # tail dashboard logs
make shell-db          # psql into taskforge DB
make shell-redis       # redis-cli into taskforge redis
```

---

## Contact / source

**Source:** https://github.com/Olufemooshegs/taskforge
**PyPI:** https://pypi.org/project/taskforge-sdk/

Single-tenant dev instance. All local. See `docs/architecture.md` for the full design spec, `docs/reliability.md` for invariant-by-invariant verification.
