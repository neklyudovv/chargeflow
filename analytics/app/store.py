import re
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlparse

import clickhouse_connect

from .config import PLACEHOLDER_PREFIXES
from .queries import AnalyticsQueries


COLUMNS = [
    "event_id", "event_type", "schema_version", "organization_id", "occurred_at",
    "customer_id", "subscription_id", "plan_id", "invoice_id", "payment_attempt_id",
    "amount", "currency", "mrr_delta", "movement_type", "status", "payload",
    "is_recovery", "decline_reason", "attempts_to_success", "canceled_reason",
]


class ClickHouseStore:
    def __init__(self, settings, readonly=False):
        self.settings = settings
        self.readonly = readonly
        if not settings.clickhouse_url:
            raise ValueError("CLICKHOUSE_URL is required")
        if not settings.clickhouse_database:
            raise ValueError("CLICKHOUSE_DATABASE must be configured")
        username = settings.clickhouse_read_username if readonly else settings.clickhouse_username
        password = settings.clickhouse_read_password if readonly else settings.clickhouse_password
        if not username or not password or password.lower().startswith(PLACEHOLDER_PREFIXES):
            principal = "read" if readonly else "writer"
            raise ValueError(f"ClickHouse {principal} credentials must be configured")
        self.client = self._connect(settings.clickhouse_database if readonly else "default")
        self.queries = AnalyticsQueries(self.client)

    def _connect(self, database):
        parsed = urlparse(self.settings.clickhouse_url)
        username = self.settings.clickhouse_read_username if self.readonly else self.settings.clickhouse_username
        password = self.settings.clickhouse_read_password if self.readonly else self.settings.clickhouse_password
        return clickhouse_connect.get_client(
            host=parsed.hostname,
            port=parsed.port or (8443 if parsed.scheme == "https" else 8123),
            secure=parsed.scheme == "https",
            username=username,
            password=password,
            database=database,
            connect_timeout=5,
            send_receive_timeout=10,
            autogenerate_session_id=False,
            settings={
                "max_execution_time": self.settings.query_max_execution_time,
                "max_rows_to_read": self.settings.query_max_rows_to_read,
                "max_result_rows": self.settings.query_max_result_rows,
                "result_overflow_mode": "throw",
            } if self.readonly else {},
        )

    def migrate(self):
        if self.readonly:
            raise PermissionError("read-only store cannot migrate")
        database = self.settings.clickhouse_database
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", database):
            raise ValueError("invalid ClickHouse database name")
        read_username = self.settings.clickhouse_read_username
        read_password = self.settings.clickhouse_read_password
        analyst_username = self.settings.clickhouse_analyst_username
        analyst_password = self.settings.clickhouse_analyst_password
        if read_password.lower().startswith(PLACEHOLDER_PREFIXES):
            raise ValueError("ClickHouse read credentials must be non-placeholder")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", read_username):
            raise ValueError("invalid ClickHouse username")
        if not analyst_username or not analyst_password:
            raise ValueError("ClickHouse analyst credentials must be configured")
        if analyst_password.lower().startswith(PLACEHOLDER_PREFIXES):
            raise ValueError("ClickHouse analyst credentials must be non-placeholder")
        if analyst_password in {self.settings.clickhouse_password, read_password}:
            raise ValueError("ClickHouse analyst password must differ from writer and read principals")
        self.client.command(f"CREATE DATABASE IF NOT EXISTS `{database}`")
        self.client.close()
        self.client = self._connect(database)
        self.queries = AnalyticsQueries(self.client)
        migrations = Path(__file__).parents[1] / "clickhouse" / "migrations"
        for migration in sorted(migrations.glob("*.sql")):
            self.client.command(migration.read_text())
        writer_role = f"analytics_writer_{database}"
        reader_role = f"analytics_reader_{database}"
        self.client.command(f"CREATE ROLE IF NOT EXISTS `{writer_role}`")
        self.client.command(f"CREATE ROLE IF NOT EXISTS `{reader_role}`")
        self.client.command(f"GRANT INSERT, SELECT ON `{database}`.* TO `{writer_role}`")
        self.client.command(f"GRANT SELECT ON `{database}`.* TO `{reader_role}`")
        if read_password:
            self.client.command(
                f"CREATE USER IF NOT EXISTS `{read_username}` IDENTIFIED WITH sha256_password BY {{password:String}}",
                parameters={"password": read_password},
            )
            self.client.command(f"ALTER USER `{read_username}` RESET SETTINGS")
            self.client.command(
                f"ALTER USER `{read_username}` IDENTIFIED WITH sha256_password BY {{password:String}} SETTINGS "
                f"readonly = 1 CONST, max_execution_time = {self.settings.query_max_execution_time} MAX {self.settings.query_max_execution_time}, "
                f"max_rows_to_read = {self.settings.query_max_rows_to_read} MAX {self.settings.query_max_rows_to_read}, "
                f"max_result_rows = {self.settings.query_max_result_rows} MAX {self.settings.query_max_result_rows}, "
                "result_overflow_mode = 'throw' CONST",
                parameters={"password": read_password},
            )
            self.client.command(f"GRANT `{reader_role}` TO `{read_username}`")
        server_version = tuple(
            int(part) for part in self.client.query("SELECT version()").result_rows[0][0].split(".")[:2]
        )
        if server_version >= (26, 9):
            self.client.command(
                f"CREATE USER IF NOT EXISTS `{analyst_username}` IDENTIFIED WITH sha256_password BY {{password:String}}",
                parameters={"password": analyst_password},
            )
            self.client.command(f"ALTER USER `{analyst_username}` RESET SETTINGS")
            self.client.command(
                f"ALTER USER `{analyst_username}` IDENTIFIED WITH sha256_password BY {{password:String}} SETTINGS "
                "readonly = 1 CONST, max_execution_time = 3600 CONST, "
                "max_result_rows = 10000 MAX 10000, max_rows_to_read = 1000000 MAX 1000000, "
                "max_bytes_to_read = 268435456 CONST, max_result_bytes = 10485760 CONST, "
                "add_http_cors_header = 1 CONST, show_data_lake_catalogs_in_system_tables = 1 CONST, "
                "database_datalake_require_metadata_access = 0 CONST, log_comment CHANGEABLE_IN_READONLY, "
                "skip_unavailable_shards = 1 CONST",
                parameters={"password": analyst_password},
            )
            self.client.command(f"GRANT `{reader_role}` TO `{analyst_username}`")

    def _row(self, event):
        payload = event["payload"]
        occurred_at = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
        if occurred_at.tzinfo is None or not 1900 <= occurred_at.year <= 2299:
            raise ValueError("event timestamp is outside ClickHouse range")
        ids = [
            event["organization_id"], payload.get("customer_id", 0), payload.get("subscription_id", 0),
            payload.get("plan_id", 0), payload.get("invoice_id", 0), payload.get("payment_attempt_id", 0),
        ]
        if any(isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 2 ** 64 for value in ids):
            raise ValueError("event identifier is outside ClickHouse range")
        values = [Decimal(str(payload.get("amount", payload.get("total", "0")))), Decimal(str(payload.get("mrr_delta", "0")))]
        normalized = []
        for value in values:
            try:
                candidate = value.quantize(Decimal("0.0001"))
            except InvalidOperation:
                raise ValueError("event money is outside ClickHouse range")
            if not value.is_finite() or value != candidate or abs(candidate) >= Decimal("100000000000000"):
                raise ValueError("event money is outside ClickHouse range")
            normalized.append(candidate)
        values = normalized
        schema_version = event["schema_version"]
        if isinstance(schema_version, bool) or not isinstance(schema_version, int) or not 0 <= schema_version < 2 ** 8:
            raise ValueError("schema version is outside ClickHouse range")
        attempts = payload.get("attempts_to_success", 0)
        if isinstance(attempts, bool) or not isinstance(attempts, int) or not 0 <= attempts < 2 ** 16:
            raise ValueError("attempt count is outside ClickHouse range")
        provider_response = payload.get("provider_response", {})
        if not isinstance(provider_response, dict):
            raise ValueError("provider response must be an object")
        decline_reason = provider_response.get("status", "")
        string_values = [
            payload.get("currency", ""), payload.get("movement_type", "none"),
            payload.get("status", ""), decline_reason,
        ]
        if any(not isinstance(value, str) for value in string_values):
            raise ValueError("event text field must be a string")
        is_recovery = payload.get("is_recovery", False)
        if not isinstance(is_recovery, bool):
            raise ValueError("recovery flag must be a boolean")
        canceled_reason = payload.get("canceled_reason")
        if canceled_reason is not None and not isinstance(canceled_reason, str):
            raise ValueError("cancellation reason must be a string or null")
        return [
            event["event_id"], event["event_type"], event["schema_version"], event["organization_id"], occurred_at,
            int(payload.get("customer_id", 0)), int(payload.get("subscription_id", 0)), int(payload.get("plan_id", 0)),
            int(payload.get("invoice_id", 0)), int(payload.get("payment_attempt_id", 0)), values[0], payload.get("currency", ""),
            values[1], payload.get("movement_type", "none"), payload.get("status", ""),
            json.dumps(payload, separators=(",", ":"), sort_keys=True), int(is_recovery),
            decline_reason, attempts, canceled_reason or "",
        ]

    def validate_event(self, event):
        self._row(event)

    def insert_events(self, events):
        rows = [self._row(event) for event in events]
        if rows:
            self.client.insert(f"`{self.settings.clickhouse_database}`.billing_events", rows, column_names=COLUMNS)

    def ping(self):
        self.client.query(f"SELECT 1 FROM `{self.settings.clickhouse_database}`.billing_events LIMIT 0")
        return True

    def close(self):
        self.client.close()
