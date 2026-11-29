import json
import os
from pathlib import Path
import subprocess

import pytest


@pytest.fixture(params=[None, "58100"])
def direct_compose(request, tmp_path):
    port = request.param
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ}
    for name in (
        "DJANGO_SECRET_KEY", "WEBHOOK_SECRET", "POSTGRES_PASSWORD",
        "ANALYTICS_JWT_SECRET", "CLICKHOUSE_PASSWORD", "CLICKHOUSE_READ_PASSWORD", "CLICKHOUSE_ANALYST_PASSWORD",
    ):
        env[name] = "synthetic-compose-contract-secret-32-bytes"
    env.update(POSTGRES_USER="chargeflow", POSTGRES_DB="chargeflow",
               CLICKHOUSE_USERNAME="analytics_writer", CLICKHOUSE_READ_USERNAME="analytics_read",
               CLICKHOUSE_ANALYST_USERNAME="analytics_analyst")
    (tmp_path / ".env").write_text(
        "CLICKHOUSE_ANALYST_USERNAME=analytics_analyst\n"
        "CLICKHOUSE_ANALYST_PASSWORD=synthetic-compose-contract-secret-32-bytes\n"
    )
    env.pop("CLICKHOUSE_HTTP_PORT", None)
    env.pop("ANALYTICS_PORT", None)
    if port is not None:
        env["ANALYTICS_PORT"] = port
        env["CLICKHOUSE_HTTP_PORT"] = "58101"
    result = subprocess.run(
        ["docker", "compose", "--project-directory", str(tmp_path), "--env-file", str(root / ".env.example"),
         "-f", str(root / "docker-compose.yml"), "config", "--format", "json"],
        cwd=root, env=env, text=True, capture_output=True, check=True,
    )
    services = json.loads(result.stdout)["services"]
    return services, port


def test_analytics_api_is_direct_and_loopback_only(direct_compose):
    services, port = direct_compose
    assert "dashboard" not in services
    bindings = services["analytics-api"].get("ports", [])
    assert [(item["host_ip"], str(item["published"]), item["target"]) for item in bindings] == [
        ("127.0.0.1", port or "8100", 8100),
    ]


def test_clickhouse_ui_is_loopback_http_on_26_9(direct_compose):
    services, port = direct_compose
    assert services["clickhouse"]["image"] == "clickhouse/clickhouse-server:26.9"
    bindings = services["clickhouse"].get("ports", [])
    assert [(item["host_ip"], str(item["published"]), item["target"]) for item in bindings] == [
        ("127.0.0.1", "58101" if port else "8123", 8123),
    ]


def test_analyst_credentials_are_migration_only(direct_compose):
    services, _ = direct_compose
    for name, service in services.items():
        if name != "analytics-migrate":
            assert service.get("environment", {}).get("CLICKHOUSE_ANALYST_PASSWORD") in (None, ""), name
    assert services["analytics-migrate"]["environment"]["CLICKHOUSE_ANALYST_USERNAME"] == "analytics_analyst"
    assert services["analytics-migrate"]["environment"]["CLICKHOUSE_ANALYST_PASSWORD"] == "synthetic-compose-contract-secret-32-bytes"
