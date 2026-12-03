import json
from datetime import datetime, timedelta, timezone

from analytics.tests.test_stage11_acceptance import auth, fact, stack


def fields(event):
    return {key: json.dumps(value) if key == 'payload' else str(value) for key, value in event.items()}


def test_poison_moves_to_dlq_after_budget_without_blocking_valid_facts(stack):
    from analytics.app.consumer import Consumer

    store, redis, _, _ = stack
    consumer = Consumer(redis, store, consumer_name='poison-fixture')
    invalid = redis.xadd('chargeflow:events', {'payload': 'not-json'})
    valid = fact('payment.succeeded', '01-05', status='success', is_recovery=False)
    redis.xadd('chargeflow:events', fields(valid))
    consumer.run_once(block_ms=1)
    assert store.client.query('SELECT count() FROM billing_events FINAL').result_rows[0][0] == 1
    assert redis.xpending('chargeflow:events', 'analytics')['pending'] == 1
    redis.xclaim('chargeflow:events', 'analytics', 'poison-fixture', 0, [invalid], retrycount=6)
    consumer.process_messages([(invalid, {'payload': 'not-json'})])
    assert redis.xpending('chargeflow:events', 'analytics')['pending'] == 0
    assert redis.xlen('chargeflow:events:dlq') == 1


def test_stale_pending_is_reclaimed_even_while_fresh_facts_arrive(stack):
    from analytics.app.consumer import Consumer

    store, redis, _, _ = stack
    consumer = Consumer(redis, store, consumer_name='live-fixture')
    event = fact('payment.succeeded', '01-05', status='success', is_recovery=False)
    pending_id = redis.xadd('chargeflow:events', fields(event))
    redis.xreadgroup('analytics', 'dead-fixture', {'chargeflow:events': '>'}, count=1)
    redis.xclaim('chargeflow:events', 'analytics', 'dead-fixture', 0, [pending_id], idle=61000)
    fresh = fact('payment.succeeded', '01-06', payment_attempt_id=2, status='success', is_recovery=False)
    redis.xadd('chargeflow:events', fields(fresh))
    for _ in range(2):
        consumer.run_once(block_ms=1)
    assert redis.xpending('chargeflow:events', 'analytics')['pending'] == 0
    assert store.client.query('SELECT count() FROM billing_events FINAL').result_rows[0][0] == 2


def test_opening_customer_cohort_and_invoice_recovery_denominators(stack):
    from decimal import Decimal

    store, _, client, _ = stack
    events = [
        fact('subscription.created', '01-01', mrr_delta='10', movement_type='new'),
        fact('subscription.created', '01-01', subscription_id=2, plan_id=2, mrr_delta='20', movement_type='new'),
        fact('subscription.created', '01-01', subscription_id=3, customer_id=2, mrr_delta='30', movement_type='new'),
        fact('subscription.canceled', '02-03', status='canceled', mrr_delta='-10', movement_type='churn', canceled_at='2026-02-03T00:00:00+00:00', canceled_reason='voluntary'),
        fact('subscription.canceled', '02-04', subscription_id=3, customer_id=2, status='canceled', mrr_delta='-30', movement_type='churn', canceled_at='2026-02-04T00:00:00+00:00', canceled_reason='non_payment'),
        fact('payment.failed', '02-02', payment_attempt_id=1, status='failed', provider_response={'status': 'declined'}),
        fact('payment.failed', '02-03', payment_attempt_id=2, status='failed', provider_response={'status': 'declined'}),
        fact('payment.failed', '02-03', invoice_id=2, payment_attempt_id=3, status='failed', provider_response={'status': 'declined'}),
        fact('payment.succeeded', '02-05', payment_attempt_id=4, status='success', is_recovery=True),
    ]
    store.insert_events(events)
    query = {'from': '2026-02-01', 'to': '2026-03-01', 'currency': 'USD'}
    overview = client.get('/v1/overview', params=query, headers=auth()).json()['data']
    assert Decimal(overview['mrr']) == Decimal('20')
    assert Decimal(overview['arpu']) == Decimal('20')
    churn = client.get('/v1/churn', params=query, headers=auth()).json()['data']
    assert churn['opening_customers'] == 2
    assert churn['logo_churn'] == 0.5
    assert Decimal(churn['opening_mrr']) == Decimal('60')
    assert abs(churn['revenue_churn'] - 2 / 3) < 0.000001
    health = client.get('/v1/payments/health', params=query, headers=auth()).json()['data']
    assert health['recovery_rate'] == 0.5


def test_aggregated_metrics_work_above_the_raw_result_cap(stack):
    from decimal import Decimal

    store, _, client, _ = stack
    historical = [fact('payment.failed', '01-01', payment_attempt_id=index + 1, invoice_id=index + 1, status='failed', provider_response={'status': 'declined'}) for index in range(101)]
    created = fact('subscription.created', '01-01', mrr_delta='12.50', movement_type='new')
    collected = fact('payment.succeeded', '02-01', payment_attempt_id=102, status='success', is_recovery=True)
    store.insert_events([*historical, created, collected])
    store.client.set_client_setting('max_result_rows', 4)
    store.client.set_client_setting('result_overflow_mode', 'throw')
    query = {'from': '2026-02-01', 'to': '2026-02-02', 'currency': 'USD'}
    revenue = client.get('/v1/revenue/timeseries', params=query, headers=auth())
    assert revenue.status_code == 200, revenue.text
    assert sum(Decimal(row['amount']) for row in revenue.json()['data']) == Decimal('12.50')
    overview = client.get('/v1/overview', params=query, headers=auth())
    assert overview.status_code == 200, overview.text
    assert Decimal(overview.json()['data']['mrr']) == Decimal('12.50')


