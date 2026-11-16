import os
import subprocess
import sys
from pathlib import Path

import yaml


def test_production_reader_process_starts_without_a_signing_secret():
    root = Path(__file__).resolve().parents[1]
    env = {name: value for name, value in os.environ.items() if not name.startswith((
        'DJANGO_', 'POSTGRES_', 'CELERY_', 'WEBHOOK_', 'REDIS_', 'ANALYTICS_', 'CLICKHOUSE_', 'SMTP_', 'NOTIFICATION',
    ))}
    env.update(
        DJANGO_SECRET_KEY='synthetic-django-secret', WEBHOOK_SECRET='synthetic-webhook-secret',
        DJANGO_DEBUG='False', POSTGRES_HOST='localhost', POSTGRES_DB='fixture',
        POSTGRES_USER='fixture', POSTGRES_PASSWORD='synthetic-db-secret',
        CELERY_BROKER_URL='redis://localhost:6379/0', REDIS_THROTTLE_URL='redis://localhost:6379/1',
        CLICKHOUSE_URL='http://clickhouse.invalid:8123', CLICKHOUSE_READ_USERNAME='fixture_reader',
        CLICKHOUSE_READ_PASSWORD='synthetic-reader-secret', ANALYTICS_JWT_SECRET='',
    )
    result = subprocess.run([sys.executable, '-c', 'import config.settings'], cwd=root, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_analytics_processes_receive_only_explicit_service_configuration():
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / 'docker-compose.yml').read_text())
    forbidden = {'DJANGO_SECRET_KEY', 'WEBHOOK_SECRET', 'POSTGRES_PASSWORD', 'SMTP_PASSWORD'}
    for name in ('analytics-api', 'analytics-consumer', 'analytics-migrate'):
        service = compose['services'][name]
        assert not service.get('env_file'), name
        assert not forbidden.intersection(service.get('environment', {})), name
    for name in ('analytics-consumer', 'analytics-migrate'):
        assert not compose['services'][name].get('environment', {}).get('ANALYTICS_JWT_SECRET'), name
