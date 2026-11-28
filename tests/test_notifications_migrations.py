import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from events.models import OutboxMessage


@pytest.mark.django_db(transaction=True)
def test_populated_upgrade_skips_history_and_reversal_preserves_billing(subscription, invoice):
    event = OutboxMessage.objects.create(
        event_type="invoice.failed",
        organization_id=invoice.organization_id,
        payload={"invoice_id": invoice.pk, "dunning_attempt": 0},
        occurred_at=timezone.now(),
    )
    subscription_id = subscription.pk
    invoice_id = invoice.pk

    executor = MigrationExecutor(connection)
    executor.migrate([
        ("notifications", None),
        ("events", "0002_webhook_fanout_state"),
        ("invoices", "0004_invoice_attempt_count_invoice_first_failed_at_and_more"),
        ("subscriptions", "0006_entitlement_boundary"),
    ])
    old_apps = executor.loader.project_state([
        ("events", "0002_webhook_fanout_state"),
        ("invoices", "0004_invoice_attempt_count_invoice_first_failed_at_and_more"),
        ("subscriptions", "0006_entitlement_boundary"),
    ]).apps
    assert old_apps.get_model("invoices", "Invoice").objects.filter(pk=invoice_id).exists()
    assert old_apps.get_model("subscriptions", "Subscription").objects.filter(pk=subscription_id).exists()
    assert "notification_processed_at" not in {
        field.name for field in old_apps.get_model("events", "OutboxMessage")._meta.fields
    }

    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())
    apps = executor.loader.project_state(executor.loader.graph.leaf_nodes()).apps
    upgraded = apps.get_model("events", "OutboxMessage").objects.get(pk=event.pk)
    assert upgraded.notification_processed_at is not None
    assert apps.get_model("invoices", "Invoice").objects.filter(pk=invoice_id).exists()
    assert apps.get_model("subscriptions", "Subscription").objects.filter(pk=subscription_id).exists()
