import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]


def load_settings(**changes):
    prefixes = ("DJANGO_", "POSTGRES_", "CELERY_", "WEBHOOK_", "REDIS_THROTTLE_", "SMTP_", "NOTIFICATION_")
    env = {key: value for key, value in os.environ.items() if not key.startswith(prefixes) and key != "DEFAULT_FROM_EMAIL"}
    env.update(
        DJANGO_SECRET_KEY="a" * 60,
        WEBHOOK_SECRET="b" * 60,
        DJANGO_DEBUG="False",
        POSTGRES_HOST="localhost",
        POSTGRES_DB="chargeflow",
        POSTGRES_USER="chargeflow",
        POSTGRES_PASSWORD="c" * 40,
        CELERY_BROKER_URL="redis://localhost:6379/0",
        REDIS_THROTTLE_URL="redis://localhost:6379/1",
    )
    env.update(changes)
    return subprocess.run(
        [sys.executable, "-c", "from config import settings"],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
    )


@pytest.mark.parametrize(("changes", "message"), [
    ({"NOTIFICATIONS_ENABLED": "True", "DEFAULT_FROM_EMAIL": "billing@company.invalid"}, "SMTP_HOST"),
    ({"NOTIFICATIONS_ENABLED": "True", "SMTP_HOST": "smtp.invalid"}, "DEFAULT_FROM_EMAIL"),
    ({"NOTIFICATIONS_ENABLED": "True", "SMTP_HOST": "smtp.invalid", "DEFAULT_FROM_EMAIL": "invalid"}, "valid email"),
])
def test_enabled_notifications_require_valid_smtp_identity(changes, message):
    result = load_settings(**changes)
    assert result.returncode != 0
    assert message in result.stderr


@pytest.mark.parametrize("timeout", ["0", "61", "not-a-number"])
def test_smtp_timeout_is_bounded(timeout):
    result = load_settings(SMTP_TIMEOUT_SECONDS=timeout)
    assert result.returncode != 0
    assert "SMTP_TIMEOUT_SECONDS" in result.stderr


def test_smtp_tls_and_ssl_are_mutually_exclusive():
    result = load_settings(SMTP_USE_TLS="True", SMTP_USE_SSL="True")
    assert result.returncode != 0
    assert "cannot both be enabled" in result.stderr


def test_notification_flags_reject_ambiguous_values():
    result = load_settings(NOTIFICATIONS_ENABLED="yes")
    assert result.returncode != 0
    assert "NOTIFICATIONS_ENABLED must be True or False" in result.stderr


def test_notification_queue_has_an_isolated_compose_worker():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    billing = compose["services"]["celery_worker"]["command"]
    notifications = compose["services"]["notification_worker"]["command"]
    assert billing[billing.index("-Q") + 1] == "io,batch"
    assert notifications[notifications.index("-Q") + 1] == "notifications"
