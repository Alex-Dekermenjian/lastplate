"""LP-94: checkout with delivery, the delivery job saga, and pickup unchanged.

Marketplace is FakeMarketplace (LP-19); Delivery is FakeDelivery below,
which can be made unreachable like a real outage.
"""

import io
import json
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock
from urllib.error import HTTPError, URLError

from django.test import override_settings

from . import delivery_client, timers
from .models import DeliveryRequest, Fulfilment, Notification, NotificationKind, Order, Status
from .test_lp19_checkout import URL, CheckoutTestCase

# The real functions, kept before FakeDelivery patches the module in setUp.
REAL_CREATE = delivery_client.create_job
REAL_CANCEL = delivery_client.cancel_job

DELIVERY = {"enabled": True, "fee": "2.00", "areas": ["Hamra", "Verdun"]}
WHERE = {"address": "Bliss Street, building 4, floor 2", "area": "Hamra", "phone": "+961 71 123 456",
         "notes": "Ring twice"}


class FakeDelivery:
    def __init__(self):
        self.down = False
        self.jobs, self.created, self.cancelled = {}, [], []

    def create_job(self, payload):
        if self.down:
            return delivery_client.UNKNOWN
        self.created.append(payload)
        self.jobs.setdefault(payload["order_ref"], {**payload, "status": "REQUESTED"})
        return delivery_client.DONE

    def cancel_job(self, ref, reason):
        if self.down:
            return delivery_client.UNKNOWN
        self.cancelled.append((str(ref), reason))
        if str(ref) in self.jobs:
            self.jobs[str(ref)]["status"] = "CANCELLED"
        return delivery_client.DONE

    def patch(self):
        return mock.patch.multiple(delivery_client, create_job=self.create_job, cancel_job=self.cancel_job)


@override_settings(DELIVERY_SERVICE_KEY="test-delivery-key")
class DeliveryTestCase(CheckoutTestCase):
    def setUp(self):
        super().setUp()
        for offer in self.market.offers.values():
            offer["delivery"] = dict(DELIVERY)
            offer["shop"]["branch_count"] = 1
        self.delivery = FakeDelivery()
        patcher = self.delivery.patch()
        patcher.start()
        self.addCleanup(patcher.stop)

    def deliver(self, *items, key=None, where=None, **extra):
        body = {"request_key": key or str(uuid.uuid4()), "lines": self.lines(*items),
                "fulfilment": "DELIVERY", "delivery": where or dict(WHERE), **extra}
        return self.client.post(URL, body, format="json")


class PickupUnchangedTests(DeliveryTestCase):
    """Done when: pickup unchanged."""

    def test_an_order_without_a_choice_is_a_pickup_order_exactly_as_before(self):
        response = self.reserve((41, 2))
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual((body["fulfilment"], body["delivery_fee"], body["total_cash"], body["delivery"]),
                         ("PICKUP", "0.00", "3.00", None))
        order = Order.objects.get()
        self.assertEqual((order.fulfilment, order.delivery_fee, order.total_cash),
                         (Fulfilment.PICKUP, Decimal("0"), Decimal("3.00")))
        self.assertFalse(DeliveryRequest.objects.exists())
        self.assertEqual(self.delivery.created, [])

    def test_choosing_pickup_explicitly_is_the_same(self):
        body = {"request_key": str(uuid.uuid4()), "lines": self.lines((41, 1)), "fulfilment": "PICKUP"}
        self.assertEqual(self.client.post(URL, body, format="json").json()["total_cash"], "1.50")
        self.assertEqual(self.delivery.created, [])

    def test_pickup_orders_still_expire(self):
        self.reserve((41, 1))
        order = Order.objects.get()
        timers.expire_due_orders(now=order.pick_up_by + timedelta(minutes=1))
        order.refresh_from_db()
        self.assertEqual(order.status, Status.EXPIRED)


class FeeAddedOnceTests(DeliveryTestCase):
    """Done when: the fee is added to the total once."""

    def test_the_fee_is_added_to_the_total_once(self):
        response = self.deliver((41, 2))
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual((body["fulfilment"], body["items_total"], body["delivery_fee"], body["total_cash"]),
                         ("DELIVERY", "3.00", "2.00", "5.00"))
        order = Order.objects.get()
        self.assertEqual((order.total_cash, order.delivery_fee), (Decimal("5.00"), Decimal("2.00")))
        self.assertEqual(sum(line.line_total for line in order.lines.all()) + order.delivery_fee, order.total_cash)

    def test_a_retry_with_the_same_key_never_adds_it_again(self):
        key = str(uuid.uuid4())
        first = self.deliver((41, 2), key=key)
        again = self.deliver((41, 2), key=key)
        self.assertEqual((first.status_code, again.status_code), (201, 200))
        self.assertEqual(again.json()["total_cash"], "5.00")
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(len(self.delivery.jobs), 1)

    def test_the_fee_comes_from_marketplace_not_the_browser(self):
        response = self.deliver((41, 1), delivery_fee="0.01", total_cash="0.01")
        self.assertEqual(response.json()["delivery_fee"], "2.00")

    def test_my_orders_and_the_order_show_the_fee(self):
        ref = self.deliver((41, 1)).json()["reservation_ref"]
        listed = self.client.get(URL).json()["orders"][0]
        one = self.client.get(f"{URL}/{ref}").json()
        for body in (listed, one):
            self.assertEqual((body["delivery_fee"], body["total_cash"]), ("2.00", "3.50"))
            self.assertEqual(body["delivery"]["area"], "Hamra")
            self.assertEqual(body["delivery"]["address"], WHERE["address"])


