"""LP-95: delivery steps (only forward), one notification and one event per
step, Delivered marks the order Paid, and cancellation by step."""

import uuid
from unittest import mock

from rest_framework.test import APIClient

from . import collection_views, delivery_client, events
from .collection import can_undo
from .models import Notification, NotificationKind, Order, OutboxEvent, Status, SyncState
from .test_lp19_checkout import URL, token
from .test_lp94_delivery import DeliveryTestCase

SHOP = {"id": 3, "branches": [{"id": 7, "name": "Hamra"}]}
OPERATOR_ID = 900
STEPS = ["REQUESTED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]
COURIER = {"courier_name": "Rami", "courier_phone": "+961 3 123 456"}


class StepTestCase(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(collection_views, "operator_shop", return_value=(200, SHOP))
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch.object(delivery_client, "advance_job", side_effect=self.fake_advance)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.shop_client = APIClient()
        self.shop_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token(OPERATOR_ID, role='SHOP_OPERATOR')}")
        self.ref = self.deliver((41, 1)).json()["reservation_ref"]

    def fake_advance(self, ref, step, courier_name="", courier_phone=""):
        """Like the Delivery service: one step forward at a time; a repeat answers the same."""
        if self.delivery.down:
            return delivery_client.UNKNOWN, None
        job = self.delivery.jobs[str(ref)]
        if job["status"] == step:
            return delivery_client.DONE, {"order_ref": str(ref), "status": step}
        if STEPS.index(step) != STEPS.index(job["status"]) + 1:
            return delivery_client.REFUSED, {"code": "steps_only_forward", "detail": "Out of order."}
        if step == "OUT_FOR_DELIVERY" and not (courier_name and courier_phone):
            return delivery_client.REFUSED, {"code": "courier_required",
                                             "detail": "Enter the courier's name and phone number."}
        job["status"] = step
        return delivery_client.DONE, {"order_ref": str(ref), "status": step}

    def step(self, step, **courier):
        return self.shop_client.post(f"/api/shop/reservations/{self.ref}/delivery-step", {"step": step, **courier},
                                     format="json")

    def walk_to(self, last):
        for step in STEPS[1:STEPS.index(last) + 1]:
            response = self.step(step, **(COURIER if step == "OUT_FOR_DELIVERY" else {}))
            self.assertEqual(response.status_code, 200, response.content)

    def order(self):
        return Order.objects.get(reservation_ref=self.ref)


class StepsOnlyForwardTests(StepTestCase):
    """Done when: steps only move forward."""

    def test_the_restaurant_moves_through_every_step(self):
        self.walk_to("DELIVERED")
        order = self.order()
        self.assertEqual(order.delivery_step, "DELIVERED")
        self.assertEqual(self.delivery.jobs[self.ref]["status"], "DELIVERED")

    def test_a_step_cannot_be_skipped(self):
        response = self.step("PREPARING")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "steps_only_forward"))
        self.assertEqual(self.order().delivery_step, "REQUESTED")
        self.assertEqual(self.delivery.jobs[self.ref]["status"], "REQUESTED")

    def test_a_step_never_goes_back(self):
        self.walk_to("PREPARING")
        response = self.step("ACCEPTED")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "steps_only_forward"))
        self.assertEqual(self.order().delivery_step, "PREPARING")

    def test_out_for_delivery_needs_the_courier(self):
        self.walk_to("PREPARING")
        response = self.step("OUT_FOR_DELIVERY")
        self.assertEqual((response.status_code, response.json()["code"]), (400, "courier_required"))
        self.assertEqual(self.order().delivery_step, "PREPARING")

    def test_delivered_marks_the_order_paid_for_good(self):
        self.walk_to("DELIVERED")
        order = self.order()
        self.assertEqual((order.status, order.sync_state), (Status.COLLECTED, SyncState.CONSUME_PENDING))
        self.assertIsNotNone(order.collected_at)
        self.assertFalse(can_undo(order))

    def test_delivery_down_changes_nothing(self):
        self.delivery.down = True
        response = self.step("ACCEPTED")
        self.assertEqual((response.status_code, response.json()["code"]), (503, "delivery_unavailable"))
        self.assertEqual(self.order().delivery_step, "REQUESTED")
        self.assertFalse(Notification.objects.filter(kind__startswith="DELIVERY_").exists())

    def test_a_pickup_order_has_no_delivery_steps(self):
        pickup_ref = self.reserve((42, 1)).json()["reservation_ref"]
        response = self.shop_client.post(f"/api/shop/reservations/{pickup_ref}/delivery-step", {"step": "ACCEPTED"},
                                         format="json")
        self.assertEqual((response.status_code, response.json()["code"]), (409, "not_delivery"))

    def test_another_shops_order_is_not_found(self):
        with mock.patch.object(collection_views, "operator_shop",
                               return_value=(200, {"id": 99, "branches": [{"id": 70, "name": "Other"}]})):
            self.assertEqual(self.step("ACCEPTED").status_code, 404)

    def test_the_pickup_code_cannot_pay_a_delivery_order(self):
        order = self.order()
        lookup = self.shop_client.post("/api/shop/reservations/lookup",
                                       {"branch_id": 7, "pickup_code": order.pickup_code}, format="json")
        collect = self.shop_client.post(f"/api/shop/reservations/{self.ref}/collect",
                                        {"branch_id": 7, "version": 0, "cash_received": True}, format="json")
        self.assertEqual((lookup.status_code, lookup.json()["code"]), (409, "delivery_order"))
        self.assertEqual((collect.status_code, collect.json()["code"]), (409, "delivery_order"))
        self.assertEqual(self.order().status, Status.CONFIRMED)


