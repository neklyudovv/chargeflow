CREATE TABLE IF NOT EXISTS billing_events (
    event_id UUID,
    event_type LowCardinality(String),
    schema_version UInt8,
    organization_id UInt64,
    occurred_at DateTime64(6, 'UTC'),
    customer_id UInt64,
    subscription_id UInt64,
    plan_id UInt64,
    invoice_id UInt64,
    payment_attempt_id UInt64,
    amount Decimal(18, 4),
    currency LowCardinality(String),
    mrr_delta Decimal(18, 4),
    movement_type LowCardinality(String),
    status LowCardinality(String),
    payload String
) ENGINE = ReplacingMergeTree
ORDER BY (organization_id, event_id)
