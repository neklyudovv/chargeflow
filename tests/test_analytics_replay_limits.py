from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from events.services import record_event


@override_settings(REDIS_EVENTS_URL='redis://fixture', ANALYTICS_REPLAY_WAIT_SECONDS=1)
def test_backfill_does_not_trim_an_unconsumed_backlog(organization):
    record_event(organization.pk, 'payment.succeeded', {'amount': '12.50', 'currency': 'USD'})
    with patch('redis.Redis.from_url') as connect:
        client = connect.return_value
        client.xinfo_groups.return_value = [{'name': 'analytics', 'lag': 1000000, 'pending': 0}]
        with pytest.raises(CommandError, match='backlog'):
            call_command('emit_backfill', since='2000-01-01', stdout=StringIO())
        client.pipeline.assert_not_called()
