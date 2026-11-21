import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone


@pytest.mark.django_db(transaction=True)
def test_existing_events_are_marked_processed_and_migration_reverses():
    executor = MigrationExecutor(connection)
    executor.migrate([("events", "0001_initial")])
    old_apps = executor.loader.project_state([("events", "0001_initial")]).apps
    old_apps.get_model("events", "OutboxMessage").objects.create(
        event_type="invoice.paid", organization_id=1, payload={}, occurred_at=timezone.now(),
    )
    executor = MigrationExecutor(connection)
    executor.migrate([("events", "0002_webhook_fanout_state")])
    apps = executor.loader.project_state([("events", "0002_webhook_fanout_state")]).apps
    assert apps.get_model("events", "OutboxMessage").objects.get().webhook_processed_at is not None
    executor.migrate([("events", "0001_initial")])
    executor = MigrationExecutor(connection)
    reversed_apps = executor.loader.project_state([("events", "0001_initial")]).apps
    fields = {field.name for field in reversed_apps.get_model("events", "OutboxMessage")._meta.fields}
    assert "webhook_processed_at" not in fields
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
