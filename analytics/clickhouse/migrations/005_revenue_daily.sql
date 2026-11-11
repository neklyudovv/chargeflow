CREATE VIEW IF NOT EXISTS revenue_daily AS
SELECT
    organization_id,
    currency,
    toDate(occurred_at) AS date,
    sum(amount) AS amount
FROM billing_events_dedup
WHERE event_type = 'payment.succeeded'
GROUP BY organization_id, currency, date
