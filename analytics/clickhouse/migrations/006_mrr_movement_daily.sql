CREATE VIEW IF NOT EXISTS mrr_movement_daily AS
SELECT
    organization_id,
    currency,
    toDate(occurred_at) AS date,
    sumIf(mrr_delta, movement_type = 'new') AS new,
    sumIf(mrr_delta, movement_type = 'churn') AS churn,
    sumIf(mrr_delta, movement_type = 'reactivation') AS reactivation,
    sum(mrr_delta) AS net
FROM subscription_history
GROUP BY organization_id, currency, date
