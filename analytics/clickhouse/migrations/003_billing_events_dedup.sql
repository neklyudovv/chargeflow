CREATE VIEW IF NOT EXISTS billing_events_dedup AS
SELECT *
FROM billing_events FINAL
