"""Demo clock: moving the clock back deletes the orders from "the future" and
makes orders that were cancelled, paid or expired after the new time Reserved again."""

from unittest import mock

from django.test import TestCase
from rest_framework.test import APIClient

from config import demo_clock

from . import marketplace_client
from .models import (Actor, NotDeletable, Notification, NotificationKind, Order, OrderEvent, OrderLine, Rating,
                     Status, StrikeRemoval, SyncState)
from .checkout import item_ref
from .notifications import notify
from .orders import change_status
from .test_lp17_orders import beirut, place, reserved

URL = "/api/demo/rewind"


class RewindTestCase(TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(demo_clock, "enabled", return_value=True))
        self.stock_calls = []

        def fake_rewind(since, refs):
            self.stock_calls.append((since, [str(ref) for ref in refs]))
            return len(refs)

        self.enterContext(mock.patch.object(marketplace_client, "demo_rewind", side_effect=fake_rewind))
        # Marketplace's answer for each order that is asked to be Reserved again.
        self.restore_calls = []
        self.food_is_free = True

        def fake_restore(groups):
            self.restore_calls.append([[str(ref) for ref in group] for group in groups])
            return [self.food_is_free] * len(groups)

        self.enterContext(mock.patch.object(marketplace_client, "demo_restore", side_effect=fake_restore))
        self.api = APIClient()

    def rewind(self, since):
        return self.api.post(URL, {"since": since.isoformat()}, format="json")


class RewindTests(RewindTestCase):
    def setUp(self):
        super().setUp()
        self.earlier = place(ordered_at=beirut(17, 0))
        self.later = place(ordered_at=beirut(22, 5), customer_user_id=102)

    def test_an_order_placed_after_the_new_time_is_deleted_for_good(self):
        response = self.rewind(beirut(17, 48))

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["orders_removed"], 1)
        self.assertEqual(list(Order.objects.values_list("pk", flat=True)), [self.earlier.pk])

    def test_its_lines_and_history_go_with_it(self):
        change_status(self.later, Status.CONFIRMED, actor=Actor.SYSTEM, sync_state=SyncState.SYNCED)

        self.rewind(beirut(17, 48))

        self.assertFalse(OrderLine.objects.filter(order_id=self.later.pk).exists())
        self.assertFalse(OrderEvent.objects.filter(order_id=self.later.pk).exists())
        self.assertTrue(OrderLine.objects.filter(order_id=self.earlier.pk).exists())
        self.assertTrue(OrderEvent.objects.filter(order_id=self.earlier.pk).exists())

    def test_an_expired_order_and_its_strike_removal_go_too(self):
        change_status(self.later, Status.EXPIRED, actor=Actor.SYSTEM, sync_state=SyncState.SYNCED)
        StrikeRemoval.objects.create(order=Order.objects.get(pk=self.later.pk), reason="demo", removed_by_user_id=1)

        response = self.rewind(beirut(17, 48))

        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(StrikeRemoval.objects.exists())
        self.assertFalse(Order.objects.filter(pk=self.later.pk).exists())

    def test_a_notification_sent_after_the_new_time_goes_even_though_its_order_stays(self):
        notify(self.earlier, NotificationKind.TEN_MINUTES_LEFT, "Soon.", beirut(17, 30))
        notify(self.earlier, NotificationKind.EXPIRED, "Expired.", beirut(22, 50))

        self.rewind(beirut(18, 0))

        self.assertEqual(list(Notification.objects.filter(order=self.earlier).values_list("kind", flat=True)),
                         [NotificationKind.TEN_MINUTES_LEFT])
        self.assertTrue(Order.objects.filter(pk=self.earlier.pk).exists())

    def test_a_notification_sent_exactly_at_the_new_time_stays(self):
        notify(self.earlier, NotificationKind.EXPIRED, "Expired.", beirut(18, 0))

        self.rewind(beirut(18, 0))

        self.assertEqual(Notification.objects.count(), 1)

    def test_every_notification_of_a_deleted_order_goes_with_it(self):
        notify(self.later, NotificationKind.TEN_MINUTES_LEFT, "Soon.", beirut(22, 40))

        self.rewind(beirut(17, 48))

        self.assertEqual(Notification.objects.count(), 0)

    def test_the_notice_can_be_sent_again_when_the_event_happens_again(self):
        notify(self.earlier, NotificationKind.EXPIRED, "Expired.", beirut(22, 50))
        self.rewind(beirut(18, 0))

        self.assertTrue(notify(self.earlier, NotificationKind.EXPIRED, "Expired again.", beirut(22, 50)))

    def test_marketplace_is_asked_to_put_the_food_back_with_the_deleted_orders_references(self):
        self.rewind(beirut(17, 48))

        self.assertEqual(self.stock_calls, [(beirut(17, 48), [str(self.later.reservation_ref)])])

    def test_moving_to_a_time_after_every_order_deletes_nothing(self):
        response = self.rewind(beirut(23, 0))

        self.assertEqual(response.json()["orders_removed"], 0)
        self.assertEqual(Order.objects.count(), 2)

    def test_it_does_not_come_back_when_the_clock_passes_that_time_again(self):
        self.rewind(beirut(17, 48))
        self.rewind(beirut(23, 30))

        self.assertEqual(Order.objects.count(), 1)

    def test_nothing_is_deleted_when_marketplace_cannot_put_the_food_back(self):
        with mock.patch.object(marketplace_client, "demo_rewind",
                               side_effect=marketplace_client.MarketplaceUnavailable("down")):
            response = self.rewind(beirut(17, 48))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(Order.objects.count(), 2)

    def test_no_notification_is_deleted_when_marketplace_cannot_put_the_food_back(self):
        notify(self.earlier, NotificationKind.EXPIRED, "Expired.", beirut(22, 50))
        with mock.patch.object(marketplace_client, "demo_rewind",
                               side_effect=marketplace_client.MarketplaceUnavailable("down")):
            self.rewind(beirut(17, 48))

        self.assertEqual(Notification.objects.count(), 1)

    def test_the_rest_of_the_app_still_cannot_delete_orders(self):
        with self.assertRaises(NotDeletable):
            Order.objects.all().delete()
        with self.assertRaises(NotDeletable):
            self.earlier.delete()


