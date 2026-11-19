import pytest

from analytics.tests.test_stage11_acceptance import auth, stack


@pytest.mark.parametrize('format', ['json', 'csv'])
def test_authenticated_reports_are_not_stored_in_http_caches(stack, format):
    _, _, client, _ = stack
    response = client.get('/v1/overview', params={
        'from': '2026-01-01', 'to': '2026-02-01', 'currency': 'USD', 'format': format,
    }, headers=auth())
    assert response.status_code == 200
    assert response.headers.get('cache-control') == 'no-store'
