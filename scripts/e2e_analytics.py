import os
import time

import django

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from django.conf import settings
from redis import Redis

from events.reconciliation import reconcile_analytics


client = Redis.from_url(settings.REDIS_EVENTS_URL, decode_responses=True, socket_connect_timeout=5, socket_timeout=5)
try:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        group = next((row for row in client.xinfo_groups("chargeflow:events") if row["name"] == "analytics"), None)
        if group is not None and group["lag"] == 0 and group["pending"] == 0:
            break
        time.sleep(0.25)
    else:
        raise RuntimeError("analytics consumer did not drain before reconciliation")
    groups, replayed = reconcile_analytics()
    assert groups > 0, "seeded billing facts are missing"
    assert replayed == 0, f"clean projection unexpectedly replayed {replayed} facts"
    print(f"real ClickHouse reconciliation: checked {groups} currency groups; replayed 0 facts")
finally:
    client.close()
