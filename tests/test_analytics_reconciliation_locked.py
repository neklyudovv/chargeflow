import json
from unittest.mock import patch

from django.test import override_settings

from events.services import record_event


@override_settings(REDIS_EVENTS_URL="redis://fixture")
def test_reconciliation_repairs_monetary_drift_with_unchanged_raw_payload(organization):
    from events.reconciliation import reconcile_analytics

    row = record_event(organization.pk, 'payment.succeeded', {
        'subscription_id': 1, 'customer_id': 1, 'plan_id': 1, 'invoice_id': 1,
        'payment_attempt_id': 1, 'provider': 'mock', 'status': 'success',
        'currency': 'USD', 'amount': '12.50', 'is_recovery': False,
    })
    projected = {
        'event_id': str(row.event_id), 'event_type': row.event_type,
        'schema_version': row.schema_version, 'organization_id': row.organization_id,
        'occurred_at': row.occurred_at.isoformat(), 'payload': json.dumps(row.payload),
        'amount': '999.0000', 'currency': 'USD', 'mrr_delta': '0.0000',
    }
    with patch('events.reconciliation.clickhouse_query', side_effect=[
        [{'event_count': 1, 'payment_amount': '999.0000', 'currency': 'USD'}], [projected],
    ]), patch('events.reconciliation.replay_facts') as replay:
        checked, repaired = reconcile_analytics()
    assert checked == 1 and repaired == 1
    assert replay.call_count == 1
    assert [fact.event_id for fact in replay.call_args.args[0]] == [row.event_id]


@override_settings(REDIS_EVENTS_URL='redis://fixture')
def test_clean_canonical_projection_is_not_replayed(organization):
    from events.reconciliation import reconcile_analytics

    row = record_event(organization.pk, 'payment.succeeded', {
        'subscription_id': 1, 'customer_id': 1, 'plan_id': 1, 'invoice_id': 1,
        'payment_attempt_id': 1, 'provider': 'mock', 'status': 'success',
        'currency': 'USD', 'amount': '12.50', 'is_recovery': False,
    })
    projected = {
        'event_id': str(row.event_id), 'event_type': row.event_type,
        'schema_version': 1, 'organization_id': row.organization_id,
        'occurred_at': row.occurred_at.isoformat(), 'payload': json.dumps(row.payload),
        'projected_customer_id': 1, 'projected_subscription_id': 1,
        'projected_plan_id': 1, 'projected_invoice_id': 1,
        'projected_amount': '12.5000', 'projected_currency': 'USD',
        'projected_mrr_delta': '0.0000', 'projected_movement_type': 'none',
        'projected_status': 'success',
    }
    with patch('events.reconciliation.clickhouse_query', side_effect=[
        [{'event_count': 1, 'payment_amount': '12.5000'}], [projected],
    ]), patch('events.reconciliation.replay_facts') as replay:
        checked, repaired = reconcile_analytics()
    assert checked == 1 and repaired == 0
    replay.assert_not_called()


@override_settings(REDIS_EVENTS_URL='redis://fixture')
def test_reconciliation_repairs_recovery_projection_drift(organization):
    from events.reconciliation import reconcile_analytics

    row = record_event(organization.pk, 'payment.succeeded', {
        'subscription_id': 1, 'customer_id': 1, 'plan_id': 1, 'invoice_id': 1,
        'payment_attempt_id': 1, 'provider': 'mock', 'status': 'success',
        'currency': 'USD', 'amount': '12.50', 'is_recovery': True,
    })
    projected = {
        'event_id': str(row.event_id), 'event_type': row.event_type,
        'schema_version': 1, 'organization_id': row.organization_id,
        'occurred_at': row.occurred_at.isoformat(), 'payload': json.dumps(row.payload),
        'projected_is_recovery': 0,
    }
    with patch('events.reconciliation.clickhouse_query', side_effect=[
        [{'event_count': 1, 'payment_amount': '12.5000'}], [projected],
    ]), patch('events.reconciliation.replay_facts') as replay:
        checked, repaired = reconcile_analytics()
    assert checked == 1 and repaired == 1
    assert [fact.event_id for fact in replay.call_args.args[0]] == [row.event_id]