class AreaNotServedTests(DeliveryTestCase):
    """Done when: an area the branch does not deliver to is refused."""

    def test_an_area_not_served_is_refused_and_nothing_is_saved(self):
        response = self.deliver((41, 1), where={**WHERE, "area": "Jounieh"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "area_not_served")
        self.assertIn("Jounieh", response.json()["detail"])
        self.assertFalse(Order.objects.exists())
        self.assertNotIn("allocate", [call[0] for call in self.market.calls])

    def test_the_area_matches_whatever_the_case(self):
        self.assertEqual(self.deliver((41, 1), where={**WHERE, "area": "hamra"}).status_code, 201)

    def test_a_branch_that_does_not_deliver_is_refused(self):
        self.market.offers[41]["delivery"] = {"enabled": False, "fee": None, "areas": []}
        response = self.deliver((41, 1))
        self.assertEqual((response.status_code, response.json()["code"]), (409, "delivery_unavailable"))
        self.assertFalse(Order.objects.exists())

    def test_an_offer_without_delivery_information_is_pickup_only(self):
        del self.market.offers[41]["delivery"]
        self.assertEqual(self.deliver((41, 1)).json()["code"], "delivery_unavailable")

    def test_missing_details_are_refused(self):
        for where in ({**WHERE, "phone": ""}, {**WHERE, "address": "x"}, {**WHERE, "phone": "call me"},
                      {**WHERE, "notes": "n" * 501}):
            with self.subTest(where=where):
                response = self.deliver((41, 1), where=where)
                self.assertEqual((response.status_code, response.json()["code"]), (400, "invalid_delivery"))
        self.assertFalse(Order.objects.exists())

    def test_an_unknown_fulfilment_is_refused(self):
        body = {"request_key": str(uuid.uuid4()), "lines": self.lines((41, 1)), "fulfilment": "DRONE"}
        self.assertEqual(self.client.post(URL, body, format="json").status_code, 400)

    def test_the_same_key_cannot_switch_between_pickup_and_delivery(self):
        key = str(uuid.uuid4())
        self.reserve((41, 1), key=key)
        response = self.deliver((41, 1), key=key)
        self.assertEqual((response.status_code, response.json()["code"]), (409, "request_key_reused"))


class DeliveryJobSagaTests(DeliveryTestCase):
    """Done when: Reservations asks Delivery for the job (sync with timeout),
    retried by the timer if Delivery is down."""

    def test_the_job_is_created_with_the_order_details(self):
        ref = self.deliver((41, 1)).json()["reservation_ref"]
        self.assertEqual(len(self.delivery.created), 1)
        payload = self.delivery.created[0]
        self.assertEqual(payload["order_ref"], ref)
        self.assertEqual((payload["address"], payload["area"], payload["phone"], payload["notes"], payload["fee"]),
                         (WHERE["address"], "Hamra", WHERE["phone"], "Ring twice", "2.00"))
        self.assertIsNotNone(DeliveryRequest.objects.get().job_created_at)

    def test_delivery_down_places_nothing_and_releases_the_stock(self):
        # LP-98: sending the order to the restaurant is part of placing it.
        self.delivery.down = True
        response = self.deliver((41, 2))
        self.assertEqual((response.status_code, response.json()["code"]), (409, "restaurant_unreachable"))
        self.assertEqual(response.json()["detail"],
                         "We couldn't reach the restaurant, nothing was charged, please try again")
        self.assertEqual(Order.objects.get().status, Status.NOT_RESERVED)
        self.assertEqual(self.market.free(41), 3)
        self.assertEqual(self.client.get(URL).json()["orders"], [])
        # The outcome was unknown, so the job is cancelled in case it exists.
        self.delivery.down = False
        self.assertEqual(timers.run_timers()["delivery_jobs_synced"], 1)
        self.assertEqual(self.delivery.created, [])

    def test_a_cancelled_order_cancels_its_job(self):
        ref = self.deliver((41, 1)).json()["reservation_ref"]
        # The job is cancelled right after the cancellation commits.
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(f"{URL}/{ref}/cancel").status_code, 200)
        self.assertEqual(self.delivery.jobs[ref]["status"], "CANCELLED")
        self.assertIsNotNone(DeliveryRequest.objects.get().job_cancelled_at)

    def test_a_cancellation_delivery_missed_is_sent_again_by_the_timer(self):
        ref = self.deliver((41, 1)).json()["reservation_ref"]
        self.delivery.down = True
        self.client.post(f"{URL}/{ref}/cancel")
        self.assertIsNone(DeliveryRequest.objects.get().job_cancelled_at)
        self.delivery.down = False
        timers.run_timers()
        self.assertEqual(self.delivery.jobs[ref]["status"], "CANCELLED")
        self.assertIsNotNone(DeliveryRequest.objects.get().job_cancelled_at)

    def test_a_failed_checkout_never_creates_a_job_later(self):
        self.delivery.down = True
        self.deliver((41, 1))
        self.delivery.down = False
        timers.run_timers()
        timers.run_timers()
        self.assertEqual(self.delivery.created, [])

    def test_delivery_orders_never_expire_or_get_a_pickup_reminder(self):
        self.deliver((41, 1))
        order = Order.objects.get()
        timers.expire_due_orders(now=order.pick_up_by - timedelta(minutes=5))
        timers.expire_due_orders(now=order.pick_up_by + timedelta(minutes=5))
        order.refresh_from_db()
        self.assertEqual(order.status, Status.CONFIRMED)
        self.assertFalse(Notification.objects.exclude(kind=NotificationKind.ORDER_PLACED).exists())

    def test_the_address_and_phone_are_hidden_once_the_order_is_closed(self):
        ref = self.deliver((41, 1)).json()["reservation_ref"]
        self.client.post(f"{URL}/{ref}/cancel")
        body = self.client.get(f"{URL}/{ref}").json()
        self.assertEqual((body["delivery"]["area"], body["delivery"]["address"], body["delivery"]["phone"]),
                         ("Hamra", "", ""))


