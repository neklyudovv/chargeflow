import os
from dataclasses import dataclass


def _positive_int(name, default):
    value = int(os.environ.get(name, default))
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


@dataclass(frozen=True)
class Settings:
    clickhouse_url: str = ""
    clickhouse_username: str = ""
    clickhouse_password: str = ""
    clickhouse_database: str = "analytics"
    clickhouse_read_username: str = ""
    clickhouse_read_password: str = ""
    analytics_jwt_secret: str = ""
    redis_events_url: str = ""
    analytics_redis_url: str = ""
    analytics_throttle_per_minute: int = 60
    query_max_execution_time: int = 5
    query_max_rows_to_read: int = 1000000
    query_max_result_rows: int = 10000

    def __init__(self):
        object.__setattr__(self, "clickhouse_url", os.environ.get("CLICKHOUSE_URL", "http://127.0.0.1:58123"))
        object.__setattr__(self, "clickhouse_username", os.environ.get("CLICKHOUSE_USERNAME", "default"))
        object.__setattr__(self, "clickhouse_password", os.environ.get("CLICKHOUSE_PASSWORD", ""))
        object.__setattr__(self, "clickhouse_database", os.environ.get("CLICKHOUSE_DATABASE", "analytics"))
        object.__setattr__(self, "clickhouse_read_username", os.environ.get("CLICKHOUSE_READ_USERNAME", "analytics_read"))
        object.__setattr__(self, "clickhouse_read_password", os.environ.get("CLICKHOUSE_READ_PASSWORD", ""))
        object.__setattr__(self, "analytics_jwt_secret", os.environ.get("ANALYTICS_JWT_SECRET", ""))
        object.__setattr__(self, "redis_events_url", os.environ.get("REDIS_EVENTS_URL", ""))
        object.__setattr__(self, "analytics_redis_url", os.environ.get("ANALYTICS_REDIS_URL", ""))
        object.__setattr__(self, "analytics_throttle_per_minute", _positive_int("ANALYTICS_THROTTLE_PER_MINUTE", 60))
        object.__setattr__(self, "query_max_execution_time", _positive_int("ANALYTICS_QUERY_MAX_EXECUTION_TIME", 5))
        object.__setattr__(self, "query_max_rows_to_read", _positive_int("ANALYTICS_QUERY_MAX_ROWS_TO_READ", 1000000))
        object.__setattr__(self, "query_max_result_rows", _positive_int("ANALYTICS_QUERY_MAX_RESULT_ROWS", 10000))
