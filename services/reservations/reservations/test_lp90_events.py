"""LP-90: order events on a Redis Stream (transactional outbox + consumer).

Done when:
- one event per change: OrderPlaced, OrderCancelled, OrderPaid, OrderExpired,
  each written with the change and published only after it commits;
- duplicates are ignored: an event delivered twice is applied once;
- ordering works with the broker down, and the events are sent later;
- notifications are created exactly as before, without the broker.
"""

import json
import os
import uuid
from unittest import mock

import redis
from django.conf import settings as django_settings
from django.db import transaction
from django.test import TestCase, override_settings

from . import events
from .models import Actor, Notification, NotificationKind, Order, OutboxEvent, ProcessedEvent, Status
from .orders import change_status
from .test_lp19_checkout import CheckoutTestCase
from .test_lp52_impact import line, order_with

STREAM, GROUP = "test:order-events", "notifications"


class FakeStream:
    """The Redis Stream commands events.py uses, in memory."""

    def __init__(self):
        self.entries, self.pending, self.delivered = [], {}, 0
        self.down = False
        self.group = False

    def _check(self):
        if self.down:
            raise redis.exceptions.ConnectionError("Redis is down (test)")

    def xadd(self, stream, fields, maxlen=None, approximate=True):
        self._check()
        message_id = f"{len(self.entries) + 1}-0".encode()
        self.entries.append((message_id, {k.encode(): v.encode() for k, v in fields.items()}))
        return message_id

    def xgroup_create(self, stream, group, id="0", mkstream=False):
        self._check()
        if self.group:
            raise redis.exceptions.ResponseError("BUSYGROUP Consumer Group name already exists")
        self.group = True

    def xreadgroup(self, group, consumer, streams, count=None, block=None):
        self._check()
        start = next(iter(streams.values()))
        if start == "0":
            entries = [(mid, fields) for mid, fields in self.entries if mid in self.pending]
        else:
            entries = self.entries[self.delivered:]
            self.delivered = len(self.entries)
            for mid, _ in entries:
                self.pending[mid] = True
        return [(STREAM.encode(), entries)] if entries else []

    def xack(self, stream, group, *ids):
        for message_id in ids:
            self.pending.pop(message_id, None)
        return len(ids)


class EventsTestCase(TestCase):
    def setUp(self):
        self.stream = FakeStream()
        settings = self.settings(REDIS_URL="redis://fake:6379/1", REDIS_CLIENT_FACTORY=lambda: self.stream,
                                 EVENTS_STREAM=STREAM, EVENTS_GROUP=GROUP, REDIS_RETRY_SECONDS=30)
        settings.enable()
        self.addCleanup(settings.disable)
        events.reset()
        self.addCleanup(events.reset)

    def committed(self, action):
        with self.captureOnCommitCallbacks(execute=True):
            return action()

    def published(self):
        return [(fields[b"type"].decode(), json.loads(fields[b"payload"])) for _, fields in self.stream.entries]


