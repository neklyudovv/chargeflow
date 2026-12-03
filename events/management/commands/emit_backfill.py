from datetime import datetime, time, timezone

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_date

from events.models import AnalyticsFact
from events.replay import replay_facts


class Command(BaseCommand):
    help = "Replay retained analytics facts; events pruned before ledger migration cannot be reconstructed"

    def add_arguments(self, parser):
        parser.add_argument("--since", required=True)

    def handle(self, *args, **options):
        since = parse_date(options["since"])
        if since is None:
            raise CommandError("--since must use YYYY-MM-DD")
        if not settings.REDIS_EVENTS_URL:
            raise CommandError("REDIS_EVENTS_URL must be configured")
        facts = AnalyticsFact.objects.filter(
            occurred_at__gte=datetime.combine(since, time.min, tzinfo=timezone.utc),
        ).order_by("id")
        try:
            sent = replay_facts(facts, settings.REDIS_EVENTS_URL)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"replayed {sent} analytics facts")
