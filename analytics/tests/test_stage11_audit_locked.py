import json

from analytics.app.consumer import Consumer
from analytics.tests.test_stage11_acceptance import fact, stack


def test_nested_provider_status_reaches_dlq_without_blocking_valid_fact(stack):
    store, redis, _, _ = stack
    consumer = Consumer(redis, store, consumer_name="audit-poison")
    poison = fact(
        "payment.succeeded", "01-05", status="success", is_recovery=False,
        provider_response={"status": {"malformed": True}},
    )
    valid = fact("payment.succeeded", "01-06", payment_attempt_id=2, status="success", is_recovery=False)
    message_ids = []
    for event in (poison, valid):
        message_ids.append(redis.xadd("chargeflow:events", {
            key: json.dumps(value) if key == "payload" else str(value)
            for key, value in event.items()
        }))
    consumer.run_once(block_ms=1)
    assert store.client.query("SELECT count() FROM billing_events FINAL").result_rows[0][0] == 1
    assert redis.xpending("chargeflow:events", "analytics")["pending"] == 1
    for _ in range(5):
        messages = redis.xclaim("chargeflow:events", "analytics", "audit-poison", 0, [message_ids[0]])
        consumer.process_messages(messages)
    assert redis.xpending("chargeflow:events", "analytics")["pending"] == 0
    assert redis.xlen("chargeflow:events:dlq") == 1
    assert store.client.query("SELECT count() FROM billing_events FINAL").result_rows[0][0] == 1