class OneNotificationPerStepTests(StepTestCase):
    """Done when: one notification per step (and one event), never depending on the broker."""

    KINDS = [NotificationKind.DELIVERY_ACCEPTED, NotificationKind.DELIVERY_PREPARING,
             NotificationKind.DELIVERY_ON_THE_WAY, NotificationKind.DELIVERY_DELIVERED]

    def test_each_step_creates_one_notification(self):
        self.walk_to("DELIVERED")
        kinds = list(Notification.objects.filter(order=self.order(), kind__startswith="DELIVERY_")
                     .values_list("kind", flat=True))
        self.assertEqual(sorted(kinds), sorted(self.KINDS))
        # LP-98 wording.
        self.assertEqual(Notification.objects.get(kind=NotificationKind.DELIVERY_ON_THE_WAY).message,
                         "Out for delivery with Rami")

    def test_repeating_a_step_creates_nothing_new(self):
        self.walk_to("ACCEPTED")
        again = self.step("ACCEPTED")
        self.assertEqual(again.status_code, 200)
        self.assertEqual(Notification.objects.filter(kind=NotificationKind.DELIVERY_ACCEPTED).count(), 1)
        self.assertEqual(OutboxEvent.objects.filter(event_type="DeliveryAccepted").count(), 1)

    def test_each_step_publishes_one_event_without_personal_details(self):
        self.walk_to("DELIVERED")
        types = list(OutboxEvent.objects.filter(reservation_ref=self.ref).values_list("event_type", flat=True))
        for kind in ("DeliveryAccepted", "DeliveryPreparing", "DeliveryOutForDelivery", "DeliveryDelivered"):
            self.assertEqual(types.count(kind), 1, kind)
        self.assertEqual(types.count("OrderPaid"), 1)
        payload = OutboxEvent.objects.get(event_type="DeliveryOutForDelivery").payload
        text = str(payload)
        for secret in ("Rami", "+961", "Bliss", self.order().pickup_code):
            self.assertNotIn(secret, text)

    def test_the_consumer_never_makes_a_second_notification(self):
        self.walk_to("PREPARING")
        event = OutboxEvent.objects.get(event_type="DeliveryPreparing")
        self.assertTrue(events.handle(event.event_id, event.event_type, event.payload))
        self.assertFalse(events.handle(event.event_id, event.event_type, event.payload))
        self.assertEqual(Notification.objects.filter(kind=NotificationKind.DELIVERY_PREPARING).count(), 1)

    def test_notifications_exist_even_while_the_broker_is_down(self):
        with self.settings(REDIS_URL=""):
            self.walk_to("ACCEPTED")
        self.assertTrue(Notification.objects.filter(kind=NotificationKind.DELIVERY_ACCEPTED).exists())
        self.assertFalse(OutboxEvent.objects.filter(event_type="DeliveryAccepted",
                                                    published_at__isnull=False).exists())