class OneEventPerChangeTests(EventsTestCase):
    def test_each_change_publishes_exactly_one_event_after_commit(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED, line(41, 1, "1.50", "4.00")))
        self.committed(lambda: change_status(order, Status.COLLECTED, actor=Actor.SHOP))
        other = self.committed(lambda: order_with(Status.CONFIRMED, line(42, 1, "1.50", "4.00")))
        self.committed(lambda: change_status(other, Status.CANCELLED, actor=Actor.CUSTOMER))
        third = self.committed(lambda: order_with(Status.CONFIRMED, line(43, 1, "1.50", "4.00")))
        self.committed(lambda: change_status(third, Status.EXPIRED, actor=Actor.SYSTEM))

        kinds = [kind for kind, _ in self.published()]
        self.assertEqual(kinds, ["OrderPlaced", "OrderPaid", "OrderPlaced", "OrderCancelled",
                                 "OrderPlaced", "OrderExpired"])
        self.assertEqual(OutboxEvent.objects.count(), 6)
        self.assertFalse(OutboxEvent.objects.filter(published_at__isnull=True).exists())
        # Publishing again sends nothing twice.
        self.assertEqual(events.publish_pending(), 0)
        self.assertEqual(len(self.stream.entries), 6)

    def test_changes_that_are_not_events_publish_nothing(self):
        self.committed(lambda: order_with(Status.PROCESSING))
        self.committed(lambda: order_with(Status.NOT_RESERVED))
        self.assertEqual(self.stream.entries, [])
        paid = self.committed(lambda: change_status(order_with(Status.CONFIRMED), Status.COLLECTED,
                                                    actor=Actor.SHOP, sync_state="CONSUME_PENDING"))
        before = len(self.stream.entries)
        self.committed(lambda: change_status(paid, Status.CONFIRMED, actor=Actor.SHOP, undo_collection=True,
                                             reason="Wrong order"))
        self.assertEqual(len(self.stream.entries), before)  # an undone payment is not "placed" again

    def test_nothing_is_published_before_the_change_commits(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        before = len(self.stream.entries)
        with self.captureOnCommitCallbacks(execute=True):
            with transaction.atomic():
                change_status(order, Status.EXPIRED, actor=Actor.SYSTEM)
                self.assertEqual(len(self.stream.entries), before)
        self.assertEqual(self.published()[-1][0], "OrderExpired")

    def test_a_rolled_back_change_has_no_event(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        before = OutboxEvent.objects.count()
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                change_status(order, Status.EXPIRED, actor=Actor.SYSTEM)
                raise RuntimeError("rolled back")
        self.assertEqual(OutboxEvent.objects.count(), before)

    def test_payloads_hold_no_pickup_code_phone_or_name(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        Order.objects.filter(pk=order.pk).update(customer_phone="+961 3 123 456", customer_first_name="Rana")
        self.committed(lambda: change_status(order, Status.CANCELLED, actor=Actor.SHOP, reason="Oven broke"))
        raw = json.dumps(self.published())
        for secret in (order.pickup_code, "123 456", "Rana"):
            self.assertNotIn(secret, raw)
        self.assertEqual(self.published()[-1][1]["reason"], "Oven broke")


class DuplicatesIgnoredTests(EventsTestCase):
    def test_the_same_event_twice_is_applied_once(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        self.committed(lambda: change_status(order, Status.EXPIRED, actor=Actor.SYSTEM))
        row = OutboxEvent.objects.get(event_type="OrderExpired")

        self.assertTrue(events.handle(row.event_id, row.event_type, row.payload))
        self.assertFalse(events.handle(row.event_id, row.event_type, row.payload))
        self.assertEqual(ProcessedEvent.objects.filter(event_id=row.event_id).count(), 1)
        self.assertEqual(Notification.objects.filter(order=order, kind=NotificationKind.EXPIRED).count(), 1)

    def test_a_redelivered_stream_entry_is_skipped(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        self.committed(lambda: change_status(order, Status.CANCELLED, actor=Actor.SHOP, reason="Closed early"))
        events.ensure_group(self.stream)
        events.ensure_group(self.stream)  # already exists: fine
        self.assertEqual(events.consume_once(self.stream, "c1"), (2, 0))
        # The broker delivers the same entries again (at least once).
        self.stream.delivered = 0
        self.assertEqual(events.consume_once(self.stream, "c1"), (0, 2))
        # LP-98: placing it also said "Order placed!"; the cancellation once.
        self.assertEqual(Notification.objects.filter(order=order, kind=NotificationKind.SHOP_CANCELLED).count(), 1)

    def test_an_event_not_acknowledged_before_a_crash_is_read_again(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        self.committed(lambda: change_status(order, Status.EXPIRED, actor=Actor.SYSTEM))
        with mock.patch.object(events, "handle", side_effect=RuntimeError("crash")):
            with self.assertRaises(RuntimeError):
                events.consume_once(self.stream, "c1")
        self.assertTrue(self.stream.pending)
        applied, _ = events.consume_once(self.stream, "c1")
        self.assertEqual(applied, 2)
        self.assertFalse(self.stream.pending)


class NotificationsTests(EventsTestCase):
    def test_the_consumer_makes_the_notification_if_it_is_missing(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        self.committed(lambda: change_status(order, Status.EXPIRED, actor=Actor.SYSTEM))
        Notification.objects.filter(order=order).delete()
        events.consume_once(self.stream, "c1")
        self.assertEqual(Notification.objects.get(order=order).kind, NotificationKind.EXPIRED)

    def test_notifications_are_created_at_once_with_the_broker_down(self):
        order = self.committed(lambda: order_with(Status.CONFIRMED))
        self.stream.down = True
        self.committed(lambda: change_status(order, Status.CANCELLED, actor=Actor.SHOP, reason="Sold out"))
        self.assertTrue(Notification.objects.filter(order=order, kind=NotificationKind.SHOP_CANCELLED).exists())


class BrokerDownTests(CheckoutTestCase):
    def setUp(self):
        super().setUp()
        self.stream = FakeStream()
        settings = self.settings(REDIS_URL="redis://fake:6379/1", REDIS_CLIENT_FACTORY=lambda: self.stream,
                                 EVENTS_STREAM=STREAM, EVENTS_GROUP=GROUP, REDIS_RETRY_SECONDS=30)
        settings.enable()
        self.addCleanup(settings.disable)
        events.reset()
        self.addCleanup(events.reset)

    def published(self):
        return [fields[b"type"].decode() for _, fields in self.stream.entries]

    def test_ordering_works_with_the_broker_down_and_events_are_sent_later(self):
        self.stream.down = True
        with self.captureOnCommitCallbacks(execute=True):
            response = self.reserve((41, 1))
        self.assertEqual(response.status_code, 201, response.content)
        ref = response.json()["reservation_ref"]
        with self.captureOnCommitCallbacks(execute=True):
            cancelled = self.client.post(f"/api/reservations/{ref}/cancel")
        self.assertEqual(cancelled.status_code, 200, cancelled.content)
        self.assertEqual(self.stream.entries, [])
        self.assertEqual(OutboxEvent.objects.filter(published_at__isnull=True).count(), 2)

        self.stream.down = False
        events.reset()  # the retry pause is over
        from .timers import run_timers
        self.assertEqual(run_timers()["events_published"], 2)
        self.assertEqual(self.published(), ["OrderPlaced", "OrderCancelled"])

    def test_without_redis_configured_events_wait_in_the_outbox(self):
        with override_settings(REDIS_URL=""):
            response = self.reserve((41, 1))
            self.assertEqual(response.status_code, 201)
            self.assertEqual(OutboxEvent.objects.filter(published_at__isnull=True).count(), 1)
            self.assertEqual(events.publish_pending(), 0)


@override_settings(EVENTS_STREAM="test:lp90:" + uuid.uuid4().hex, EVENTS_GROUP="notifications",
                   REDIS_CLIENT_FACTORY=None)
class RealRedisTests(TestCase):
    """The same flow against a real Redis Stream (skipped without one)."""

    def setUp(self):
        url = os.environ.get("TEST_REDIS_URL", "")
        if not url:
            self.skipTest("TEST_REDIS_URL is not set")
        settings = self.settings(REDIS_URL=url)
        settings.enable()
        self.addCleanup(settings.disable)
        events.reset()
        self.addCleanup(events.reset)
        self.real = redis.Redis.from_url(url)
        stream = django_settings.EVENTS_STREAM
        self.addCleanup(lambda: self.real.delete(stream))

    def test_publish_consume_and_skip_duplicates(self):
        stream = django_settings.EVENTS_STREAM
        with self.captureOnCommitCallbacks(execute=True):
            order = order_with(Status.CONFIRMED)
        with self.captureOnCommitCallbacks(execute=True):
            change_status(order, Status.EXPIRED, actor=Actor.SYSTEM)
        self.assertEqual(self.real.xlen(stream), 2)
        events.ensure_group(self.real)
        self.assertEqual(events.consume_once(self.real, "test", block_ms=None), (2, 0))
        row = OutboxEvent.objects.get(event_type="OrderExpired")
        self.real.xadd(stream, {"event_id": str(row.event_id), "type": row.event_type,
                                "payload": json.dumps(row.payload)})
        self.assertEqual(events.consume_once(self.real, "test", block_ms=None), (0, 1))
