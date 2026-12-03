import os
import re
from dataclasses import dataclass
from urllib.parse import urlparse


PLACEHOLDER_PREFIXES = ("your-", "change-me", "changeme", "replace-me")


def _positive_int(name, default):
    try:
        value = int(os.environ.get(name, default))
    except ValueError:
        raise ValueError(f"{name} must be a positive integer") from None
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


@dataclass(frozen=True)
class Settings:
    clickhouse_url: str = ""
    clickhouse_username: str = ""
    clickhouse_password: str = ""
    clickhouse_database: str = "analytics"
    clickhouse_read_username: str = ""
    clickhouse_read_password: str = ""
    clickhouse_analyst_username: str = ""
    clickhouse_analyst_password: str = ""
    analytics_jwt_secret: str = ""
    redis_events_url: str = ""
    analytics_redis_url: str = ""
    analytics_throttle_per_minute: int = 60
    query_max_execution_time: int = 5
    query_max_rows_to_read: int = 1000000
    query_max_result_rows: int = 10000
    consumer_heartbeat_path: str = "/tmp/analytics-consumer-heartbeat"

    def __init__(self):
        object.__setattr__(self, "clickhouse_url", os.environ.get("CLICKHOUSE_URL", ""))
        object.__setattr__(self, "clickhouse_username", os.environ.get("CLICKHOUSE_USERNAME", "default"))
        object.__setattr__(self, "clickhouse_password", os.environ.get("CLICKHOUSE_PASSWORD", ""))
        object.__setattr__(self, "clickhouse_database", os.environ.get("CLICKHOUSE_DATABASE", "analytics"))
        object.__setattr__(self, "clickhouse_read_username", os.environ.get("CLICKHOUSE_READ_USERNAME", "analytics_read"))
        object.__setattr__(self, "clickhouse_read_password", os.environ.get("CLICKHOUSE_READ_PASSWORD", ""))
        object.__setattr__(self, "clickhouse_analyst_username", os.environ.get("CLICKHOUSE_ANALYST_USERNAME", ""))
        object.__setattr__(self, "clickhouse_analyst_password", os.environ.get("CLICKHOUSE_ANALYST_PASSWORD", ""))
        object.__setattr__(self, "analytics_jwt_secret", os.environ.get("ANALYTICS_JWT_SECRET", ""))
        object.__setattr__(self, "redis_events_url", os.environ.get("REDIS_EVENTS_URL", ""))
        object.__setattr__(self, "analytics_redis_url", os.environ.get("ANALYTICS_REDIS_URL", ""))
        object.__setattr__(self, "analytics_throttle_per_minute", _positive_int("ANALYTICS_THROTTLE_PER_MINUTE", 60))
        object.__setattr__(self, "query_max_execution_time", _positive_int("ANALYTICS_QUERY_MAX_EXECUTION_TIME", 5))
        object.__setattr__(self, "query_max_rows_to_read", _positive_int("ANALYTICS_QUERY_MAX_ROWS_TO_READ", 1000000))
        object.__setattr__(self, "query_max_result_rows", _positive_int("ANALYTICS_QUERY_MAX_RESULT_ROWS", 10000))
        object.__setattr__(self, "consumer_heartbeat_path", os.environ.get("ANALYTICS_CONSUMER_HEARTBEAT_PATH", "/tmp/analytics-consumer-heartbeat"))
        if self.clickhouse_url:
            parsed = urlparse(self.clickhouse_url)
            if (
                parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"}
            ):
                raise ValueError("CLICKHOUSE_URL must be an HTTP URL")
            try:
                parsed.port
            except ValueError:
                raise ValueError("CLICKHOUSE_URL has an invalid port") from None
        for name, value in {
            "CLICKHOUSE_DATABASE": self.clickhouse_database,
            "CLICKHOUSE_USERNAME": self.clickhouse_username,
            "CLICKHOUSE_READ_USERNAME": self.clickhouse_read_username,
            "CLICKHOUSE_ANALYST_USERNAME": self.clickhouse_analyst_username,
        }.items():
            if value and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
                raise ValueError(f"{name} is invalid")
        if (
            self.clickhouse_username
            and self.clickhouse_read_username
            and self.clickhouse_read_username == self.clickhouse_username
        ):
            raise ValueError("ClickHouse read principal must differ from writer")
        if self.clickhouse_analyst_username and self.clickhouse_analyst_username in {
            self.clickhouse_username,
            self.clickhouse_read_username,
        }:
            raise ValueError("ClickHouse analyst principal must differ from writer and read principals")
        if self.analytics_jwt_secret and (
            len(self.analytics_jwt_secret.encode()) < 32
            or self.analytics_jwt_secret.lower().startswith(PLACEHOLDER_PREFIXES)
        ):
            raise ValueError("ANALYTICS_JWT_SECRET must be at least 32 bytes and non-placeholder")
        if not self.consumer_heartbeat_path.startswith("/"):
            raise ValueError("ANALYTICS_CONSUMER_HEARTBEAT_PATH must be absolute")
