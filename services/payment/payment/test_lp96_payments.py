"""LP-96: the demo payment provider: test cards, only the last 4 digits
stored, nothing sensitive in logs, idempotent charges and refunds."""

import logging
import re
import uuid
from datetime import timedelta

from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Payment, PaymentStatus

KEY = "test-reservations-to-payment-key-0123456789"
HEADERS = {"HTTP_X_SERVICE_NAME": "reservations", "HTTP_X_SERVICE_KEY": KEY}
GOOD = "4242 4242 4242 4242"
DECLINED = "4000 0000 0000 0002"
NO_FUNDS = "4000 0000 0000 9995"
CVC = "123"


def expiry():
    later = timezone.localdate() + timedelta(days=400)
    return f"{later:%m}/{later:%y}"


def charge_request(card=GOOD, **changes):
    return {"order_ref": str(uuid.uuid4()), "customer_user_id": 42, "amount": "12.50", "currency": "USD",
            "card_number": card, "expiry": expiry(), "cvc": CVC, **changes}


@override_settings(INTERNAL_SERVICE_KEYS={"reservations": [KEY]})
class PaymentTestCase(TestCase):
    def charge(self, body, **headers):
        return self.client.post("/internal/payments", body, content_type="application/json", **(headers or HEADERS))

    def refund(self, ref):
        return self.client.post(f"/internal/payments/{ref}/refund", {"reason": "Order cancelled"},
                                content_type="application/json", **HEADERS)


class TestCardTests(PaymentTestCase):
    def test_4242_succeeds(self):
        response = self.charge(charge_request())
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual((body["status"], body["card_last4"], body["amount"], body["currency"]),
                         ("SUCCEEDED", "4242", "12.50", "USD"))
        self.assertEqual(str(uuid.UUID(body["transaction_id"])), body["transaction_id"])

    def test_0002_is_declined(self):
        body = self.charge(charge_request(DECLINED)).json()
        self.assertEqual((body["status"], body["failure_code"], body["failure_message"]),
                         ("DECLINED", "card_declined", "Card declined"))

    def test_9995_fails_with_insufficient_funds(self):
        body = self.charge(charge_request(NO_FUNDS)).json()
        self.assertEqual((body["status"], body["failure_message"]), ("FAILED", "Insufficient funds"))

    def test_any_other_card_is_refused_and_nothing_is_recorded(self):
        for card in ("5555 5555 5555 4444", "4242", "", "not a card"):
            with self.subTest(card=card):
                response = self.charge(charge_request(card))
                self.assertEqual((response.status_code, response.json()["detail"]), (400, "Use a test card"))
        self.assertFalse(Payment.objects.exists())

    def test_expiry_and_cvc_are_checked(self):
        self.assertEqual(self.charge(charge_request(expiry="01/20")).json()["code"], "invalid_expiry")
        self.assertEqual(self.charge(charge_request(expiry="13/40")).json()["code"], "invalid_expiry")
        self.assertEqual(self.charge(charge_request(cvc="12")).json()["code"], "invalid_cvc")
        self.assertFalse(Payment.objects.exists())

    def test_a_repeated_charge_never_charges_twice(self):
        body = charge_request()
        first = self.charge(body)
        again = self.charge(body)
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(first.json()["transaction_id"], again.json()["transaction_id"])
        self.assertEqual(Payment.objects.count(), 1)

    def test_the_same_order_with_another_amount_is_refused(self):
        body = charge_request()
        self.charge(body)
        self.assertEqual(self.charge({**body, "amount": "99.00"}).status_code, 409)

    def test_bad_requests_are_refused(self):
        for change in ({"order_ref": "x"}, {"amount": "0"}, {"amount": "-1"}, {"currency": "EUR"},
                       {"customer_user_id": 0}):
            with self.subTest(change=change):
                self.assertEqual(self.charge(charge_request(**change)).status_code, 400)

    def test_only_reservations_with_its_key_may_call(self):
        missing = self.client.post("/internal/payments", charge_request(), content_type="application/json")
        wrong = self.charge(charge_request(), HTTP_X_SERVICE_NAME="reservations", HTTP_X_SERVICE_KEY="nope")
        stranger = self.charge(charge_request(), HTTP_X_SERVICE_NAME="web", HTTP_X_SERVICE_KEY=KEY)
        self.assertEqual((missing.status_code, wrong.status_code, stranger.status_code), (401, 403, 403))
        self.assertFalse(Payment.objects.exists())


class OnlyLastFourStoredTests(PaymentTestCase):
    def test_only_the_last_four_digits_are_stored(self):
        self.charge(charge_request())
        payment = Payment.objects.get()
        self.assertEqual(payment.card_last4, "4242")
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM payment_payment")
            row = " | ".join(str(value) for value in cursor.fetchone())
        for secret in ("4242424242424242", "4242 4242 4242 4242", "42424242"):
            self.assertNotIn(secret, row)
        self.assertNotIn(f"| {CVC} |", f"| {row} |")

    def test_the_card_number_and_cvc_are_never_returned(self):
        text = self.charge(charge_request()).content.decode()
        self.assertNotIn("4242 4242 4242 4242", text)
        self.assertNotIn("4242424242424242", text)
        self.assertNotIn('"cvc"', text)
        self.assertNotIn('"card_number"', text)


class NothingSensitiveInLogsTests(PaymentTestCase):
    def test_no_log_line_holds_the_card_number_or_cvc(self):
        requests_logger = logging.getLogger("lastplate.requests")
        old_level = requests_logger.level
        requests_logger.setLevel(logging.INFO)
        self.addCleanup(requests_logger.setLevel, old_level)
        with self.assertLogs(level="DEBUG") as captured:
            logging.getLogger("payment.test").info("start")
            self.charge(charge_request())
            self.charge(charge_request(DECLINED))
            self.charge(charge_request("5555 5555 5555 4444"))
            self.charge(charge_request(), HTTP_X_SERVICE_NAME="reservations", HTTP_X_SERVICE_KEY="nope")
        text = "\n".join(captured.output)
        self.assertIn("/internal/payments", text)  # the request lines were captured
        # Request IDs are random hex; leave them out before looking for digits.
        text = re.sub(r'"request_id":"[0-9a-f]+"', "", text).replace("/internal/payments", "")
        for secret in ("4242", "4000 0000", "40000000", "5555", "cvc", f'"{CVC}"', f" {CVC}"):
            self.assertNotIn(secret, text)


class RefundTests(PaymentTestCase):
    def test_a_paid_order_is_refunded_once(self):
        body = charge_request()
        self.charge(body)
        first = self.refund(body["order_ref"])
        again = self.refund(body["order_ref"])
        self.assertEqual((first.status_code, again.status_code), (200, 200))
        payment = Payment.objects.get()
        self.assertEqual(payment.status, PaymentStatus.REFUNDED)
        self.assertEqual(first.json()["refunded_at"], again.json()["refunded_at"])

    def test_a_declined_payment_cannot_be_refunded(self):
        body = charge_request(DECLINED)
        self.charge(body)
        self.assertEqual(self.refund(body["order_ref"]).json()["code"], "not_refundable")

    def test_an_unknown_payment_is_not_found(self):
        self.assertEqual(self.refund(uuid.uuid4()).status_code, 404)

    def test_read_a_payment(self):
        body = charge_request()
        self.charge(body)
        response = self.client.get(f"/internal/payments/{body['order_ref']}", **HEADERS)
        self.assertEqual((response.status_code, response.json()["status"]), (200, "SUCCEEDED"))
