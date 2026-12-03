from datetime import datetime, time, timezone

from django.core.management.base import BaseCommand, CommandError
from django.utils.dateparse import parse_date

from events.reconciliation import reconcile_analytics


class Command(BaseCommand):
    help = "Compare the analytics ledger with ClickHouse and replay drift"

    def add_arguments(self, parser):
        parser.add_argument("--since")

    def handle(self, *args, **options):
        since = None
        if options["since"]:
            day = parse_date(options["since"])
            if day is None:
                raise CommandError("--since must use YYYY-MM-DD")
            since = datetime.combine(day, time.min, tzinfo=timezone.utc)
        try:
            groups, repaired = reconcile_analytics(since)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"checked {groups} ledger currency groups; replayed {repaired} facts")
