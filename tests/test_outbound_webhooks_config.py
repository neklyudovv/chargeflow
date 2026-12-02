import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


@pytest.mark.parametrize(("name", "value"), [
    ("WEBHOOK_DNS_CONCURRENCY", "0"),
    ("WEBHOOK_MAX_ATTEMPTS", "0"),
    ("WEBHOOK_RETRY_DELAYS", "60,invalid"),
    ("WEBHOOK_IO_TIMEOUT_SECONDS", "31"),
    ("WEBHOOK_TOTAL_TIMEOUT_SECONDS", "0"),
    ("WEBHOOK_LEASE_SECONDS", "301"),
    ("WEBHOOK_BATCH_SIZE", "0"),
    ("WEBHOOK_DELIVERY_RETENTION_DAYS", "366"),
])
def test_webhook_settings_fail_fast_outside_ranges(name, value):
    result = subprocess.run(
        [sys.executable, "-c", "import config.settings"],
        env={**os.environ, name: value}, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert name in result.stderr


def test_openapi_declares_webhook_requests_responses_and_replay_conflict():
    schema = yaml.safe_load((Path(__file__).resolve().parents[1] / "openapi.yaml").read_text())
    endpoints = schema["paths"]["/api/v1/webhook-endpoints/"]
    deliveries = schema["paths"]["/api/v1/webhook-deliveries/{id}/replay/"]
    assert endpoints["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert endpoints["post"]["responses"]["201"]["content"]["application/json"]["schema"]
    assert deliveries["post"]["responses"]["409"]["content"]["application/json"]["schema"]


def test_webhook_queue_has_an_isolated_compose_worker():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "docker-compose.yml").read_text())
    billing = compose["services"]["celery_worker"]["command"]
    webhooks = compose["services"]["webhook_worker"]["command"]
    assert billing[billing.index("-Q") + 1] == "io,batch"
    assert webhooks[webhooks.index("-Q") + 1] == "webhooks"
