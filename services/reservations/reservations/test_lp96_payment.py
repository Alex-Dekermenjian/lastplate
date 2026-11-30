"""LP-96: paying online. The synchronous payment saga, refunds as
compensation, one notification and one event per outcome, nothing sensitive
stored or logged, and cash exactly as before."""

import logging
import uuid
from datetime import timedelta
from unittest import mock

from django.db import connection
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import collection_views, events, payment_client, timers
from .models import Notification, NotificationKind, Order, OutboxEvent, RefundState, Status
from .test_lp19_checkout import URL, CheckoutTestCase, token

GOOD = {"number": "4242 4242 4242 4242", "expiry": "12/30", "cvc": "123"}
DECLINED = {**GOOD, "number": "4000 0000 0000 0002"}
NO_FUNDS = {**GOOD, "number": "4000 0000 0000 9995"}
OTHER = {**GOOD, "number": "5555 5555 5555 4444"}
REAL_CHARGE = payment_client.charge
REAL_REFUND = payment_client.refund
SHOP = {"id": 3, "branches": [{"id": 7, "name": "Hamra"}]}


class FakePayment:
    """Like the Payment service: test cards, idempotent by order."""

    OUTCOMES = {"4242424242424242": ("SUCCEEDED", ""), "4000000000000002": ("DECLINED", "Card declined"),
                "4000000000009995": ("FAILED", "Insufficient funds")}

    def __init__(self):
        self.down = False
        self.charges, self.refunds, self.payments = [], [], {}

    def charge(self, order, card):
        if self.down:
            return payment_client.UNAVAILABLE, None
        ref = str(order.reservation_ref)
        self.charges.append(ref)
        if ref in self.payments:
            return self.payments[ref]["status"], self.payments[ref]
        number = card["number"].replace(" ", "")
        if number not in self.OUTCOMES:
            return payment_client.INVALID, {"code": "use_test_card", "detail": "Use a test card"}
        status, message = self.OUTCOMES[number]
        self.payments[ref] = {"order_ref": ref, "status": status, "failure_message": message,
                              "card_last4": number[-4:], "transaction_id": str(uuid.uuid4())}
        return status, self.payments[ref]

    def refund(self, ref, reason):
        if self.down:
            return payment_client.UNAVAILABLE, None
        self.refunds.append(str(ref))
        payment = self.payments.get(str(ref))
        if payment is None or payment["status"] not in ("SUCCEEDED", "REFUNDED"):
            return payment_client.DONE, None
        payment["status"] = "REFUNDED"
        return payment_client.DONE, payment


@override_settings(PAYMENT_SERVICE_KEY="test-payment-key", PAYMENT_SERVICE_URL="http://payment.test")
class PaymentTestCase(CheckoutTestCase):
    def setUp(self):
        super().setUp()
        self.payment = FakePayment()
        patcher = mock.patch.multiple(payment_client, charge=self.payment.charge, refund=self.payment.refund)
        patcher.start()
        self.addCleanup(patcher.stop)

    def reserve_online(self, *items):
        body = {"request_key": str(uuid.uuid4()), "lines": self.lines(*(items or ((41, 2),))),
                "payment_method": "ONLINE"}
        response = self.client.post(URL, body, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["reservation_ref"]

    def pay(self, ref, card=GOOD):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"{URL}/{ref}/pay", {"card": card}, format="json")

    def order(self, ref):
        return Order.objects.get(reservation_ref=ref)

    def shop_client(self):
        shop = APIClient()
        shop.credentials(HTTP_AUTHORIZATION=f"Bearer {token(900, role='SHOP_OPERATOR')}")
        return shop


class CashUnchangedTests(PaymentTestCase):
    def test_an_order_without_a_choice_is_cash_and_reserved_at_once(self):
        response = self.reserve((41, 1))
        body = response.json()
        self.assertEqual((response.status_code, body["status"], body["payment_method"], body["paid_online"]),
                         (201, "CONFIRMED", "CASH", False))
        self.assertEqual(self.payment.charges, [])

    def test_a_cash_order_cannot_be_paid_online(self):
        ref = self.reserve((41, 1)).json()["reservation_ref"]
        self.assertEqual(self.pay(ref).json()["code"], "not_online")

    def test_a_cash_handover_still_needs_the_cash(self):
        ref = self.reserve((41, 1)).json()["reservation_ref"]
        with mock.patch.object(collection_views, "operator_shop", return_value=(200, SHOP)):
            response = self.shop_client().post(f"/api/shop/reservations/{ref}/collect",
                                               {"branch_id": 7, "version": 0}, format="json")
        self.assertEqual(response.json()["code"], "cash_required")


