import json

from redis import Redis

from analytics.app.consumer import Consumer
from analytics.tests.test_stage11_acceptance import fact, stack


def test_non_utf8_message_reaches_dlq_without_blocking_valid_fact(stack):
    store, _, _, settings = stack
    raw = Redis.from_url(settings.redis_events_url, decode_responses=False)
    try:
        consumer = Consumer(raw, store, consumer_name="binary-audit")
        poison_id = raw.xadd("chargeflow:events", {"event_id": b"\xff", "payload": "{}"})
        valid = fact("payment.succeeded", "01-06", status="success", is_recovery=False)
        raw.xadd("chargeflow:events", {
            key: json.dumps(value) if key == "payload" else str(value)
            for key, value in valid.items()
        })
        consumer.run_once(block_ms=1)
        assert store.client.query("SELECT count() FROM billing_events FINAL").result_rows[0][0] == 1
        assert raw.xpending("chargeflow:events", "analytics")["pending"] == 1
        for _ in range(5):
            messages = raw.xclaim("chargeflow:events", "analytics", "binary-audit", 0, [poison_id])
            consumer.process_messages(messages)
        assert raw.xpending("chargeflow:events", "analytics")["pending"] == 0
        assert raw.xlen("chargeflow:events:dlq") == 1
        assert store.client.query("SELECT count() FROM billing_events FINAL").result_rows[0][0] == 1
    finally:
        raw.close()
