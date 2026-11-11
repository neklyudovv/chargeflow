CREATE VIEW IF NOT EXISTS payment_daily AS
SELECT
    organization_id,
    currency,
    toDate(occurred_at) AS date,
    countIf(event_type = 'payment.succeeded') AS successful_attempts,
    countIf(event_type = 'payment.failed') AS failed_attempts,
    sumIf(amount, event_type = 'payment.succeeded' AND is_recovery = 1) AS recovered_amount
FROM billing_events_dedup
WHERE event_type IN ('payment.succeeded', 'payment.failed')
GROUP BY organization_id, currency, date