class SuccessPathTests(PaymentTestCase):
    def test_pay_online_holds_the_stock_while_waiting_for_payment(self):
        ref = self.reserve_online((41, 2))
        self.assertEqual(self.order(ref).status, Status.PAYMENT_PENDING)
        self.assertEqual(self.market.free(41), 1)  # 3 - 2 held
        self.assertEqual(self.client.get(f"{URL}/{ref}").json()["status_label"], "Awaiting payment")
        self.assertEqual(self.payment.charges, [])

    def test_a_good_card_reserves_the_order_and_marks_it_paid_online(self):
        ref = self.reserve_online()
        response = self.pay(ref)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual((body["status"], body["paid_online"], body["card_last4"]), ("CONFIRMED", True, "4242"))
        order = self.order(ref)
        self.assertIsNotNone(order.paid_online_at)
        self.assertIsNotNone(order.payment_transaction_id)
        self.assertEqual(Notification.objects.filter(order=order, kind=NotificationKind.PAYMENT_SUCCEEDED).count(), 1)
        types = list(OutboxEvent.objects.filter(reservation_ref=ref).values_list("event_type", flat=True))
        self.assertEqual((types.count("PaymentSucceeded"), types.count("OrderPlaced")), (1, 1))

    def test_paying_again_never_charges_twice(self):
        ref = self.reserve_online()
        self.pay(ref)
        again = self.pay(ref)
        self.assertEqual((again.status_code, again.json()["status"]), (200, "CONFIRMED"))
        self.assertEqual(self.payment.charges, [ref])

    def test_a_paid_online_handover_does_not_ask_for_cash(self):
        ref = self.reserve_online()
        self.pay(ref)
        with mock.patch.object(collection_views, "operator_shop", return_value=(200, SHOP)):
            response = self.shop_client().post(f"/api/shop/reservations/{ref}/collect",
                                               {"branch_id": 7, "version": 0}, format="json")
        self.assertNotEqual(response.json().get("code"), "cash_required")


class DeclinedTests(PaymentTestCase):
    def test_a_declined_card_cancels_the_order_and_releases_the_stock(self):
        ref = self.reserve_online((41, 2))
        response = self.pay(ref, DECLINED)
        self.assertEqual((response.status_code, response.json()["code"]), (402, "payment_declined"))
        self.assertIn("Card declined", response.json()["detail"])
        order = self.order(ref)
        self.assertEqual(order.status, Status.CANCELLED)
        self.assertEqual(self.market.free(41), 3)  # all back on sale
        self.assertIsNone(order.paid_online_at)
        self.assertEqual(Notification.objects.filter(order=order, kind=NotificationKind.PAYMENT_FAILED).count(), 1)
        self.assertEqual(OutboxEvent.objects.filter(reservation_ref=ref, event_type="PaymentFailed").count(), 1)

    def test_insufficient_funds_does_the_same_with_its_reason(self):
        ref = self.reserve_online()
        response = self.pay(ref, NO_FUNDS)
        self.assertEqual(response.status_code, 402)
        self.assertIn("Insufficient funds", response.json()["detail"])
        self.assertEqual(self.order(ref).status, Status.CANCELLED)
        self.assertEqual(self.client.get(f"{URL}/{ref}").json()["payment_failure"], "Insufficient funds")

    def test_another_card_is_refused_and_the_order_still_waits(self):
        ref = self.reserve_online()
        response = self.pay(ref, OTHER)
        self.assertEqual((response.status_code, response.json()["detail"]), (400, "Use a test card"))
        self.assertEqual(self.order(ref).status, Status.PAYMENT_PENDING)
        self.assertEqual(self.pay(ref, GOOD).json()["status"], "CONFIRMED")

    def test_the_customer_can_try_again_with_a_new_order(self):
        self.pay(self.reserve_online(), DECLINED)
        second = self.reserve_online()
        self.assertEqual(self.pay(second).status_code, 200)


class PaymentTimeoutTests(PaymentTestCase):
    """The user's rule: a Payment timeout releases the stock and confirms nothing."""

    def test_a_payment_timeout_releases_the_stock_and_confirms_nothing(self):
        ref = self.reserve_online((41, 2))
        self.assertEqual(self.market.free(41), 1)
        # The real client, with Payment timing out.
        with mock.patch.object(payment_client, "charge", REAL_CHARGE), \
                mock.patch.object(payment_client, "refund", REAL_REFUND), \
                mock.patch.object(payment_client, "urlopen", side_effect=TimeoutError()) as opened:
            response = self.pay(ref)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["detail"], "Payment unavailable, try again or pay cash")
        order = self.order(ref)
        self.assertEqual(order.status, Status.CANCELLED)
        self.assertIsNone(order.paid_online_at)
        self.assertFalse(order.events.filter(to_status=Status.CONFIRMED).exists())
        self.assertEqual(self.market.free(41), 3)
        self.assertEqual(opened.call_args_list[0][1]["timeout"], 5)
        # Unknown outcome: a refund is still asked for, until Payment answers.
        self.assertEqual(order.refund_state, RefundState.REFUND_PENDING)
        self.assertEqual(timers.run_timers()["refunds_retried"], 1)
        self.assertEqual(self.order(ref).refund_state, "")

    def test_payment_down_does_the_same(self):
        self.payment.down = True
        ref = self.reserve_online()
        self.assertEqual(self.pay(ref).json()["code"], "payment_unavailable")
        self.assertEqual(self.order(ref).status, Status.CANCELLED)
        self.assertEqual(self.market.free(41), 3)