def test_rolling_churn_and_recovery_use_their_own_cohorts(stack):
    store, _, client, _ = stack
    store.insert_events([
        fact('subscription.created', '01-01', mrr_delta='12.50', movement_type='new'),
        fact('subscription.canceled', '01-20', status='canceled', canceled_at='2026-01-20T00:00:00+00:00', canceled_reason='non_payment', mrr_delta='-12.50', movement_type='churn'),
        fact('subscription.created', '01-29', subscription_id=2, customer_id=2, mrr_delta='12.50', movement_type='new'),
        fact('subscription.created', '02-01', subscription_id=3, customer_id=3, mrr_delta='12.50', movement_type='new'),
        fact('payment.failed', '01-30', subscription_id=2, customer_id=2, status='failed', provider_response={'status': 'declined'}),
        fact('payment.succeeded', '02-01', subscription_id=2, customer_id=2, payment_attempt_id=2, status='success', is_recovery=True),
        fact('payment.failed', '02-01', subscription_id=3, customer_id=3, invoice_id=2, payment_attempt_id=3, status='failed', provider_response={'status': 'declined'}),
    ])
    query = {'from': '2026-02-01', 'to': '2026-02-02', 'currency': 'USD'}
    overview = client.get('/v1/overview', params=query, headers=auth()).json()['data']
    assert overview['churn_rate_30d'] == 1
    health = client.get('/v1/payments/health', params=query, headers=auth()).json()['data']
    assert health['recovered_amount'] in ('12.50', '12.5000')
    assert health['recovery_rate'] == 0


def test_dlq_runtime_write_error_does_not_ack_original(stack):
    import pytest
    from redis.exceptions import RedisError
    from analytics.app.consumer import Consumer

    store, redis, _, _ = stack
    consumer = Consumer(redis, store, consumer_name='dlq-write-error')
    message_id = redis.xadd('chargeflow:events', {'payload': 'not-json'})
    redis.xreadgroup('analytics', 'dlq-write-error', {'chargeflow:events': '>'}, count=1)
    redis.xclaim('chargeflow:events', 'analytics', 'dlq-write-error', 0, [message_id], retrycount=6)
    redis.set('chargeflow:events:dlq', 'wrong-type-fixture')
    with pytest.raises(RedisError):
        consumer.process_messages([(message_id, {'payload': 'not-json'})])
    assert redis.xpending('chargeflow:events', 'analytics')['pending'] == 1


def test_dashboard_can_load_all_metric_routes_concurrently(stack):
    from concurrent.futures import ThreadPoolExecutor
    from analytics.tests.test_stage11_acceptance import ROUTES, seed

    store, _, client, _ = stack
    seed(store)
    query = {'from': '2026-01-01', 'to': '2026-02-01', 'currency': 'USD'}
    def load(route):
        response = client.get('/v1/' + route, params=query, headers=auth())
        return route, response.status_code
    with ThreadPoolExecutor(max_workers=9) as pool:
        results = list(pool.map(load, ROUTES))
    assert all(status == 200 for _, status in results), results


def test_partial_signup_month_keeps_retention_denominator_consistent(stack):
    store, _, client, _ = stack
    store.insert_events([
        fact('subscription.created', '01-01', mrr_delta='12.50', movement_type='new'),
        fact('subscription.created', '01-20', subscription_id=2, customer_id=2, mrr_delta='12.50', movement_type='new'),
    ])
    response = client.get('/v1/cohorts/retention', params={
        'from': '2026-01-15', 'to': '2026-02-01', 'currency': 'USD',
    }, headers=auth())
    assert response.status_code == 200
    cohort = response.json()['data'][0]
    assert cohort['size'] == 1
    assert cohort['cells'][0] == {'month': 0, 'retained': 1, 'rate': 1}


def test_contract_nullable_cancellation_reason_does_not_block_the_batch(stack):
    import json
    from analytics.app.consumer import Consumer

    store, redis, _, _ = stack
    consumer = Consumer(redis, store, consumer_name='nullable-cancellation')
    events = [
        fact('invoice.canceled', '01-01', status='canceled', canceled_reason=None),
        fact('payment.succeeded', '01-02', status='success', is_recovery=False),
    ]
    for event in events:
        redis.xadd('chargeflow:events', {
            key: json.dumps(value) if key == 'payload' else str(value) for key, value in event.items()
        })
    consumer.run_once(block_ms=1)
    assert redis.xpending('chargeflow:events', 'analytics')['pending'] == 0
    assert store.client.query('SELECT count() FROM billing_events FINAL').result_rows[0][0] == 2
