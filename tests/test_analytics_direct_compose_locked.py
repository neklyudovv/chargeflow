import json
import os
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize("port", [None, "58100"])
def test_analytics_api_is_direct_and_loopback_only(port):
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ}
    for name in (
        "DJANGO_SECRET_KEY", "WEBHOOK_SECRET", "POSTGRES_PASSWORD",
        "ANALYTICS_JWT_SECRET", "CLICKHOUSE_PASSWORD", "CLICKHOUSE_READ_PASSWORD",
    ):
        env[name] = "synthetic-compose-contract-secret-32-bytes"
    env.pop("ANALYTICS_PORT", None)
    if port is not None:
        env["ANALYTICS_PORT"] = port
    result = subprocess.run(
        ["docker", "compose", "--env-file", ".env.example", "config", "--no-env-resolution", "--format", "json"],
        cwd=root, env=env, text=True, capture_output=True, check=True,
    )
    services = json.loads(result.stdout)["services"]
    assert "dashboard" not in services
    bindings = services["analytics-api"].get("ports", [])
    assert [(item["host_ip"], str(item["published"]), item["target"]) for item in bindings] == [
        ("127.0.0.1", port or "8100", 8100),
    ]