class ReservedAgainTests(RewindTestCase):
    """An order placed and Reserved at 17:00, then cancelled, paid or expired later."""

    def setUp(self):
        super().setUp()
        self.order = place(ordered_at=beirut(17, 0))
        self.order = change_status(self.order, Status.CONFIRMED, actor=Actor.SYSTEM,
                                   sync_state=SyncState.SYNCED, now=beirut(17, 0))

    def end(self, to_status, at, actor=Actor.SYSTEM, reason="", sync_state=SyncState.SYNCED, order=None):
        order = order or self.order
        return change_status(order, to_status, actor=actor, reason=reason, sync_state=sync_state, now=at)

    def expire(self, at=beirut(19, 5)):
        return self.end(Status.EXPIRED, at, reason="Not picked up")

    def fresh(self):
        return Order.objects.get(pk=self.order.pk)

    def events(self, status):
        return OrderEvent.objects.filter(order=self.order, to_status=status)

    def assertReservedAgain(self):
        order = self.fresh()
        self.assertEqual((order.status, order.sync_state), (Status.CONFIRMED, SyncState.SYNCED))
        self.assertEqual((order.cancelled_by, order.cancel_reason), ("", ""))
        self.assertIsNone(order.collected_at)
        self.assertIsNone(order.consumption_started_at)

    # --- expired

    def test_an_order_that_expired_later_is_reserved_again(self):
        self.expire()

        response = self.rewind(beirut(18, 30))

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["orders_restored"], 1)
        self.assertReservedAgain()
        self.assertFalse(self.events(Status.EXPIRED).exists())
        self.assertTrue(self.events(Status.CONFIRMED).exists())

    def test_its_expiry_notification_and_strike_removal_go(self):
        self.expire()
        notify(self.order, NotificationKind.EXPIRED, "Expired.", beirut(19, 5))
        StrikeRemoval.objects.create(order=self.fresh(), reason="demo", removed_by_user_id=1)

        self.rewind(beirut(18, 30))

        # Only what happened after 18:30 goes. The notice from when the order was
        # placed (17:00, LP-98) was true then and stays.
        self.assertFalse(Notification.objects.filter(kind=NotificationKind.EXPIRED).exists())
        self.assertFalse(StrikeRemoval.objects.exists())

    def test_it_can_expire_again_when_the_clock_passes_the_pick_up_time(self):
        self.expire()
        self.rewind(beirut(18, 30))

        from .timers import expire_due_orders
        with mock.patch("reservations.timers.release_items"):
            expire_due_orders(now=beirut(19, 30))

        self.assertEqual(self.fresh().status, Status.EXPIRED)

    def test_marketplace_is_asked_to_hold_the_food_of_that_order_again(self):
        self.expire()

        self.rewind(beirut(18, 30))

        self.assertEqual(self.restore_calls, [[[str(item_ref(self.order, 41))]]])

    # --- cancelled by the customer or the restaurant

    def test_an_order_the_customer_cancelled_later_is_reserved_again(self):
        self.end(Status.CANCELLED, beirut(17, 30), actor=Actor.CUSTOMER, sync_state=SyncState.RELEASE_PENDING)

        response = self.rewind(beirut(17, 15))

        self.assertEqual(response.json()["orders_restored"], 1)
        self.assertReservedAgain()
        self.assertFalse(self.events(Status.CANCELLED).exists())

    def test_an_order_the_restaurant_cancelled_later_is_reserved_again_and_its_notice_goes(self):
        self.end(Status.CANCELLED, beirut(17, 30), actor=Actor.SHOP, reason="Sold out",
                 sync_state=SyncState.SHOP_CANCEL_PENDING)
        self.assertTrue(Notification.objects.filter(order=self.order).exists())

        self.rewind(beirut(17, 15))

        self.assertReservedAgain()
        self.assertFalse(Notification.objects.filter(order=self.order, kind=NotificationKind.SHOP_CANCELLED).exists())

    def test_a_cancellation_before_the_new_time_stays(self):
        self.end(Status.CANCELLED, beirut(17, 30), actor=Actor.CUSTOMER, sync_state=SyncState.RELEASE_PENDING)

        response = self.rewind(beirut(17, 45))

        self.assertEqual(response.json()["orders_restored"], 0)
        self.assertEqual(self.fresh().status, Status.CANCELLED)
        self.assertEqual(self.restore_calls, [])

    # --- paid

    def test_an_order_paid_later_is_reserved_again(self):
        self.end(Status.COLLECTED, beirut(17, 40), actor=Actor.SHOP, sync_state=SyncState.CONSUME_PENDING)

        response = self.rewind(beirut(17, 20))

        self.assertEqual(response.json()["orders_restored"], 1)
        self.assertReservedAgain()
        self.assertFalse(self.events(Status.COLLECTED).exists())

    def test_a_payment_that_was_undone_after_the_new_time_leaves_no_history(self):
        self.end(Status.COLLECTED, beirut(17, 40), actor=Actor.SHOP, sync_state=SyncState.CONSUME_PENDING)
        change_status(self.fresh(), Status.CONFIRMED, actor=Actor.SHOP, undo_collection=True, now=beirut(17, 41))

        response = self.rewind(beirut(17, 20))

        self.assertEqual(response.json()["orders_restored"], 1)
        self.assertReservedAgain()
        self.assertEqual(list(OrderEvent.objects.filter(order=self.order).values_list("to_status", flat=True)),
                         [Status.PROCESSING, Status.CONFIRMED])
        self.assertEqual(self.restore_calls, [])

    # --- every case

    def test_rewinding_to_after_it_happened_changes_nothing(self):
        self.expire()

        response = self.rewind(beirut(19, 10))

        self.assertEqual(response.json()["orders_restored"], 0)
        self.assertEqual(self.fresh().status, Status.EXPIRED)
        self.assertEqual(self.restore_calls, [])

    def test_rewinding_to_before_it_was_placed_deletes_it(self):
        self.expire()

        response = self.rewind(beirut(16, 0))

        self.assertEqual(response.json()["orders_removed"], 1)
        self.assertEqual(response.json()["orders_restored"], 0)
        self.assertFalse(Order.objects.filter(pk=self.order.pk).exists())

    def test_it_keeps_its_status_when_the_food_was_sold_to_someone_else(self):
        self.expire()
        self.food_is_free = False

        response = self.rewind(beirut(18, 30))

        self.assertEqual(response.json()["orders_restored"], 0)
        self.assertEqual(self.fresh().status, Status.EXPIRED)
        self.assertTrue(self.events(Status.EXPIRED).exists())

    def test_it_keeps_its_status_when_its_pickup_code_is_in_use_by_another_open_order(self):
        self.expire()
        other = place(ordered_at=beirut(17, 5), customer_user_id=103)
        Order.objects.filter(pk=other.pk).update(pickup_code=self.order.pickup_code)

        response = self.rewind(beirut(18, 30))

        self.assertEqual(response.json()["orders_restored"], 0)
        self.assertEqual(self.fresh().status, Status.EXPIRED)
        self.assertEqual(self.restore_calls, [])

    def test_an_order_that_never_got_reserved_is_left_alone(self):
        never = place(ordered_at=beirut(17, 10), customer_user_id=104)
        self.end(Status.CANCELLED, beirut(17, 30), actor=Actor.CUSTOMER, sync_state=SyncState.RELEASE_PENDING,
                 order=never)

        response = self.rewind(beirut(17, 20))

        self.assertEqual(response.json()["orders_restored"], 0)
        self.assertEqual(Order.objects.get(pk=never.pk).status, Status.CANCELLED)

    def test_nothing_changes_when_marketplace_cannot_hold_the_food_again(self):
        self.expire()
        with mock.patch.object(marketplace_client, "demo_restore",
                               side_effect=marketplace_client.MarketplaceUnavailable("down")):
            response = self.rewind(beirut(18, 30))

        self.assertEqual(response.status_code, 503)
        self.assertEqual(self.fresh().status, Status.EXPIRED)
        self.assertTrue(self.events(Status.EXPIRED).exists())

    def test_rewinding_twice_is_harmless(self):
        self.expire()
        self.rewind(beirut(18, 30))
        response = self.rewind(beirut(18, 0))

        self.assertEqual(response.json()["orders_restored"], 0)
        self.assertEqual(self.fresh().status, Status.CONFIRMED)

    def test_the_rest_of_the_app_still_cannot_change_a_status_around_the_rules(self):
        self.expire()
        self.rewind(beirut(18, 30))

        with self.assertRaises(Exception):
            Order.objects.filter(pk=self.order.pk).update(status=Status.CANCELLED)


