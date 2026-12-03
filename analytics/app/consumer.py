import json
import logging
import socket
from pathlib import Path

from jsonschema import ValidationError
from redis import Redis
from redis.exceptions import ResponseError

from contracts.events import validate_event

from .config import Settings
from .store import ClickHouseStore


STREAM = "chargeflow:events"
GROUP = "analytics"
DLQ = "chargeflow:events:dlq"
MAX_BATCH = 500
MAX_PAYLOAD_BYTES = 262144
MAX_DLQ = 10000
logger = logging.getLogger(__name__)


class Consumer:
    def __init__(self, redis_client, store, consumer_name="analytics-consumer"):
        self.redis = redis_client
        self.store = store
        self.consumer_name = consumer_name
        self.claim_cursor = "0-0"
        try:
            self.redis.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
        except ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def _decode(self, fields):
        fields = {
            key.decode() if isinstance(key, bytes) else key: value.decode() if isinstance(value, bytes) else value
            for key, value in fields.items()
        }
        payload = fields.get("payload", "")
        if len(payload.encode()) > MAX_PAYLOAD_BYTES:
            raise ValueError("event payload exceeds size limit")
        event = {
            "event_id": fields["event_id"],
            "event_type": fields["event_type"],
            "schema_version": int(fields["schema_version"]),
            "organization_id": int(fields["organization_id"]),
            "occurred_at": fields["occurred_at"],
            "payload": json.loads(payload),
        }
        return validate_event(event)

    def _delivery_count(self, message_id):
        pending = self.redis.xpending_range(STREAM, GROUP, message_id, message_id, 1)
        if not pending:
            return 1
        return int(pending[0]["times_delivered"])

    def _dead_letter(self, message_id, fields, error):
        try:
            envelope = json.dumps({
                key.decode() if isinstance(key, bytes) else key: value.decode() if isinstance(value, bytes) else value
                for key, value in fields.items()
            }, separators=(",", ":"))
        except UnicodeDecodeError:
            envelope = ""
        else:
            if len(envelope.encode()) > MAX_PAYLOAD_BYTES:
                envelope = ""
        self.redis.eval(
            "local id=redis.call('XADD',KEYS[2],'MAXLEN','~',ARGV[3],'*','source_id',ARGV[4],'reason',ARGV[5],'envelope',ARGV[6]); "
            "redis.call('XACK',KEYS[1],ARGV[1],ARGV[2]); return id",
            2, STREAM, DLQ, GROUP, message_id, MAX_DLQ, message_id, type(error).__name__, envelope,
        )

    def process_messages(self, messages):
        valid = []
        valid_ids = []
        for message_id, fields in messages[:MAX_BATCH]:
            try:
                event = self._decode(fields)
                self.store.validate_event(event)
                valid.append(event)
                valid_ids.append(message_id)
            except (ArithmeticError, KeyError, TypeError, ValueError, json.JSONDecodeError, ValidationError) as exc:
                if self._delivery_count(message_id) > 5:
                    self._dead_letter(message_id, fields, exc)
                else:
                    logger.warning("analytics event validation failed", extra={"stream_id": message_id, "error_type": type(exc).__name__})
        if valid:
            self.store.insert_events(valid)
            self.redis.xack(STREAM, GROUP, *valid_ids)
        return len(valid)

    def run_once(self, block_ms=5000):
        claimed = self.redis.xautoclaim(STREAM, GROUP, self.consumer_name, 60000, self.claim_cursor, count=MAX_BATCH)
        self.claim_cursor = claimed[0]
        reclaimed = claimed[1]
        processed = self.process_messages(reclaimed) if reclaimed else 0
        incoming = self.redis.xreadgroup(GROUP, self.consumer_name, {STREAM: ">"}, count=MAX_BATCH, block=block_ms)
        if incoming:
            processed += self.process_messages(incoming[0][1])
        return processed

    def record_heartbeat(self, path):
        if not self.store.ping() or not self.redis.ping():
            raise RuntimeError("analytics dependencies are unavailable")
        Path(path).touch()


def main():
    settings = Settings()
    if not settings.redis_events_url:
        raise RuntimeError("REDIS_EVENTS_URL is required")
    store = ClickHouseStore(settings)
    redis_client = None
    try:
        redis_client = Redis.from_url(settings.redis_events_url, decode_responses=False, socket_connect_timeout=5, socket_timeout=10)
        consumer = Consumer(redis_client, store, consumer_name=socket.gethostname())
        consumer.record_heartbeat(settings.consumer_heartbeat_path)
        while True:
            consumer.run_once()
            consumer.record_heartbeat(settings.consumer_heartbeat_path)
    finally:
        if redis_client is not None:
            redis_client.close()
        store.close()


if __name__ == "__main__":
    main()
