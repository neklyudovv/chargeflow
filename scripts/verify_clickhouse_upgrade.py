import argparse
import base64
import json
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


parser = argparse.ArgumentParser()
parser.add_argument("mode", choices=("capture", "verify"))
parser.add_argument("snapshot", type=Path)
parser.add_argument("--expected-version", required=True)
parser.add_argument("--check-ui", action="store_true")
args = parser.parse_args()

base_url = os.environ.get("CLICKHOUSE_HTTP_URL", "http://127.0.0.1:8123")
username = os.environ["CLICKHOUSE_READ_USERNAME"]
password = os.environ["CLICKHOUSE_READ_PASSWORD"]
authorization = base64.b64encode(f"{username}:{password}".encode()).decode()


def query(sql):
    request = Request(
        base_url,
        data=sql.encode(),
        headers={"Authorization": f"Basic {authorization}"},
        method="POST",
    )
    with urlopen(request, timeout=15) as response:
        return response.read().decode()


if args.check_ui:
    with urlopen(Request(base_url + "/ui", headers={"Authorization": f"Basic {authorization}"}), timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"ClickHouse UI returned {response.status}")

version = query("SELECT version() FORMAT TabSeparated").strip()
if not version.startswith(args.expected_version + "."):
    raise RuntimeError(f"expected ClickHouse {args.expected_version}, got {version}")

try:
    query("CREATE TABLE analytics.__ci_readonly_probe (value UInt8) ENGINE=Memory")
except HTTPError as exc:
    if exc.code not in (400, 403, 500):
        raise
else:
    raise RuntimeError("ClickHouse read principal accepted a write")

result = json.loads(query("""
SELECT
    count() AS row_count,
    uniqExact(event_id) AS unique_id_count,
    arraySort(groupArray(toString(event_id))) AS event_ids,
    toString(sumIf(amount, event_type = 'payment.succeeded')) AS collected,
    toString(sum(mrr_delta)) AS net_mrr
FROM analytics.billing_events FINAL
FORMAT JSON
"""))["data"][0]
result["row_count"] = int(result["row_count"])
result["unique_id_count"] = int(result["unique_id_count"])

if result["row_count"] != result["unique_id_count"] or result["row_count"] < 1:
    raise RuntimeError("ClickHouse fixture does not contain stable unique event IDs")
if result["collected"] not in {"19.99", "19.9900"} or result["net_mrr"] not in {"0", "0.0000"}:
    raise RuntimeError("ClickHouse fixture monetary aggregates differ from the seeded billing journey")

if args.mode == "capture":
    args.snapshot.write_text(json.dumps(result, sort_keys=True) + "\n")
elif json.loads(args.snapshot.read_text()) != result:
    raise RuntimeError("ClickHouse aggregates or original event identities changed during upgrade")