@override_settings(DELIVERY_SERVICE_KEY="test-delivery-key", DELIVERY_SERVICE_URL="http://delivery.test")
class DeliveryClientTests(DeliveryTestCase):
    """The real HTTP client sorts Delivery's answers like the stock calls."""

    def payload(self):
        return {"order_ref": str(uuid.uuid4())}

    def answer(self, status, body):
        response = mock.MagicMock(status=status)
        response.read.return_value = json.dumps(body).encode()
        response.__enter__.return_value = response
        return response

    def test_created_or_already_there_is_done_and_the_key_is_sent(self):
        payload = self.payload()
        with mock.patch.object(delivery_client, "urlopen",
                               return_value=self.answer(201, {"order_ref": payload["order_ref"]})) as opened:
            self.assertEqual(REAL_CREATE(payload), delivery_client.DONE)
        request = opened.call_args[0][0]
        self.assertEqual(request.get_header("X-service-key"), "test-delivery-key")
        self.assertEqual(request.get_header("X-service-name"), "reservations")
        self.assertEqual(opened.call_args[1]["timeout"], 3)

    def test_a_timeout_is_unknown(self):
        with mock.patch.object(delivery_client, "urlopen", side_effect=TimeoutError()):
            self.assertEqual(REAL_CREATE(self.payload()), delivery_client.UNKNOWN)

    def test_a_refused_key_is_a_fault(self):
        error = HTTPError("http://delivery.test", 403, "Forbidden", {}, io.BytesIO(b'{"code": "invalid_service_key"}'))
        with mock.patch.object(delivery_client, "urlopen", side_effect=error):
            self.assertEqual(REAL_CREATE(self.payload()), delivery_client.FAULT)

    def test_cancelling_a_job_delivery_never_had_is_done(self):
        error = HTTPError("http://delivery.test", 404, "Not found", {}, io.BytesIO(b'{"code": "not_found"}'))
        with mock.patch.object(delivery_client, "urlopen", side_effect=error):
            self.assertEqual(REAL_CANCEL(uuid.uuid4(), "x"), delivery_client.DONE)

    def test_delivery_unreachable_is_unknown(self):
        with mock.patch.object(delivery_client, "urlopen", side_effect=URLError("down")):
            self.assertEqual(REAL_CANCEL(uuid.uuid4(), "x"), delivery_client.UNKNOWN)

    @override_settings(DELIVERY_SERVICE_KEY="")
    def test_without_a_key_nothing_is_sent(self):
        with mock.patch.object(delivery_client, "urlopen") as opened:
            self.assertEqual(REAL_CREATE(self.payload()), delivery_client.UNKNOWN)
        opened.assert_not_called()