class RatingRewindTests(RewindTestCase):
    """LP-81: a rating given after the new time was never given."""

    def setUp(self):
        super().setUp()
        self.order = place(ordered_at=beirut(17, 0))
        change_status(self.order, Status.CONFIRMED, actor=Actor.SYSTEM, sync_state=SyncState.SYNCED, now=beirut(17, 0))
        self.order = change_status(self.order, Status.COLLECTED, actor=Actor.SHOP,
                                   sync_state=SyncState.CONSUME_PENDING, now=beirut(17, 40))

    def rate(self, at):
        return Rating.objects.create(order=self.order, customer_user_id=self.order.customer_user_id,
                                     shop_id=self.order.shop_id, stars=5, comment="Great", created_at=at)

    def test_a_rating_given_after_the_new_time_goes_and_the_order_can_be_rated_again(self):
        self.rate(beirut(17, 50))

        self.rewind(beirut(17, 45))

        self.assertEqual(Rating.objects.count(), 0)
        self.assertEqual(Order.objects.get(pk=self.order.pk).status, Status.COLLECTED)

    def test_a_rating_given_before_the_new_time_stays(self):
        self.rate(beirut(17, 50))

        self.rewind(beirut(18, 0))

        self.assertEqual(Rating.objects.count(), 1)

    def test_the_rating_of_an_order_that_is_unpaid_by_the_rewind_goes_too(self):
        self.rate(beirut(17, 50))

        response = self.rewind(beirut(17, 20))

        self.assertEqual(response.json()["orders_restored"], 1)
        self.assertEqual(Rating.objects.count(), 0)
        self.assertEqual(Order.objects.get(pk=self.order.pk).status, Status.CONFIRMED)

    def test_the_rating_of_a_deleted_order_goes_with_it(self):
        self.rate(beirut(17, 50))

        self.rewind(beirut(16, 0))

        self.assertEqual((Order.objects.count(), Rating.objects.count()), (0, 0))


class RewindRefusalTests(RewindTestCase):
    def test_it_does_not_exist_when_the_clock_is_off(self):
        order = place(ordered_at=beirut(22, 5))
        with mock.patch.object(demo_clock, "enabled", return_value=False):
            response = self.rewind(beirut(17, 48))

        self.assertEqual(response.status_code, 404)
        self.assertTrue(Order.objects.filter(pk=order.pk).exists())

    def test_a_missing_or_naive_time_is_refused(self):
        place(ordered_at=beirut(22, 5))

        for body in ({}, {"since": "tomorrow"}, {"since": "2026-11-20T10:00:00"}, {"since": 5}):
            with self.subTest(body=body):
                self.assertEqual(self.api.post(URL, body, format="json").status_code, 400)
        self.assertEqual(Order.objects.count(), 1)
