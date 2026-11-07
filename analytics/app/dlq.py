import argparse
import json

from redis import Redis

from .config import Settings
from .consumer import DLQ, STREAM


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["inspect", "replay"])
    parser.add_argument("--id")
    parser.add_argument("--count", type=int, default=20)
    args = parser.parse_args()
    settings = Settings()
    if not settings.redis_events_url:
        raise RuntimeError("REDIS_EVENTS_URL is required")
    redis_client = Redis.from_url(settings.redis_events_url, decode_responses=True, socket_connect_timeout=5, socket_timeout=5)
    try:
        if args.action == "inspect":
            for message_id, fields in redis_client.xrevrange(DLQ, count=min(max(args.count, 1), 100)):
                print(json.dumps({"id": message_id, "source_id": fields.get("source_id"), "reason": fields.get("reason")}))
            return
        if not args.id:
            parser.error("--id is required for replay")
        rows = redis_client.xrange(DLQ, min=args.id, max=args.id, count=1)
        if not rows or not rows[0][1].get("envelope"):
            raise RuntimeError("DLQ event is unavailable for replay")
        fields = json.loads(rows[0][1]["envelope"])
        pipeline = redis_client.pipeline(transaction=True)
        pipeline.xadd(STREAM, fields, maxlen=1000000, approximate=True)
        pipeline.xdel(DLQ, args.id)
        pipeline.execute()
    finally:
        redis_client.close()


if __name__ == "__main__":
    main()
