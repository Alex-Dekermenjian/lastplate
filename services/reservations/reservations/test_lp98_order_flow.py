"""LP-98: an order is placed only once it is paid (card) and the restaurant's
side has it (delivery), synchronously; "Order placed!" once; the step
wording; "Payment declined" instead of "Cancelled by customer"."""

import uuid
from unittest import mock

from django.test import override_settings

from . import delivery_client, payment_client
from .models import Notification, NotificationKind, Order, RefundState, Status
from .test_lp19_checkout import URL
from .test_lp94_delivery import WHERE, DeliveryTestCase
from .test_lp95_delivery_steps import COURIER, StepTestCase
from .test_lp96_payment import DECLINED, GOOD, FakePayment

PLACED = "Order placed! We sent it to Cedar Bakery."
UNREACHABLE = "We couldn't reach the restaurant, nothing was charged, please try again"


@override_settings(PAYMENT_SERVICE_KEY="test-payment-key")
class FlowTestCase(DeliveryTestCase):
    def setUp(self):
        super().setUp()
        for offer in self.market.offers.values():
            offer["shop"]["name"] = "Cedar Bakery"
        self.payment = FakePayment()
        patcher = mock.patch.multiple(payment_client, charge=self.payment.charge, refund=self.payment.refund)
        patcher.start()
        self.addCleanup(patcher.stop)

    def online(self, delivery=False, *items):
        body = {"request_key": str(uuid.uuid4()), "lines": self.lines(*(items or ((41, 2),))),
                "payment_method": "ONLINE"}
        if delivery:
            body.update(fulfilment="DELIVERY", delivery=dict(WHERE))
        response = self.client.post(URL, body, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["reservation_ref"]

    def pay(self, ref, card=GOOD):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"{URL}/{ref}/pay", {"card": card}, format="json")

    def placed_notifications(self):
        return list(Notification.objects.filter(kind=NotificationKind.ORDER_PLACED).values_list("message", flat=True))


class CashFlowTests(FlowTestCase):
    """2. Cash: placed as soon as the customer confirms."""

    def test_cash_pickup_is_placed_at_once_with_one_notification(self):
        response = self.reserve((41, 1))
        self.assertEqual((response.status_code, response.json()["status"]), (201, "CONFIRMED"))
        self.assertEqual(self.placed_notifications(), [PLACED])

    def test_cash_delivery_is_placed_once_the_restaurant_side_has_it(self):
        response = self.deliver((41, 1))
        self.assertEqual((response.status_code, response.json()["status"]), (201, "CONFIRMED"))
        self.assertEqual([job["order_ref"] for job in self.delivery.created], [response.json()["reservation_ref"]])
        self.assertEqual(self.placed_notifications(), [PLACED])

    def test_a_repeated_checkout_never_says_it_twice(self):
        key = str(uuid.uuid4())
        self.deliver((41, 1), key=key)
        self.deliver((41, 1), key=key)
        self.assertEqual(len(self.placed_notifications()), 1)
        self.assertEqual(len(self.delivery.created), 1)


class RestaurantUnreachableTests(FlowTestCase):
    """3. Sending to the restaurant is synchronous; a failure places nothing."""

    def test_delivery_down_places_nothing_and_releases_the_stock(self):
        self.delivery.down = True
        response = self.deliver((41, 2))
        self.assertEqual((response.status_code, response.json()["detail"]), (409, UNREACHABLE))
        self.assertEqual(Order.objects.get().status, Status.NOT_RESERVED)
        self.assertEqual(self.market.free(41), 3)
        self.assertEqual(self.placed_notifications(), [])

    def test_a_refused_job_places_nothing_either(self):
        with mock.patch.object(delivery_client, "create_job", return_value=delivery_client.FAULT):
            response = self.deliver((41, 1))
        self.assertEqual(response.json()["code"], "restaurant_unreachable")
        self.assertEqual(self.market.free(41), 3)

    def test_a_paid_delivery_the_restaurant_cannot_take_is_refunded(self):
        ref = self.online(True)
        self.assertEqual(self.delivery.created, [])  # nothing sent before the payment
        self.delivery.down = True
        response = self.pay(ref)
        self.assertEqual((response.status_code, response.json()["detail"]), (409, UNREACHABLE))
        order = Order.objects.get(reservation_ref=ref)
        self.assertEqual((order.status, order.refund_state), (Status.CANCELLED, RefundState.REFUNDED))
        self.assertEqual(self.payment.refunds, [ref])
        self.assertEqual(self.market.free(41), 3)
        self.assertEqual(self.placed_notifications(), [])
        self.assertEqual(self.client.get(f"{URL}/{ref}").json()["status_label"], "Not placed")

    def test_pickup_never_waits_for_the_delivery_service(self):
        self.delivery.down = True
        self.assertEqual(self.reserve((41, 1)).status_code, 201)


class CardFlowTests(FlowTestCase):
    """1. Card: placed only after the payment succeeded."""

    def test_nothing_is_placed_before_the_payment(self):
        self.online()
        self.assertEqual(self.placed_notifications(), [])

    def test_a_paid_pickup_is_placed_with_one_notification(self):
        ref = self.online()
        self.assertEqual(self.pay(ref).json()["status"], "CONFIRMED")
        self.assertEqual(self.placed_notifications(), [PLACED])

    def test_a_paid_delivery_goes_to_the_restaurant_then_is_placed(self):
        ref = self.online(True)
        response = self.pay(ref)
        self.assertEqual(response.json()["status"], "CONFIRMED")
        self.assertEqual([job["order_ref"] for job in self.delivery.created], [ref])
        self.assertEqual(self.placed_notifications(), [PLACED])

    def test_a_declined_card_says_payment_declined(self):
        ref = self.online()
        self.pay(ref, DECLINED)
        self.assertEqual(self.client.get(f"{URL}/{ref}").json()["status_label"], "Payment declined")
        self.assertEqual(self.client.get(URL).json()["orders"][0]["status_label"], "Payment declined")
        self.assertEqual(self.placed_notifications(), [])

    def test_a_customer_cancel_still_says_cancelled(self):
        ref = self.reserve((41, 1)).json()["reservation_ref"]
        self.client.post(f"{URL}/{ref}/cancel")
        self.assertEqual(self.client.get(f"{URL}/{ref}").json()["status_label"], "Cancelled")


class StepWordingTests(StepTestCase):
    """4. One notification per step, with the restaurant and courier names."""

    def test_each_step_says_what_happened(self):
        Order.objects.filter(reservation_ref=self.ref).update(shop_name="Cedar Bakery")
        self.walk_to("DELIVERED")
        messages = dict(Notification.objects.filter(kind__startswith="DELIVERY_").values_list("kind", "message"))
        self.assertEqual(messages, {
            NotificationKind.DELIVERY_ACCEPTED: "Accepted by Cedar Bakery",
            NotificationKind.DELIVERY_PREPARING: "Your food is being prepared",
            NotificationKind.DELIVERY_ON_THE_WAY: f"Out for delivery with {COURIER['courier_name']}",
            NotificationKind.DELIVERY_DELIVERED: "Delivered. Enjoy!",
        })
