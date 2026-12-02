import time

from django.conf import settings
from redis import Redis
from redis.exceptions import ResponseError

from events.tasks import stream_fields


def replay_facts(facts, redis_url):
    if not redis_url:
        raise ValueError("REDIS_EVENTS_URL must be configured")
    client = Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_connect_timeout=5,
        socket_timeout=5,
    )
    sent = 0

    def publish_batch(batch):
        deadline = time.monotonic() + settings.ANALYTICS_REPLAY_WAIT_SECONDS
        while True:
            try:
                groups = client.xinfo_groups("chargeflow:events")
            except ResponseError as exc:
                raise ValueError(
                    "analytics consumer group is unavailable; start or repair the consumer first"
                ) from exc
            group = next(
                (item for item in groups if item.get("name", item.get(b"name")) in ("analytics", b"analytics")),
                None,
            )
            if group is None:
                raise ValueError("analytics consumer group is missing; start or repair the consumer first")
            lag = group.get("lag", group.get(b"lag"))
            pending = group.get("pending", group.get(b"pending"))
            if lag is None or pending is None:
                raise ValueError("analytics consumer group backlog is unknown; repair the consumer first")
            try:
                backlog = int(lag) + int(pending)
            except (TypeError, ValueError) as exc:
                raise ValueError("analytics consumer group backlog is unknown; repair the consumer first") from exc
            if backlog + len(batch) <= settings.ANALYTICS_REPLAY_MAX_BACKLOG:
                break
            if time.monotonic() >= deadline:
                raise ValueError("analytics replay backlog did not drain before the wait deadline")
            time.sleep(0.1)
        pipeline = client.pipeline(transaction=False)
        for row in batch:
            pipeline.xadd("chargeflow:events", stream_fields(row), maxlen=1000000, approximate=True)
        pipeline.execute()

    try:
        batch = []
        for fact in facts.iterator(chunk_size=500) if hasattr(facts, "iterator") else iter(facts):
            batch.append(fact)
            if len(batch) < 500:
                continue
            publish_batch(batch)
            sent += len(batch)
            batch.clear()
        if batch:
            publish_batch(batch)
            sent += len(batch)
    finally:
        client.close()
    return sent