class RefundTests(PaymentTestCase):
    def paid(self):
        ref = self.reserve_online()
        self.pay(ref)
        return ref

    def test_a_customer_cancel_refunds_automatically(self):
        ref = self.paid()
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"{URL}/{ref}/cancel")
        self.assertEqual(response.status_code, 200)
        # Refunded right after the cancellation committed (in production,
        # before this answer is sent; tests run the commit hooks at the end).
        self.assertEqual(self.order(ref).refund_state, RefundState.REFUNDED)
        self.assertEqual(self.payment.refunds, [ref])
        self.assertEqual(Notification.objects.filter(kind=NotificationKind.PAYMENT_REFUNDED).count(), 1)
        self.assertEqual(OutboxEvent.objects.filter(reservation_ref=ref, event_type="PaymentRefunded").count(), 1)
        self.assertEqual(self.client.get(URL).json()["orders"][0]["refund_state"], "REFUNDED")

    def test_a_restaurant_cancel_refunds_too(self):
        ref = self.paid()
        with mock.patch.object(collection_views, "operator_shop", return_value=(200, SHOP)), \
                self.captureOnCommitCallbacks(execute=True):
            response = self.shop_client().post(f"/api/shop/reservations/{ref}/cancel", {"reason": "Food ran out"},
                                               format="json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.order(ref).refund_state, RefundState.REFUNDED)

    def test_a_refund_payment_missed_is_retried_by_the_timer(self):
        ref = self.paid()
        self.payment.down = True
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{URL}/{ref}/cancel")
        self.assertEqual(self.order(ref).refund_state, RefundState.REFUND_PENDING)
        self.payment.down = False
        timers.run_timers()
        self.assertEqual(self.order(ref).refund_state, RefundState.REFUNDED)

    def test_a_cash_order_cancel_never_refunds(self):
        ref = self.reserve((41, 1)).json()["reservation_ref"]
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"{URL}/{ref}/cancel")
        self.assertEqual(self.payment.refunds, [])


class UnpaidOrdersTests(PaymentTestCase):
    def test_an_order_left_unpaid_is_cancelled_and_its_food_released(self):
        ref = self.reserve_online((41, 2))
        Order.objects.filter(reservation_ref=ref).update(created_at=timezone.now() - timedelta(minutes=16))
        self.assertEqual(timers.run_timers()["unpaid_cancelled"], 1)
        self.assertEqual(self.order(ref).status, Status.CANCELLED)
        self.assertEqual(self.market.free(41), 3)
        self.assertEqual(self.payment.charges, [])

    def test_the_customer_may_cancel_while_waiting_to_pay_and_nothing_is_charged(self):
        ref = self.reserve_online((41, 2))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(f"{URL}/{ref}/cancel").status_code, 200)
        self.assertEqual(self.order(ref).status, Status.CANCELLED)
        self.assertEqual(self.market.free(41), 3)
        self.assertEqual((self.payment.charges, self.payment.refunds), ([], []))


class NothingSensitiveTests(PaymentTestCase):
    def test_only_the_last_four_digits_are_kept_in_reservations(self):
        ref = self.reserve_online()
        self.pay(ref)
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM reservations_order WHERE reservation_ref = %s", [ref])
            row = " | ".join(str(value) for value in cursor.fetchone())
        self.assertNotIn("4242424242424242", row)
        self.assertNotIn("4242 4242", row)
        self.assertIn("| 4242 |", row)
        for event in OutboxEvent.objects.filter(reservation_ref=ref):
            self.assertNotIn("4242", str(event.payload))

    def test_no_log_line_holds_the_card_number_or_cvc(self):
        ref = self.reserve_online()
        with self.assertLogs(level="DEBUG") as captured:
            logging.getLogger("reservations.test").info("start")
            with mock.patch.object(payment_client, "charge", REAL_CHARGE), \
                    mock.patch.object(payment_client, "urlopen", side_effect=TimeoutError()):
                self.pay(ref, {"number": "4242 4242 4242 4242", "expiry": "12/30", "cvc": "987"})
        text = "\n".join(captured.output)
        for secret in ("4242", "987", "12/30"):
            self.assertNotIn(secret, text)


class EventsNeverDecideTests(PaymentTestCase):
    def test_the_consumer_only_makes_sure_the_notification_exists(self):
        ref = self.reserve_online()
        self.pay(ref)
        event = OutboxEvent.objects.get(reservation_ref=ref, event_type="PaymentSucceeded")
        Order.objects.filter(reservation_ref=ref).update(paid_online_at=None)
        self.assertTrue(events.handle(event.event_id, event.event_type, event.payload))
        self.assertIsNone(self.order(ref).paid_online_at)  # the event changed no payment
        self.assertEqual(Notification.objects.filter(kind=NotificationKind.PAYMENT_SUCCEEDED).count(), 1)
