"""LP-90: python manage.py consume_events [--once]

The consumer of the order events stream (the Compose "events" container).
Reads the stream in the consumer group EVENTS_GROUP, applies each event once
(reservations.events.handle) and acknowledges it. Without --once it runs
forever; if Redis is down it waits and tries again, and the events wait in
the stream and the outbox meanwhile.
"""

import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from reservations import events


class Command(BaseCommand):
    help = "Apply order events from the Redis Stream (at least once, duplicates skipped)."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Read one batch, then exit.")

    def handle(self, *args, once=False, **options):
        if not settings.REDIS_URL:
            raise CommandError("REDIS_URL is not set: there is no stream to read.")
        while True:
            close_old_connections()
            try:
                client = events._client()
                if client is None:
                    raise ConnectionError("Redis was unreachable a moment ago")
                events.ensure_group(client)
                applied, duplicates = events.consume_once(client, block_ms=None if once else 5000)
                if applied or duplicates or once:
                    self.stdout.write(f"applied={applied} duplicates={duplicates}")
            except Exception as error:  # noqa: BLE001 - keep running; events wait in the stream
                events._failed("consume")
                self.stderr.write(f"Could not read events ({type(error).__name__}); trying again.")
                if once:
                    raise CommandError("Redis is not reachable.") from None
                time.sleep(settings.REDIS_RETRY_SECONDS)
            if once:
                return
