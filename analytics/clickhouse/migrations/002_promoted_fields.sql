ALTER TABLE billing_events
    ADD COLUMN IF NOT EXISTS is_recovery UInt8 DEFAULT JSONExtractBool(payload, 'is_recovery'),
    ADD COLUMN IF NOT EXISTS decline_reason LowCardinality(String) DEFAULT JSONExtractString(payload, 'provider_response', 'status'),
    ADD COLUMN IF NOT EXISTS attempts_to_success UInt16 DEFAULT toUInt16(JSONExtractUInt(payload, 'attempts_to_success')),
    ADD COLUMN IF NOT EXISTS canceled_reason LowCardinality(String) DEFAULT JSONExtractString(payload, 'canceled_reason')
