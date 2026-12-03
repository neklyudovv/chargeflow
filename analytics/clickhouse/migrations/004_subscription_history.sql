CREATE VIEW IF NOT EXISTS subscription_history AS
SELECT
    *,
    multiIf(
        event_type = 'subscription.created', 0,
        event_type = 'subscription.renewed', 1,
        event_type = 'subscription.activated', 2,
        event_type = 'subscription.overdue', 3,
        event_type = 'subscription.canceled', 4,
        0
    ) AS state_priority
FROM billing_events_dedup
WHERE startsWith(event_type, 'subscription.')
