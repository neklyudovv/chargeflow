# Outbound webhooks

Chargeflow sends the existing v1 billing-event envelope to project-controlled HTTPS endpoints. Create and manage endpoints at `/api/v1/webhook-endpoints/`; inspect and replay deliveries at `/api/v1/webhook-deliveries/`.

## Receiver contract

Endpoint creation returns `signing_secret` once. Store it securely: later endpoint reads and delivery logs never return it. For each request, verify:

```text
X-Webhook-Signature: t=<unix timestamp>,v1=<hex digest>
X-Webhook-Id: <stable delivery UUID>
X-Webhook-Event-Id: <stable event UUID>
Content-Type: application/json
```

The digest is HMAC-SHA256 with the endpoint secret over the ASCII timestamp, a dot, and the exact raw request body. Reject stale timestamps according to the receiver's replay policy, compare digests in constant time, and deduplicate on `X-Webhook-Id` or `X-Webhook-Event-Id` before applying side effects.

The raw JSON body is the event-log envelope without additions or transformations. This example payload is abbreviated; each event retains the fields defined by the event-log schema:

```json
{"event_id":"c0fc16af-4fdb-400a-8fed-f0672c654e67","event_type":"invoice.paid","schema_version":1,"organization_id":1,"occurred_at":"2030-01-15T12:00:00+00:00","payload":{"invoice_id":42}}
```

Return any `2xx` status after durable processing. Redirects are failures and are never followed. Delivery is at least once and ordering is not guaranteed. A retry or manual replay keeps both IDs and the body stable.

## Endpoint and replay access

Human project OWNER and ADMIN roles can create, update, disable, and replay endpoints. Project MEMBER roles and scoped API keys can read endpoint metadata and delivery logs. Endpoints cannot be deleted; disable one with `PATCH {"enabled": false}` so retained work and its audit trail remain intact. New endpoints receive only matching events committed after their creation, with no historical backfill.

Only public HTTPS destinations are accepted. User information, fragments, ambiguous authorities, and any DNS answer that is not globally routable are rejected at configuration and delivery time. Delivery pins a validated address while TLS continues to verify the configured hostname. Environment proxies are not used, redirects are not followed, response bodies are not read, and DNS plus network work is bounded by the configured timeouts.

## Operations

The beat sweeper prepares missed fanout and schedules due work independently of Redis event publication. Webhook tasks use the `webhooks` Celery queue; a dedicated Compose worker consumes only that queue while the billing worker consumes `io,batch`. Claims are leased, expired claims recover after worker loss, each failure is isolated, and retries use the configured backoff schedule. A terminal delivery can be replayed by an admin; pending or in-flight work returns `409`.

Disabling an endpoint prevents new claims and replay. A request already claimed by a worker may finish while the disable update is committed.

Configuration is environment-derived:

- `WEBHOOK_DNS_CONCURRENCY` — outstanding resolver lookups per process, 1–64; default 8
- `WEBHOOK_MAX_ATTEMPTS` — attempts in one delivery or replay cycle, 1–10
- `WEBHOOK_RETRY_DELAYS` — comma-separated retry delays in seconds, one per retry
- `WEBHOOK_IO_TIMEOUT_SECONDS` — per-operation network timeout, 1–30
- `WEBHOOK_TOTAL_TIMEOUT_SECONDS` — total delivery bound, 1–60
- `WEBHOOK_LEASE_SECONDS` — worker claim lease, at least the total timeout and at most 300
- `WEBHOOK_BATCH_SIZE` — maximum due rows scheduled per sweep, 1–500
- `WEBHOOK_DELIVERY_RETENTION_DAYS` — terminal log retention, 1–365; default 7

Pending and in-flight snapshots do not expire. Terminal deliveries and attempt logs are deleted after the configured retention period. The outbox retains events until fanout has been durably processed and all linked delivery logs have been pruned, in addition to the existing seven-day publication-age gate. Pending delivery work can therefore extend outbox retention; pruning cannot lose or recreate it.

### Upgrade and rollback

Apply migrations before starting any updated application process. Recreate the backend, billing worker and beat on the updated version, and start the dedicated webhook worker; Compose enforces migration completion before these services start. The event migration adds a nullable fanout marker and marks all existing outbox rows processed; this enforces the future-only rule during rollout. The population step has no data reverse because reliably distinguishing pre-upgrade rows later is impossible; reversing the migration removes the marker column. The following webhook migration creates only new tables.

For rollback, stop updated processes. Keep the updated code/image and its migration definitions available: run `python manage.py migrate webhooks zero`, then `python manage.py migrate events 0001` with that updated version. Only after reversal completes, restore and start the previous application version. Reversal removes endpoints, signing secrets, delivery logs and the fanout marker. Export required configuration and logs first. Rollback cannot retract events already processed by recipients; billing records are preserved.

## Data and privacy boundary

Outbound bodies contain only billing IDs and billing facts already present in the project event log. This feature adds no contact, card, or provider credential data. Logs store status codes and bounded outcome labels, never response bodies, raw exception text, signing secrets, or request credentials. The generated signing secret remains recoverable in the database so deliveries can be signed; database and backup operator access must protect it. If a recipient loses its copy, create a replacement endpoint and disable the old one because this release has no secret rotation operation. Pending snapshots and their event IDs remain linkable until resolved; terminal snapshots and attempts default to seven-day retention. The project controls destination systems and their retention of received copies. These statements describe the feature's data effects; they do not establish a standalone privacy policy.
