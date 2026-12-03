import base64
import json
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4

import pytest

from analytics.app.store import ClickHouseStore
from analytics.tests.test_stage11_acceptance import seed, stack


@pytest.fixture
def console_stack(monkeypatch, request):
    username = "console_" + uuid4().hex[:12]
    password = "synthetic-console-secret-with-32-bytes"
    monkeypatch.setenv("CLICKHOUSE_ANALYST_USERNAME", username)
    monkeypatch.setenv("CLICKHOUSE_ANALYST_PASSWORD", password)
    return request.getfixturevalue("stack"), username, password


def test_sql_console_client_settings_preserve_api_limits_and_select_only(console_stack):
    (store, _, _, settings), username, password = console_stack
    rows = seed(store)
    authorization = base64.b64encode(f"{username}:{password}".encode()).decode()
    params = {
        "database": settings.clickhouse_database, "add_http_cors_header": 1,
        "show_data_lake_catalogs_in_system_tables": 1, "database_datalake_require_metadata_access": 0,
        "log_comment": "synthetic-console-query", "skip_unavailable_shards": 1, "max_execution_time": 3600,
    }
    def query(sql):
        request = Request(settings.clickhouse_url + "/?" + urlencode(params), data=sql.encode(),
                          headers={"Authorization": f"Basic {authorization}"})
        with urlopen(request, timeout=15) as response:
            return json.load(response)["data"]
    assert query("SELECT count() AS n FROM billing_events FINAL FORMAT JSON")[0]["n"] == str(len(rows))
    assert query("SELECT name FROM system.tables WHERE database = currentDatabase() FORMAT JSON")
    for statement in (
        "CREATE TABLE forbidden (n UInt8) ENGINE=Memory",
        "SELECT 1 SETTINGS readonly=0", "SELECT 1 SETTINGS max_execution_time=3601",
        "SELECT 1 SETTINGS max_result_rows=10001", "SELECT 1 SETTINGS max_rows_to_read=1000001",
        "SELECT 1 SETTINGS max_bytes_to_read=0", "SELECT 1 SETTINGS max_result_bytes=0",
        "SELECT * FROM system.query_log LIMIT 1", "SELECT * FROM system.clusters LIMIT 1",
    ):
        with pytest.raises(HTTPError):
            query(statement)
    reader = ClickHouseStore(settings, readonly=True)
    try:
        assert reader.client.query("SELECT getSetting('readonly'), getSetting('max_execution_time')").result_rows[0] == (1, 5)
    finally:
        reader.close()
