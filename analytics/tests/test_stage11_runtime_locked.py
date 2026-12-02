import pytest


@pytest.mark.parametrize('unused', ['CLICKHOUSE_USERNAME', 'CLICKHOUSE_READ_USERNAME'])
def test_runtime_can_omit_the_other_process_principal(monkeypatch, unused):
    from analytics.app.config import Settings

    monkeypatch.setenv('CLICKHOUSE_USERNAME', 'fixture_writer')
    monkeypatch.setenv('CLICKHOUSE_READ_USERNAME', 'fixture_reader')
    monkeypatch.setenv(unused, '')
    settings = Settings()
    field = 'clickhouse_username' if unused == 'CLICKHOUSE_USERNAME' else 'clickhouse_read_username'
    assert getattr(settings, field) == ''
