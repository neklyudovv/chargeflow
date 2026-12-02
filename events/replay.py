from redis import Redis

from events.tasks import stream_fields


def replay_facts(facts, redis_url):
    if not redis_url:
        raise ValueError("REDIS_EVENTS_URL must be configured")
    client = Redis.from_url(redis_url, socket_connect_timeout=5, socket_timeout=5)
    sent = 0
    try:
        batch = []
        for fact in facts.iterator(chunk_size=500) if hasattr(facts, "iterator") else iter(facts):
            batch.append(fact)
            if len(batch) < 500:
                continue
            pipeline = client.pipeline(transaction=False)
            for row in batch:
                pipeline.xadd("chargeflow:events", stream_fields(row), maxlen=1000000, approximate=True)
            pipeline.execute()
            sent += len(batch)
            batch.clear()
        if batch:
            pipeline = client.pipeline(transaction=False)
            for row in batch:
                pipeline.xadd("chargeflow:events", stream_fields(row), maxlen=1000000, approximate=True)
            pipeline.execute()
            sent += len(batch)
    finally:
        client.close()
    return sent