class CancellationByStepTests(StepTestCase):
    """Done when: customer cancel blocked after Preparing; the restaurant
    may cancel until Out for delivery."""

    def customer_cancel(self):
        return self.client.post(f"{URL}/{self.ref}/cancel")

    def shop_cancel(self):
        return self.shop_client.post(f"/api/shop/reservations/{self.ref}/cancel", {"reason": "Food ran out"},
                                     format="json")

    def test_the_customer_may_cancel_before_preparing(self):
        self.walk_to("ACCEPTED")
        self.assertEqual(self.customer_cancel().status_code, 200)
        self.assertEqual(self.order().status, Status.CANCELLED)

    def test_the_customer_cannot_cancel_once_preparing(self):
        self.walk_to("PREPARING")
        response = self.customer_cancel()
        self.assertEqual((response.status_code, response.json()["code"]), (409, "delivery_in_progress"))
        self.assertEqual(self.order().status, Status.CONFIRMED)

    def test_the_customer_cannot_cancel_once_out_for_delivery(self):
        self.walk_to("OUT_FOR_DELIVERY")
        self.assertEqual(self.customer_cancel().json()["code"], "delivery_in_progress")

    def test_a_delivery_order_is_not_cancelled_by_the_pickup_time(self):
        order = self.order()
        Order.objects.filter(pk=order.pk).update(pick_up_by=order.created_at)
        self.assertEqual(self.customer_cancel().status_code, 200)

    def test_the_restaurant_may_cancel_while_preparing(self):
        self.walk_to("PREPARING")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.shop_cancel().status_code, 200)
        self.assertEqual(self.order().cancel_reason, "Food ran out")
        self.assertEqual(self.delivery.jobs[self.ref]["status"], "CANCELLED")
        self.assertTrue(Notification.objects.filter(kind=NotificationKind.SHOP_CANCELLED).exists())

    def test_the_restaurant_cannot_cancel_once_out_for_delivery(self):
        self.walk_to("OUT_FOR_DELIVERY")
        response = self.shop_cancel()
        self.assertEqual((response.status_code, response.json()["code"]), (409, "out_for_delivery"))
        self.assertEqual(self.order().status, Status.CONFIRMED)

    def test_a_cancelled_delivery_does_not_move_any_more(self):
        self.customer_cancel()
        self.assertEqual(self.step("ACCEPTED").json()["code"], "already_cancelled")

    def test_the_order_shows_its_step(self):
        self.walk_to("ACCEPTED")
        body = self.client.get(f"{URL}/{self.ref}").json()
        self.assertEqual((body["delivery_step"], body["delivery_step_label"]), ("ACCEPTED", "Accepted"))
        pickup = self.client.get(f"{URL}/{self.reserve((42, 1)).json()['reservation_ref']}").json()
        self.assertIsNone(pickup["delivery_step"])


class UnknownStepTests(StepTestCase):
    def test_unknown_steps_are_refused(self):
        for step in ("REQUESTED", "CANCELLED", "", None):
            with self.subTest(step=step):
                self.assertEqual(self.step(step).status_code, 400)
        response = self.shop_client.post(f"/api/shop/reservations/{uuid.uuid4()}/delivery-step",
                                         {"step": "ACCEPTED"}, format="json")
        self.assertEqual(response.status_code, 404)
