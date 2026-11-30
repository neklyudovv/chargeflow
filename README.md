# chargeflow

![Python](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)
![Django](https://img.shields.io/badge/Django-6.0.9-092E20?logo=django&logoColor=white)
![DRF](https://img.shields.io/badge/DRF-3.18-A30000?logo=django&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white)
![Celery](https://img.shields.io/badge/Celery-5.5-37814A?logo=celery&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-7-DC382D?logo=redis&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-336791?logo=postgresql&logoColor=white)
![ClickHouse](https://img.shields.io/badge/ClickHouse-26.9-FFCC01?logo=clickhouse&logoColor=black)
![pytest](https://img.shields.io/badge/pytest-8.3-0A9EDC?logo=pytest&logoColor=white)

![CI](https://github.com/neklyudovv/chargeflow/actions/workflows/ci.yml/badge.svg)
![coverage](https://img.shields.io/badge/coverage-85%25-brightgreen)

Chargeflow is a self-hosted subscription billing engine. Its Django billing core manages plans, subscriptions, invoices and payments, while an isolated FastAPI and ClickHouse service provides payment analytics through direct authenticated APIs.

## Table of Contents

* [Technologies](#technologies)
* [Solution Overview](#solution-overview)
* [Architecture Highlights](#architecture-highlights)
* [API Endpoints](#api-endpoints)
* [Installation and Launch](#installation-and-launch)
* [TODO](#todo)

## Technologies

* **Django** - web framework and ORM
* **Django REST Framework** - REST API layer (ViewSets, serializers)
* **PostgreSQL** - database
* **Docker** - containerized deployment via docker-compose
* **Celery + Redis** - background task processing and scheduled billing runs (dunning)
* **Github Actions** - CI
* **drf-spectacular** - OpenAPI 3 schema and interactive Swagger / Redoc docs
* **Pytest** (+ pytest-django, pytest-cov) - integration and unit testing
* **Token & API-key auth** - user sessions and service-to-service access
* **FastAPI + ClickHouse** - isolated analytics API and deduplicated read model

## Solution Overview

Chargeflow keeps billing as a **modular Django monolith**. Domain apps call each other's services directly and Celery runs external I/O and schedules. Analytics is a separate reporting service fed by committed billing facts:

* Define **plans** with pricing and billing intervals (day / week / month / year)
* Manage the **subscription lifecycle** through an explicit state machine
* **Invoices are generated automatically** when a subscription is created, activated or renewed, not by an endpoint
* **Payments** are attempted through a provider gateway by background workers and reconciled through idempotent webhooks
* **Failed payments are retried automatically** by a scheduled Celery beat dunning job
* **Synchronous core** - a state change and its consequences are direct service calls in one transaction under row locks; only the charge is handed to a Celery worker, after the commit
* **Multi-tenant** by design - every request is scoped to an organization
* **Analytics isolation** - the consumer and API do not import Django or read PostgreSQL

## Architecture Highlights

The project follows a clean, layered structure with a strict separation of concerns. Each domain app owns its own vertical slice - domain, application, and API layers - which keeps business rules independent of the framework and easy to test. Services call each other in one direction (subscriptions -> invoices, payments -> invoices and subscriptions), so the dependencies stay visible.

### 1. Domain apps

The Django apps have the following responsibilities.
* `accounts` holds users, organizations, customers, and API keys.
* `plans` defines the available plans and their pricing.
* `subscriptions` and `invoices` each drive their own state machine — one for the subscription lifecycle, one for invoice states.
* `payments` handles payment attempts and incoming provider webhooks.
* `events` stores the organization event log and relays it to Redis Streams.

### 2. Synchronous core

State changes are direct service calls inside one `@transaction.atomic` block, each row re-read under `select_for_update()`. Creating, activating or renewing a subscription generates its invoice in the same transaction; a charge result is applied by `PaymentService.settle` (attempt -> invoice -> subscription) and a cancellation closes the open invoices.

Services write external billing events to the outbox in the transaction that changes the subscription, invoice or payment. The organization event log can show a committed change even while Redis is offline.

Each v1 outbox event is archived in the same transaction as an immutable analytics fact. The relay publishes the original event identity to the dedicated `redis_events` stream. The analytics consumer inserts it idempotently into ClickHouse; all metric queries read deduplicated facts. Core billing transactions commit independently of analytics. Scheduled relay and reconciliation work performs external I/O in the batch worker and may wait up to its configured bounded timeouts during an analytics outage.

### 3. Background Jobs (Celery + Redis)

Celery is for external I/O and the schedule. `charge_invoice` runs on the `io` queue and is handed to the worker with `transaction.on_commit` when an invoice is issued, so it never sees a rolled-back state. The beat cycles run on the `batch` queue and call the same services:

* `publish_outbox` delivers pending billing events after commit and every five seconds when `REDIS_EVENTS_URL` is set
* `prune_outbox` removes rows published more than seven days ago only after webhook and notification fanout are processed and linked webhook logs are gone
* `sweep_notifications` prepares customer email from committed billing facts and hands pending work to an isolated notification worker
* `prune_notifications` removes terminal notification logs after seven days while preserving pending work
* `run_dunning` retries on days 1, 3 and 7 after the first failure; a failed final retry cancels the subscription for `non_payment`
* `run_renewals` rolls expired subscriptions into the next period
* `run_trial_activations` activates trials that have ended
* `reconcile_stuck` resumes abandoned PENDING attempts and re-hands issued invoices with no attempt after ten minutes

Tasks retry transient database errors with backoff and are idempotent: a unique-per-period constraint on invoices, state guards under the lock, and separate client and provider idempotency keys on payment attempts.

### 4. Payment gateway

Chargeflow currently ships only a durable mock gateway; it does not connect to a real processor. Customers may hold optional provider customer and payment-method tokens, but Chargeflow accepts no raw card fields.

Charging has three phases: commit or recover a `PENDING` attempt and snapshot its amount, currency and provider tokens; call the gateway without an open database transaction or row lock; then settle in a new transaction under subscription, invoice and attempt locks. `PaymentService.attempt` and `PaymentService.charge_issued` reject callers already inside an atomic block. An ambiguous transport failure leaves the attempt pending, and `reconcile_stuck` retries the same immutable provider request and key unless it is already flagged for manual reconciliation. The mock stores a one-way request fingerprint and its result separately, so replay returns the first result even after a process restart or a failure-rate change without duplicating provider tokens in the receipt ledger.

Provider webhooks use the same settlement path. The request is JSON with this shape:

```json
{
  "provider": "mock",
  "provider_event_id": "evt_123",
  "event_type": "payment.updated",
  "payload": {
    "payment_attempt_id": 42,
    "status": "success",
    "provider_charge_id": "mock_123"
  }
}
```

Send `X-Webhook-Signature: t=<unix>,v1=<hex>` where the hex value is HMAC-SHA256 over `<unix>.<raw request bytes>` using `WEBHOOK_SECRET`. Timestamps more than 300 seconds in the past or future, malformed signatures, non-JSON requests, unknown providers, invalid attempt IDs and statuses are rejected. Events are deduplicated by provider and provider event ID; the first committed payload wins. A well-formed event for an unknown payment is acknowledged and retained without changing billing state. Retry deliveries with the same `provider_event_id` and a fresh signed timestamp; body-only signatures are no longer accepted.

Redis is the broker, `celery_worker` consumes the `io` and `batch` queues, `webhook_worker` consumes only outbound webhook work, `notification_worker` consumes only email work, and `celery_beat` schedules the cycles. Inline tasks are available only when explicitly enabled in DEBUG mode; normal deployments require a broker and workers.

### 5. Domain Layer (`domain/`)

Entities and state-machine transition tables. Illegal state changes are impossible by construction: every transition goes through `model.transition_to(new_state)`, which raises `InvalidStatusTransition` on an illegal move.

### 6. Application Layer (`application/services.py`)

Orchestration and use cases. Services wrap their work in `@transaction.atomic` and call the services of the apps they depend on - keeping the API layer thin and the business rules in one place.

### 7. API Layer (`api/`)

Built on **Django REST Framework**: ViewSets, serializers, and routing. This layer is a thin adapter between HTTP and the services, plus authentication and org resolution.

### 8. State Machines

* **Subscription:** `TRIAL -> ACTIVE -> OVERDUE -> CANCELED`
* **Invoice:** `DRAFT -> ISSUED -> PAID | FAILED | OVERDUE | CANCELED` (with `FAILED -> ISSUED` retry)

### 9. Multi-tenancy

Every authenticated request resolves an organization (API key -> `X-Organization-Id` header -> implicit single org), and **all querysets are scoped to it**, so tenants can never read each other's data.

### 10. Docker Environment

`docker-compose` runs the following services:

* `backend` - Django application (gunicorn)
* `db` - PostgreSQL
* `redis` - Celery broker
* `celery_worker` - background task worker
* `webhook_worker` - isolated outbound webhook worker
* `notification_worker` - isolated customer email worker
* `celery_beat` - scheduler
* `redis_events` - persistent AOF Redis Stream with `noeviction`
* `analytics-migrate` - one-shot ClickHouse schema migration
* `analytics-consumer` - Redis Stream consumer
* `analytics-api` - FastAPI on loopback port `${ANALYTICS_PORT:-8100}`
* `clickhouse` - analytics read model with the built-in `/ui` on loopback port `${CLICKHOUSE_HTTP_PORT:-8123}`

## API Endpoints

The public business API is versioned under `/api/v1/`.

- Swagger: `/api/docs/`
- ReDoc: `/api/redoc/`
- Downloadable schema: `/api/schema/` (JSON: `/api/schema/?format=json`)
- Committed OpenAPI 3.1 contract: [`openapi.yaml`](openapi.yaml)
- Public liveness probe: `GET /health/` → `{"status":"ok"}`

| Resource | Routes |
|---|---|
| Authentication | `POST /api/v1/auth/register/`, `POST /api/v1/auth/login/` |
| Current account | `GET /api/v1/me/` |
| Organizations | `GET`, `POST /api/v1/organizations/` |
| API keys | `GET`, `POST /api/v1/api-keys/`; `DELETE /api/v1/api-keys/{id}/` |
| Team | `GET /api/v1/members/`; `GET`, `POST /api/v1/invitations/`; `POST /api/v1/invitations/accept/` |
| Customers | `GET`, `POST /api/v1/customers/`; `GET`, `PATCH /api/v1/customers/{id}/` |
| Plans | `GET`, `POST /api/v1/plans/`; `GET`, `PATCH`, `DELETE /api/v1/plans/{id}/` |
| Subscriptions | `GET`, `POST /api/v1/subscriptions/`; `GET /api/v1/subscriptions/{id}/`; `POST .../{id}/activate/`, `.../{id}/renew/`, `.../{id}/cancel/` |
| Invoices | `GET /api/v1/invoices/`, `GET /api/v1/invoices/{id}/` |
| Payments | `GET`, `POST /api/v1/payment-attempts/`; `GET /api/v1/payment-attempts/{id}/` |
| Billing event log | `GET /api/v1/events/` |
| Provider events | `POST /api/v1/webhooks/payments/` |
| Analytics token | `POST /api/v1/analytics/token/` |

Requests and responses use JSON. Lists return `{next, previous, results}` with
opaque cursors; the default page size is 25, and `page_size` accepts 1–100.
Errors use `{code, message, fields}`. Money is a decimal string with its currency;
timestamps use ISO 8601 with a timezone. Use the documented trailing slashes.

User tokens use `Authorization: Token <token>`; service keys use
`Authorization: Bearer cf_<key>`. A user with several memberships selects a
project through `X-Organization-Id`. Service keys remain bound to their project.
Registration creates a user; create an organization separately to obtain its
initial API key.

## Installation and Launch

Python 3.12, PostgreSQL 16 and Redis 7 are supported. PostgreSQL is required in every environment; there is no SQLite fallback.

```bash
git clone https://github.com/neklyudovv/chargeflow.git
cd chargeflow
cp .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"
```

Generate a separate value for each of `DJANGO_SECRET_KEY`, `WEBHOOK_SECRET`, `POSTGRES_PASSWORD`, `ANALYTICS_JWT_SECRET`, `CLICKHOUSE_PASSWORD`, `CLICKHOUSE_READ_PASSWORD` and `CLICKHOUSE_ANALYST_PASSWORD`, and fill them in `.env`. The JWT secret must be at least 32 bytes and is passed only to the backend token issuer and analytics API verifier. Analytics migration and consumer processes do not receive it, and every analytics container uses an explicit environment allowlist rather than inheriting core application secrets. Keep `CLICKHOUSE_USERNAME`, `CLICKHOUSE_READ_USERNAME` and `CLICKHOUSE_ANALYST_USERNAME` distinct. `ANALYTICS_PORT` and `CLICKHOUSE_HTTP_PORT` select the loopback host ports for those two interfaces. Empty required secrets and known placeholders are rejected. Set `DJANGO_ALLOWED_HOSTS` for the deployment. `PAYMENT_FAILURE_RATE` controls the mock provider; it defaults to zero and Compose does not override it.

Analytics request throttling and ClickHouse query ceilings use `ANALYTICS_THROTTLE_PER_MINUTE` and the three `ANALYTICS_QUERY_MAX_*` settings in `.env.example`. The consumer heartbeat path defaults to `/tmp/analytics-consumer-heartbeat`; keep that default under Compose because its health check reads the same path.

```bash
docker compose up --build --wait
```

The billing API and Swagger documentation are at `http://localhost:8000/api/docs/`, the analytics API is at `http://localhost:8100/v1/`, and ClickHouse SQL UI is at `http://localhost:8123/ui`. All published ports are loopback-only; the event stream has no host port. Django migration must finish before the billing processes start, and ClickHouse migration must finish before the analytics API or consumer starts. Health checks exercise each datastore and long-running process. Run one beat instance. Application images run as unprivileged users and contain only runtime dependencies.

For later schema updates, stop the application processes and rerun the one-shot service before restarting them:

```bash
docker compose stop analytics-api analytics-consumer backend celery_worker webhook_worker notification_worker celery_beat
docker compose build
docker compose run --rm migrate
docker compose run --rm analytics-migrate
docker compose up -d --build --wait
```

### Local Python development and tests

Install dependencies in a virtual environment with `pip install -r requirements-dev.txt`. For inline-only local development, start PostgreSQL with `docker compose up -d db` and override the full-stack values copied into `.env`:

```bash
export POSTGRES_HOST=localhost
export DJANGO_DEBUG=True
export CELERY_TASK_ALWAYS_EAGER=True
export CELERY_BROKER_URL=""
export REDIS_THROTTLE_URL=""
export REDIS_EVENTS_URL=""
export CLICKHOUSE_URL=""
export CLICKHOUSE_USERNAME=""
export CLICKHOUSE_PASSWORD=""
export CLICKHOUSE_READ_USERNAME=""
export CLICKHOUSE_READ_PASSWORD=""
export CLICKHOUSE_ANALYST_USERNAME=""
export CLICKHOUSE_ANALYST_PASSWORD=""
export CLICKHOUSE_DATABASE=""
export ANALYTICS_JWT_SECRET=""
export ANALYTICS_REDIS_URL=""
python manage.py migrate
python manage.py runserver
```

Secrets and other database values are read from `.env`. PostgreSQL must allow creating a test database. Inline Celery execution requires both `DJANGO_DEBUG=True` and the explicit `CELERY_TASK_ALWAYS_EAGER=True`; it is never selected just because a broker URL is missing.

```bash
DJANGO_DEBUG=True CELERY_TASK_ALWAYS_EAGER=True pytest
pip-audit -r requirements.txt
```

CI is configured to run PostgreSQL tests with the coverage gate, success and 1/3/7 real-worker billing chains, dependency auditing, analytics service tests, a populated ClickHouse 25.8 to 26.9 upgrade, and a clean 26.9 Compose start. The policy smoke advances only persisted due timestamps; it does not wait seven wall-clock days. The Compose smoke exercises every direct JSON and CSV report, a signed inbound mock-provider webhook and loopback SMTP; it does not verify outbound webhook delivery to a public HTTPS receiver, a real payment provider or external email delivery. Docker exposes PostgreSQL, Redis, the analytics API and ClickHouse HTTP only on the loopback interface for local commands.

### Existing SQLite data

The old `db.sqlite3` file is not deleted or converted automatically. If it contains data you need, keep a backup and use the old revision and its environment to export application data with Django `dumpdata --natural-foreign --natural-primary --exclude contenttypes --exclude auth.permission`. Store the export securely; it contains user information and authentication material. With the new PostgreSQL database migrated, import it using `loaddata` and verify counts and application access before retiring the old database. Do not run both databases as active billing systems.

## TODO

* [x] Background jobs (Celery / Redis) for async billing runs
* [x] Dunning / retry logic for failed payments
* [ ] Real payment provider integration (currently a mock provider)
* [ ] Invoice PDF generation
* [x] Email notifications
* [x] Reporting and analytics API
* [ ] Product analytics UI

## Analytics API and SQL access

Clients exchange either a human token or a read-capable `cf_` project API key through the billing origin. A human with several projects also supplies `X-Organization-Id`; an API key is already bound to its project and cannot select another one.

`POST /api/v1/analytics/token/` accepts no request body. It requires a current project membership or a non-revoked read-scoped project key and returns a short-lived HS256 token with signed `org_id`, `sub`, `role`, `aud=analytics`, `iat` and `exp` claims. The response is `Cache-Control: no-store`; the analytics API derives project scope only from the verified token. Revoking the source credential prevents refresh, while an already issued token remains valid for at most ten minutes.

Exchange the billing credential for a ten-minute analytics JWT, then send that JWT directly to the analytics origin. Credentials stay in authorization headers, never URLs:

```bash
ANALYTICS_JWT=$(curl --fail --silent --request POST \
  --header "Authorization: Bearer $CHARGEFLOW_API_KEY" \
  --header "Content-Type: application/json" \
  http://127.0.0.1:8000/api/v1/analytics/token/ | python -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')

curl --fail --get \
  --header "Authorization: Bearer $ANALYTICS_JWT" \
  --data-urlencode from=2026-01-01 --data-urlencode to=2026-02-01 \
  --data-urlencode currency=USD \
  http://127.0.0.1:8100/v1/overview

curl --fail --get \
  --header "Authorization: Bearer $ANALYTICS_JWT" \
  --data-urlencode from=2026-01-01 --data-urlencode to=2026-02-01 \
  --data-urlencode currency=USD --data-urlencode format=csv \
  --output revenue.csv \
  http://127.0.0.1:8100/v1/revenue/timeseries
```

For a human token, use `Authorization: Token <token>` on the exchange and add `X-Organization-Id` when the user has several memberships. Every analytics endpoint requires `currency`. When dates are omitted, the range independently defaults to the last 30 UTC days. `from` is inclusive, `to` is exclusive, ranges are at most 366 days, and currencies are uppercase three-letter codes. `interval` is `day`, `week` or `month`. `format=json` returns `{currency,from,to,data}`; `format=csv` returns the same selected metric. Unknown parameters, `org_id`, invalid ranges and lowercase currencies are rejected. JWT scope comes only from its signed project claim; the per-project request limit defaults to 60 per minute and fails closed if Redis is unavailable.

The nine analytics resources are:

| Resource | Definition and units |
|---|---|
| `overview` | MRR, collected revenue and ARPU are decimal currency strings; active subscriptions count only `active`, trials count only `trial`; ARPU is MRR divided by distinct recurring customers; sparkline is as-of MRR; churn always covers `[to - 30 days, to)` independently of selected `from` |
| `revenue/timeseries` | `payment.succeeded` amount once per payment, never invoice and payment together; bucket amount and cumulative amount are decimal currency strings |
| `mrr/movement` | normalized MRR deltas for new, churn and reactivation; events outside those buckets carry `movement_type=none`; expansion and contraction are not reported because plan changes do not exist |
| `subscriptions/timeseries` | active, trial, overdue and canceled state at each bucket end, plus new and canceled counts in the bucket |
| `subscriptions/funnel` | trial signup cohorts converted by their first paid-plan activation before `to`; this tracks entry into the paid plan phase, while cash settlement is reported separately; conversion rate is a fraction from 0 to 1 |
| `churn` | lost recurring customers divided by opening recurring customers and lost MRR divided by opening MRR; a customer is lost only when its last recurring subscription is lost; voluntary and non-payment cancellations are separate; zero opening denominators return 0 |
| `payments/health` | actual attempt successes/failures, daily success fraction, decline counts and attempts to successful invoice payment; recovery rate is unique invoices whose first failure is in `[from,to)` and that recover by `to`, divided by all unique invoices in that first-failure cohort; recovered amount sums all `is_recovery` successes inside the selected window even when first failure predates it; latest overdue MRR is at risk |
| `plans/breakdown` | collected revenue, live recurring subscribers and current MRR by plan |
| `cohorts/retention` | subscription signup-month size and month-end retention for subscriptions created inside the exact selected `[from,to)` range; future or unobserved cells are null, and trials are not treated as paid |

All rates are fractions from 0 to 1. All monetary values are decimal strings, never binary floats. MRR normalizes day, week, month and year prices into a monthly amount. MRR and subscription state use facts before `from` to establish the opening state. Currency is always filtered before aggregation; no FX conversion or cross-currency sum is performed. Dates are UTC calendar dates with an inclusive `from` and exclusive `to`. ClickHouse views and SQL queries perform history aggregation; the API does not load raw event history into Python to calculate metrics.

The ClickHouse `/ui` Console uses `CLICKHOUSE_ANALYST_USERNAME` and `CLICKHOUSE_ANALYST_PASSWORD`. This independently credentialed principal is for trusted internal humans and has `SELECT` across the entire analytics database. It is not project-isolated and must never be given to project users or API consumers. Run `docker compose run --rm analytics-migrate` after setting or rotating these credentials; that migration is the canonical account bootstrap.

The analyst profile fixes `readonly=1`, `max_execution_time=3600`, `max_bytes_to_read=268435456` and `max_result_bytes=10485760`. `max_rows_to_read` defaults to and cannot exceed 1,000,000; `max_result_rows` defaults to and cannot exceed 10,000. Console foreground and catalog compatibility settings are constrained to this principal: `add_http_cors_header=1`, `show_data_lake_catalogs_in_system_tables=1`, `database_datalake_require_metadata_access=0`, read-only-changeable `log_comment`, and `skip_unavailable_shards=1`. No optional grants are added for `system.query_log` or `system.clusters`, so those panels remain unavailable. The report API account retains its separate configured ceilings: defaults of 5 seconds, 1,000,000 rows read and 10,000 result rows.

JWT HTTP access is project-scoped. The analyst SQL account spans all projects, the report API account serves only signed project queries, and the writer account is reserved for migrations and the consumer. Keep these trust boundaries separate; only the migration process receives all three ClickHouse credential pairs.

### ClickHouse 25.8 to 26.9 upgrade

Before upgrading, check host and backup-target free space and record per-project and currency row counts, original event IDs, collected revenue and net MRR through an internal SQL account. Stop `analytics-api`, `analytics-consumer` and `clickhouse` before copying a consistent filesystem backup of the complete ClickHouse data directory, including metadata and access configuration. Preserve ownership and permissions; do not copy live server files. Store and verify that backup outside the `clickhouse_data` volume. PostgreSQL remains the billing source of truth, and its analytics ledger/outbox plus the Redis event stream survive analytics downtime, so the billing API and workers may remain available.

Start ClickHouse 26.9 on the existing data only after the backup is complete, run `analytics-migrate`, and compare the same event identities, counts and monetary aggregates exactly. Then start the consumer, wait for its lag and pending count to reach zero, and run `reconcile_analytics`. Start `analytics-api` and verify all direct report endpoints before resuming client use.

Rollback is restore-only: create a separate clean volume, restore the pre-upgrade backup into it, and start ClickHouse 25.8 with configuration compatible with that backup. Never start ClickHouse 25.8 against data already opened by 26.9, never reuse the upgraded volume for rollback, and never remove unrelated volumes or data. Keep the upgraded volume intact until the restored service and PostgreSQL ledger reconciliation are proven.

### Retention, cutover and privacy

PostgreSQL is the billing source of truth. `AnalyticsFact` is an immutable financial-ID ledger retained for the installation lifetime. It contains event identity, project, time, type/version and the billing payload needed for metrics, not customer names, email addresses, credentials or tokens. The operational outbox, terminal webhook attempts and terminal notification rows have their shorter documented retention and may be pruned without removing analytics facts. ClickHouse is a rebuildable read model; Redis Streams is durable transport, not permanent billing history.

The additive upgrade seeds analytics facts from outbox rows still present at migration time. Events already pruned before this upgrade cannot be reconstructed, so analytics before the cutover can be incomplete. Chargeflow does not invent baseline events from mutable current totals. Record the cutover time and disclose that boundary when comparing historical reports.

Backfill replays stored originals directly to the analytics stream, preserving event IDs and timestamps. It creates no outbox rows, billing transitions, customer email or business webhook delivery, and rerunning it is safe:

```bash
docker compose exec backend python manage.py emit_backfill --since 2026-01-01
```

The nightly reconciliation compares bounded per-project, day and currency deduplicated ClickHouse counts and `payment.succeeded` totals with the ledger. It also checks canonical promoted columns against the stored raw envelope, reports drift without payloads or credentials, and re-emits missing or corrupt originals. Run it explicitly after an outage or before accepting a rebuilt read model:

```bash
docker compose exec backend python manage.py reconcile_analytics
```

### DLQ and rebuild operations

The consumer acknowledges a stream entry only after a successful ClickHouse insert. It reclaims stale pending entries after 60 seconds. A malformed or unsupported message is moved after five deliveries to the bounded `chargeflow:events:dlq`; if writing the DLQ fails, the original remains pending. Use the analytics CLI so routine inspection does not print payload fields:

Oversized or undecodable messages have an empty DLQ envelope and cannot be replayed directly.

```bash
docker compose exec analytics-consumer python -m analytics.app.dlq inspect
STREAM_ID=1700000000000-0
docker compose exec analytics-consumer python -m analytics.app.dlq replay --id "$STREAM_ID"
```

Replay only after correcting the cause and verifying the selected ID. The command atomically restores the original envelope to `chargeflow:events` and removes the DLQ entry. The billing core never consumes this stream, so analytics replay has no customer email, webhook or state-transition side effect. Never copy payloads into logs or tickets.

To rebuild ClickHouse, first back up PostgreSQL and record the current Django migration targets. Stop only the analytics processes; billing remains available. Do not delete the Redis pending list. Recreate the analytics database, run the schema migration, start the consumer, and only then replay the retained ledger. Duplicates from pending entries and backfill collapse by original event ID:

```bash
docker compose stop analytics-api analytics-consumer
docker compose exec redis_events redis-cli XPENDING chargeflow:events analytics
docker compose exec clickhouse sh -c 'clickhouse-client --user "$CLICKHOUSE_USER" --password "$CLICKHOUSE_PASSWORD" --param_database "$CLICKHOUSE_DB" --query "DROP DATABASE IF EXISTS {database:Identifier}"'
docker compose run --rm analytics-migrate
docker compose up -d --wait analytics-consumer
docker compose exec backend python manage.py emit_backfill --since 1970-01-01
docker compose exec backend python manage.py reconcile_analytics
docker compose up -d analytics-api
```

Backfill applies built-in backpressure before every batch of at most 500 facts. It waits until the analytics consumer group's lag plus pending count is at most `ANALYTICS_REPLAY_MAX_BACKLOG`, failing clearly when the group is missing, its state is indeterminate, or the backlog does not drain within `ANALYTICS_REPLAY_WAIT_SECONDS`. Start the consumer before backfill; after a bounded-wait failure, restore consumer progress and rerun the same command because event IDs and timestamps are stable. Before declaring a rebuild complete, wait for both group lag and pending count to reach zero, run reconciliation, and prove ledger and ClickHouse counts before reopening the API.

For a code rollback, back up PostgreSQL, keep the new application image, stop all updated processes, and ensure only infrastructure is healthy. Reverse the additive archive migration to `0003_notification_fanout_state` with dependencies disabled, then restore the previous code. This removes the analytics ledger and cannot restore history that the outbox had already pruned:

```bash
docker compose stop analytics-api analytics-consumer backend celery_worker webhook_worker notification_worker celery_beat
docker compose up -d --wait db redis redis_events clickhouse
docker compose run --no-deps --rm backend python manage.py migrate events 0003_notification_fanout_state
# restore the previous application version only after the reversal succeeds
docker compose up -d --build --wait
```

Operational SQL diagnostics should use the analyst account. It is restricted server-side and cannot insert, alter or drop tables, but it can read every project's analytics data. Keep diagnostics project- and date-bounded, use `billing_events FINAL` when checking facts, and never copy SQL credentials, JWTs or raw event payloads into tickets or logs.

## Outbound webhooks

Projects can configure signed HTTPS event delivery, inspect safe delivery logs, and replay terminal work through the API. Delivery uses stable event and delivery IDs, bounded retries, a dedicated Celery queue, and future-only fanout from the transactional outbox.

Save the signing secret returned at endpoint creation. Verify the HMAC-SHA256 digest in `X-Webhook-Signature` over the timestamp, a dot, and the raw body. Compare in constant time, enforce a timestamp tolerance, and deduplicate on `X-Webhook-Id` before acknowledging with 2xx.

Payloads contain billing IDs and billing facts. Pending snapshots are retained until resolved. Terminal deliveries and attempt logs are retained for seven days by default. Receivers manage their own retention.

Apply migrations before starting the updated backend, billing worker, beat and dedicated `webhook_worker`. To roll back, export required webhook configuration and logs, stop the updated processes, then run `python manage.py migrate webhooks zero` followed by `python manage.py migrate events 0001` with the updated image. Restore the previous version after both commands succeed. Reversal drops webhook endpoints, secrets and delivery history.

## Customer email notifications

Notifications are disabled by default. To enable them, configure `SMTP_HOST`,
`SMTP_PORT`, `DEFAULT_FROM_EMAIL`, optional SMTP credentials, TLS or SSL as
appropriate without enabling both, and a timeout from 1 to 60 seconds, then set
`NOTIFICATIONS_ENABLED=True`. Templates send payment-failed, update-card,
renewal-soon and subscription-closed messages. They direct customers to the
company's support and do not assume a payment portal exists. The first invoice
failure sends payment-failed; the first failed retry sends update-card. Active
subscriptions get one renewal reminder per period within three days of its end.
Any committed cancellation sends subscription-closed.

Preparation consumes committed outbox facts and re-reads the current billing
rows and customer address before delivery. Email contains the existing customer
name and plan name; SMTP and mailbox copies follow the operator's and recipient's
retention policies. Notification rows contain only
organization, customer, invoice and subscription IDs, kind, status, counts and
timestamps. They never retain addresses, names, rendered messages, provider
responses or exception text. Terminal rows are kept for seven days; pending
work is retained. Deduplication markers remain on an invoice for its lifetime
and on a subscription for its lifetime, including the last renewal period end,
so pruning terminal logs or outbox rows cannot recreate mail.

An SMTP claim commits before network I/O. A confirmed send is `sent`; a backend
reporting zero messages sent is `failed`. An unequivocal SMTP 4xx rejection is
retried on the same notification row with a bounded budget of three total
attempts and default delays of 60 and 300 seconds. An unequivocal SMTP 5xx
rejection is terminal `failed`. Timeouts, disconnects, malformed responses and
other outcomes that may follow acceptance become `unknown` and are never retried
automatically. Interrupted claims follow the same unknown policy. Delivery does
not provide exactly-once semantics: rejected attempts may repeat, while ambiguous
mail can be lost rather than risk a duplicate.

For rollout, apply migrations before starting the backend, beat and dedicated
`notification_worker`. Notification migration `0002` adds the per-message
renewal period identity without changing billing rows; additive migration `0003`
adds the durable next-attempt timestamp used to resume due retries after broker or
worker outages. The outbox migration
marks existing facts as processed, so enabling notifications does not send
historical billing mail. Facts created
while notifications are disabled are also skipped. Verify SMTP against a local
test server before enabling production delivery.

For reversal, first set `NOTIFICATIONS_ENABLED=False`, stop the updated
processes and back up the database. Run `python manage.py migrate notifications
zero` to remove all notification migrations, then migrate `events` to `0002`,
`invoices` to `0004` and `subscriptions` to `0006` with the updated image. These
reversals remove notification logs and deduplication metadata but preserve
billing rows. Restore the previous version
only after all reversals succeed.

## Project access and payment request isolation

User tokens act through organization memberships. OWNER and ADMIN may change
project data and create/revoke API keys; MEMBER has read-only access. Users with
multiple memberships select a project with `X-Organization-Id`.

API keys represent their own project, never its owner. Key creation accepts
`scope: "read"` or `scope: "read_write"` (the default, including existing keys).
Read keys cannot mutate project data. All keys are denied access to user profile,
organization administration, members, invitations and API-key management; use a
user token for those endpoints. A key cannot select another project with a header.

`Idempotency-Key` on payment creation is unique within a project and bound to one
invoice. Replaying it for that invoice returns the original attempt; using it for
a different invoice returns HTTP 409. Different projects may use the same key.
An issued invoice that already has an attempt also rejects a new key with 409;
retry failed payments through the existing reissue flow.

The upgrade backfills organization IDs on subscriptions, invoices, invoice lines,
payment attempts and resolvable webhook events. A historical subscription whose
customer and plan belong to different projects stops migration with a clear error;
correct that inconsistent data before retrying. Unknown-payment webhook events
are preserved with a null organization, including newly acknowledged unknown
notifications; they cannot change billing state. Other billing records require an
organization matching their parent. Back up the database before migration.

### Billing periods and payment retries

Renewals start at the previous period end, preserving the original day of the
month across short months and leap years. An expired trial starts its paid
period at the trial end; an early manual activation starts it immediately. Each
renewal advances one period, so missed periods are billed in order.

The first declined payment makes the subscription `OVERDUE`. Automatic retries
are due 1, 3 and 7 days after that first failure and run on the next hourly
dunning cycle. The initial payment plus three retries gives four attempts. A
failed final retry leaves the invoice `OVERDUE` and cancels the subscription with
`non_payment`. A successful payment clears the retry schedule and restores an
overdue subscription once its other failed/overdue invoices are paid. Manual
payment requests remain available; they count toward the same retry limit.
Invoice responses expose `attempt_count` (charges prepared, including pending
and successful charges), `first_failed_at` and `next_retry_at`.

`POST /api/v1/subscriptions/` accepts an optional `Idempotency-Key` header (1–255
characters), scoped to the project. The first request returns 201; a replay
with the same customer and plan returns the original subscription with 200,
even after cancellation. Reusing the key with different ids returns 409. A
second live subscription (`TRIAL`, `ACTIVE` or `OVERDUE`) for the same customer
and plan also returns 409; a canceled subscription permits a new request with
a new key.

Plans require nonnegative prices and trial days, a known billing interval and
an uppercase ISO 4217 currency code. The currency snapshot is taken from
[SIX List One](https://www.six-group.com/dam/download/financial-information/data-center/iso-currrency/lists/list-one.xml).

Before upgrading, resolve duplicate live customer/plan subscriptions and
negative prices or trial days. Migrations reject these rows instead of
canceling subscriptions or changing prices automatically. Existing invoices
receive attempt counts and retry dates from their recorded attempts; historical
first-failure times are approximated by the first declined attempt's timestamp.
Existing subscriptions retain their current period's calendar day as the anchor.
