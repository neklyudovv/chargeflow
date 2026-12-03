import argparse
import base64
import json
import os
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


parser = argparse.ArgumentParser()
parser.add_argument("mode", choices=("capture", "verify"))
parser.add_argument("snapshot", type=Path)
parser.add_argument("--expected-version", required=True)
parser.add_argument("--check-ui", action="store_true")
args = parser.parse_args()

base_url = os.environ.get("CLICKHOUSE_HTTP_URL", "http://127.0.0.1:8123")
read_username = os.environ["CLICKHOUSE_READ_USERNAME"]
read_password = os.environ["CLICKHOUSE_READ_PASSWORD"]


def query(sql, username=read_username, password=read_password, parameters=None):
    authorization = base64.b64encode(f"{username}:{password}".encode()).decode()
    url = base_url + ("?" + urlencode(parameters) if parameters else "")
    request = Request(
        url,
        data=sql.encode(),
        headers={"Authorization": f"Basic {authorization}"},
        method="POST",
    )
    with urlopen(request, timeout=15) as response:
        return response.read().decode()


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
    organization_id,
    currency,
    count() AS row_count,
    uniqExact(event_id) AS unique_id_count,
    arraySort(groupArray(toString(event_id))) AS event_ids,
    toString(sumIf(amount, event_type = 'payment.succeeded')) AS collected,
    toString(sum(mrr_delta)) AS net_mrr
FROM analytics.billing_events FINAL
GROUP BY organization_id, currency
ORDER BY organization_id, currency
FORMAT JSON
"""))["data"]
for group in result:
    group["organization_id"] = int(group["organization_id"])
    group["row_count"] = int(group["row_count"])
    group["unique_id_count"] = int(group["unique_id_count"])

if not result or any(group["row_count"] != group["unique_id_count"] or group["row_count"] < 1 for group in result):
    raise RuntimeError("ClickHouse fixture does not contain stable unique event IDs")

if args.mode == "capture":
    args.snapshot.write_text(json.dumps(result, sort_keys=True) + "\n")
elif json.loads(args.snapshot.read_text()) != result:
    raise RuntimeError("ClickHouse aggregates or original event identities changed during upgrade")

if args.check_ui:
    analyst_username = os.environ["CLICKHOUSE_ANALYST_USERNAME"]
    analyst_password = os.environ["CLICKHOUSE_ANALYST_PASSWORD"]
    analyst_authorization = base64.b64encode(f"{analyst_username}:{analyst_password}".encode()).decode()
    with urlopen(Request(base_url + "/ui", headers={"Authorization": f"Basic {analyst_authorization}"}), timeout=15) as response:
        if response.status != 200:
            raise RuntimeError(f"ClickHouse UI returned {response.status}")
    console_parameters = {
        "database": "analytics",
        "readonly": "1",
        "max_execution_time": "3600",
        "max_rows_to_read": "1000000",
        "max_result_rows": "10000",
        "max_bytes_to_read": "268435456",
        "max_result_bytes": "10485760",
        "add_http_cors_header": "1",
        "show_data_lake_catalogs_in_system_tables": "1",
        "database_datalake_require_metadata_access": "0",
        "log_comment": "stage11-upgrade-proof",
        "skip_unavailable_shards": "1",
    }
    query("SELECT count() FROM billing_events FINAL", analyst_username, analyst_password, console_parameters)
    query("SELECT count() FROM system.tables WHERE database = currentDatabase()", analyst_username, analyst_password, console_parameters)
    query("SELECT 1", read_username, read_password, {"max_execution_time": "5"})
    denied_queries = (
        ("CREATE TABLE analytics.__ci_analyst_probe (value UInt8) ENGINE=Memory", console_parameters, analyst_username, analyst_password),
        ("SELECT 1", {**console_parameters, "max_execution_time": "3601"}, analyst_username, analyst_password),
        ("SELECT count() FROM system.query_log", console_parameters, analyst_username, analyst_password),
        ("SELECT count() FROM system.clusters", console_parameters, analyst_username, analyst_password),
        ("SELECT 1", {"max_execution_time": "6"}, read_username, read_password),
    )
    for sql, parameters, username, password in denied_queries:
        try:
            query(sql, username, password, parameters)
        except HTTPError as exc:
            if exc.code not in (400, 403, 500):
                raise
        else:
            raise RuntimeError("ClickHouse SQL principal accepted a denied query or setting")
