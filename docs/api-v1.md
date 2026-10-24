# API v1 upgrade

This release replaces the unversioned HTTP contract. Update clients together
with the application; old business routes have no compatibility aliases.
No database migration is required.

| Previous prefix | New prefix |
|---|---|
| `/api/auth/` | `/api/v1/auth/` |
| `/api/accounts/` | `/api/v1/` |
| `/api/accounts/keys/` | `/api/v1/api-keys/` |
| `/api/plans/`, `/api/subscriptions/`, `/api/invoices/` | Corresponding `/api/v1/` collection |
| `/api/payments/attempts/` | `/api/v1/payment-attempts/` |
| `/api/payments/webhook/` | `/api/v1/webhooks/payments/` |

- Lists return `{next, previous, results}`. Follow cursor URLs; `page_size` is 1–100, default 25.
- Errors return `{code, message, fields}`. Nested field paths use dots.
- Relation fields in responses use `_id` names.
- Customer and plan updates use PATCH; PUT is removed.
- Missing/foreign references in a create body return 400 field errors; inaccessible resource URLs return 404.
- Credential/invitation creation responses omit the former human-oriented `note` field.
- `/health/` returns `{"status":"ok"}` instead of plain text.
- JSON is the only request format. Unknown body fields and list query parameters are rejected.
- Subscription replay returns 200; payment-attempt replay retains 201. Both return the original resource ID.
- Service-key scopes and human role restrictions remain enforced. Raw keys are still returned once at creation.

Swagger is at `/api/docs/`, ReDoc at `/api/redoc/`, and the schema at `/api/schema/`.
The source contract is `openapi.yaml`. Regenerate it with:

```bash
python manage.py spectacular --validate --fail-on-warn --file openapi.yaml
```

CI rejects schema drift. HTTP tests validate actual response bodies against the
schema; they do not duplicate operation names and documentation text.

## Billing event log

`GET /api/v1/events/` lists committed events for the selected organization, newest
first. A read-scoped service key or an organization member can read the log.
Use `event_type` for an exact match and `created_after` and `created_before`
for inclusive bounds on `occurred_at`. Follow the returned cursor URL to read
the next page. For example, `GET /api/v1/events/?event_type=invoice.paid&page_size=10`
returns up to ten paid invoices' events.

Each result contains a stable UUID `event_id`, `event_type`, integer
`schema_version`, `organization_id`, `occurred_at` and a JSON object `payload`.
Money fields are decimal strings in the payload currency. The
[v1 event contract](../contracts/events.v1.schema.json) defines the payload for each event.

| Event | Meaning |
|---|---|
| `subscription.created` | Trial starts with zero MRR. Paid signup recognizes new MRR. |
| `subscription.activated` | Trial conversion recognizes new MRR. Recovery from overdue restores active status with zero delta. |
| `subscription.renewed` | Records the new billing period. |
| `subscription.overdue` | Records the monthly revenue at risk. |
| `subscription.canceled` | Records the cancellation reason and reverses recognized MRR. |
| `invoice.issued`, `invoice.failed` | Include the zero-based dunning attempt. A reissue after the initial failure is attempt 1. |
| `invoice.paid` | Includes the number of payment attempts made through settlement. |
| `invoice.overdue` | Dunning exhausted its retries. |
| `invoice.canceled` | Subscription cancellation closed this open invoice. |
| `payment.succeeded` | Includes the amount and whether the invoice had previously failed. |
| `payment.failed` | Includes the amount and a public provider response containing only the status `declined` or `failed`. |

Paid signup or trial conversion fixes the subscription's MRR amount and currency.
Daily prices are multiplied by 30.4375, weekly prices by 4.348 and annual prices
divided by 12. The result is rounded to four decimal places. Later plan edits
affect future invoices. Cancellation reverses the original recognized amount
even after the opening event ages out of the log. Subscriptions already active
when the outbox migration runs have no opening event and contribute zero churn
delta. Historical revenue needs a separate opening balance for those subscriptions.

### Redis delivery and retention

Apply the Django migrations before enabling the relay. Leaving `REDIS_EVENTS_URL`
empty keeps pending events in PostgreSQL and available in the API. To enable
delivery, configure the application and workers with a dedicated Redis instance
using AOF, `appendfsync everysec` and `maxmemory-policy noeviction`.

A commit queues the relay and Celery beat also runs it every five seconds. Each
worker locks up to 500 pending rows in ID order, skipping rows another worker
has claimed. The relay pipelines `XADD chargeflow:events MAXLEN ~ 1000000`.
Stream fields use the envelope names above. Decode the two integers and parse
the JSON in `payload` to obtain the API representation.

Consumers must deduplicate by `event_id`. If Redis accepts a write and the worker
loses its reply or database transaction, a retry can deliver the same event with
a new Redis stream ID. Parallel workers can deliver events out of order.
Daily pruning removes rows published more than seven days ago. Pending rows
stay available until delivery succeeds.

## Customer entitlement

`GET /api/v1/customers/{id}/entitlement/` returns the customer's current access
in the selected project. Project members and read-scoped keys can call it.

```json
{"active": true, "until": "2026-12-01T12:00:00Z", "reason": "trial"}
```

Trial and active subscriptions grant access from the period start through the
instant before the period end. The grant with the latest end supplies both
`until` and `reason`. An active subscription wins a tie with a trial.
Overdue and canceled subscriptions lose access immediately.

When no period grants access, `active` is false and `until` is null. The first
applicable reason in this table explains the result.

| Reason | Condition |
|---|---|
| `overdue` | A subscription is overdue |
| `scheduled` | A trial or active subscription starts in the future |
| `expired` | A trial or active subscription has reached its period end |
| `canceled` | Only canceled subscriptions remain |
| `no_subscription` | The customer has no subscriptions |

The project event log records `entitlement.changed` whenever any of these
three fields changes. The payload includes `customer_id`, `effective_at`
(UTC), and the complete `before` and `after` answers. For example, extending
access changes `until` even if access stays active. Adding a shorter overlapping
grant leaves the answer unchanged.

Billing writes and their events commit together. A once-per-minute task records
period boundaries, and a billing write first records any outstanding boundaries
for that customer. A late trial activation can therefore produce an expiry
effective at the old end followed by a grant effective at activation.
GET evaluates the periods at read time, including while the worker is behind.
On upgrade, existing subscriptions establish the baseline for future events.

Subscription records are view-only in Django admin. Use billing actions for
lifecycle changes so the entitlement notification commits with the change.
