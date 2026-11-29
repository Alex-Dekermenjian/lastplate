"""LP-52: "Your impact": plates and money saved, from Paid orders only.

Done when:
- only Paid orders count (Reserved, Cancelled, Expired, Processing and Not
  reserved never do, and an undone payment stops counting);
- the totals match the orders (quantities, and original minus paid price
  from the saved order lines);
- a public monthly total for everyone exists, with no personal data.
"""

import uuid
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .impact import community_this_month, customer_impact
from .models import Actor, Order, OrderLine, Status
from .orders import change_status, create_order
from .test_lp19_checkout import CUSTOMER_ID, PUBLIC_PEM, CheckoutTestCase, token

URL = "/api/reservations/impact"
PUBLIC_URL = "/api/impact/monthly"
OTHER = CUSTOMER_ID + 1
BEIRUT = ZoneInfo("Asia/Beirut")


def line(listing_id, quantity, price, original):
    start = timezone.now() - timedelta(minutes=30)
    return {"listing_id": listing_id, "quantity": quantity, "title": f"Offer {listing_id}",
            "unit_price": Decimal(price), "original_unit_price": None if original is None else Decimal(original),
            "pickup_start": start, "pickup_end": start + timedelta(hours=3)}


def order_with(status, *lines, customer=CUSTOMER_ID, collected_at=None):
    order = create_order(customer_user_id=customer, shop_id=3, branch_id=7, request_key=str(uuid.uuid4()),
                         lines=list(lines) or [line(41, 2, "1.50", "4.00")])
    if status == Status.PROCESSING:
        return order
    if status == Status.NOT_RESERVED:
        return change_status(order, Status.NOT_RESERVED, actor=Actor.SYSTEM)
    order = change_status(order, Status.CONFIRMED, actor=Actor.SYSTEM)
    if status == Status.COLLECTED:
        return change_status(order, Status.COLLECTED, actor=Actor.SHOP, now=collected_at,
                             sync_state="CONSUME_PENDING")
    if status == Status.CANCELLED:
        return change_status(order, Status.CANCELLED, actor=Actor.CUSTOMER, reason="Changed my mind")
    if status == Status.EXPIRED:
        return change_status(order, Status.EXPIRED, actor=Actor.SYSTEM)
    return order


@override_settings(JWT_PUBLIC_KEY=PUBLIC_PEM)
class ImpactTestCase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token()}")

    def impact(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()


class OnlyPaidOrdersCountTests(ImpactTestCase):
    def test_reserved_cancelled_expired_and_unplaced_orders_never_count(self):
        for status in (Status.PROCESSING, Status.NOT_RESERVED, Status.CONFIRMED, Status.CANCELLED, Status.EXPIRED):
            order_with(status, line(41, 3, "2.00", "5.00"))

        data = self.impact()
        self.assertEqual((data["plates_saved"], data["money_saved"]), (0, "0.00"))

        order_with(Status.COLLECTED, line(41, 3, "2.00", "5.00"))
        data = self.impact()
        self.assertEqual((data["plates_saved"], data["money_saved"]), (3, "9.00"))

    def test_a_payment_the_restaurant_undid_stops_counting(self):
        order = order_with(Status.COLLECTED, line(41, 2, "1.50", "4.00"))
        self.assertEqual(self.impact()["plates_saved"], 2)

        change_status(order, Status.CONFIRMED, actor=Actor.SHOP, undo_collection=True, reason="Wrong order")
        self.assertEqual(Order.objects.get(pk=order.pk).status, Status.CONFIRMED)
        data = self.impact()
        self.assertEqual((data["plates_saved"], data["money_saved"]), (0, "0.00"))

    def test_other_customers_paid_orders_are_not_in_mine(self):
        order_with(Status.COLLECTED, line(41, 5, "1.00", "3.00"), customer=OTHER)
        data = self.impact()
        self.assertEqual((data["plates_saved"], data["money_saved"]), (0, "0.00"))
        # ... but they are part of everyone's monthly total.
        self.assertEqual(data["community_this_month"]["plates_saved"], 5)


class TotalsMatchTheOrdersTests(ImpactTestCase):
    def test_plates_are_quantities_and_money_is_original_minus_paid(self):
        order_with(Status.COLLECTED, line(41, 2, "1.50", "4.00"), line(42, 1, "3.00", "7.25"))
        order_with(Status.COLLECTED, line(43, 4, "0.99", "2.49"))

        data = self.impact()

        lines = OrderLine.objects.filter(order__status=Status.COLLECTED, order__customer_user_id=CUSTOMER_ID)
        expected_plates = sum(item.quantity for item in lines)
        expected_money = sum((item.original_unit_price - item.unit_price) * item.quantity for item in lines)
        self.assertEqual(expected_plates, 7)
        self.assertEqual(expected_money, Decimal("15.25"))  # 2x2.50 + 1x4.25 + 4x1.50
        self.assertEqual(data, {"currency": "USD", "plates_saved": 7, "money_saved": "15.25",
                                "community_this_month": data["community_this_month"]})

    def test_orders_without_a_saved_original_price_count_plates_but_no_money(self):
        order_with(Status.COLLECTED, line(41, 2, "1.50", None))
        data = self.impact()
        self.assertEqual((data["plates_saved"], data["money_saved"]), (2, "0.00"))

    def test_a_line_never_counts_as_a_negative_saving(self):
        order_with(Status.COLLECTED, line(41, 1, "5.00", "4.00"), line(42, 1, "1.00", "3.00"))
        self.assertEqual(self.impact()["money_saved"], "2.00")

    def test_the_saved_line_cannot_be_edited_so_the_numbers_stay(self):
        order = order_with(Status.COLLECTED, line(41, 2, "1.50", "4.00"))
        saved = order.lines.get()
        saved.original_unit_price = Decimal("100.00")
        with self.assertRaises(Exception):
            saved.save()
        self.assertEqual(self.impact()["money_saved"], "5.00")

    def test_a_new_customer_sees_zeros(self):
        data = self.impact()
        self.assertEqual((data["plates_saved"], data["money_saved"]), (0, "0.00"))


class WhoCanSeeTests(ImpactTestCase):
    def test_restaurants_admins_and_visitors_cannot_open_a_customers_impact(self):
        for role in ("SHOP_OPERATOR", "ADMIN"):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {token(role=role)}")
            self.assertEqual(client.get(URL).status_code, 403, role)
        self.assertIn(APIClient().get(URL).status_code, (401, 403))

    def test_order_references_still_open_orders(self):
        order = order_with(Status.CONFIRMED)
        self.assertEqual(self.client.get(f"/api/reservations/{order.reservation_ref}").status_code, 200)
        self.assertNotIn("orders", self.impact())


class CommunityMonthlyTotalTests(ImpactTestCase):
    def test_public_total_needs_no_token_and_holds_no_personal_data(self):
        order_with(Status.COLLECTED, line(41, 2, "1.50", "4.00"))
        order_with(Status.COLLECTED, line(42, 3, "1.00", "2.00"), customer=OTHER)

        response = APIClient().get(PUBLIC_URL)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(set(data), {"month", "currency", "plates_saved", "money_saved"})
        self.assertEqual((data["plates_saved"], data["money_saved"]), (5, "8.00"))
        body = response.content.decode()
        self.assertNotIn(str(CUSTOMER_ID), body)
        self.assertNotIn(str(OTHER), body)

    def test_a_bad_token_does_not_stop_the_public_total(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
        self.assertEqual(client.get(PUBLIC_URL).status_code, 200)

    def test_only_this_months_paid_orders_count(self):
        now = datetime(2026, 11, 15, 12, 0, tzinfo=BEIRUT)
        last_month = datetime(2026, 10, 31, 23, 30, tzinfo=BEIRUT)
        first_minute = datetime(2026, 11, 1, 0, 0, tzinfo=BEIRUT)
        order_with(Status.COLLECTED, line(41, 1, "1.00", "2.00"), collected_at=last_month)
        order_with(Status.COLLECTED, line(42, 2, "1.00", "2.00"), collected_at=first_minute)
        order_with(Status.EXPIRED, line(43, 9, "1.00", "2.00"))

        data = community_this_month(now)
        self.assertEqual(data, {"month": "2026-11", "currency": "USD", "plates_saved": 2, "money_saved": "2.00"})
        # The customer's own total is all-time, so October's order is in it.
        self.assertEqual(customer_impact(CUSTOMER_ID, now)["plates_saved"], 3)

    def test_december_is_one_month(self):
        self.assertEqual(community_this_month(datetime(2026, 12, 31, 23, 59, tzinfo=BEIRUT))["month"], "2026-12")


class CheckoutSavesTheOriginalPriceTests(CheckoutTestCase):
    def test_the_offers_original_price_is_copied_into_the_order(self):
        self.market.offers[41]["original_price"] = "4.00"
        response = self.reserve((41, 2))
        self.assertEqual(response.status_code, 201, response.content)
        saved = OrderLine.objects.get(order__reservation_ref=response.json()["reservation_ref"])
        self.assertEqual((saved.unit_price, saved.original_unit_price), (Decimal("1.50"), Decimal("4.00")))

    def test_a_missing_or_broken_original_price_is_saved_as_unknown(self):
        for value in (None, "abc", "-1"):
            self.market.offers[41]["original_price"] = value
            response = self.reserve((41, 1))
            self.assertEqual(response.status_code, 201, response.content)
            saved = OrderLine.objects.get(order__reservation_ref=response.json()["reservation_ref"])
            self.assertIsNone(saved.original_unit_price, value)
            change_status(Order.objects.get(pk=saved.order_id), Status.CANCELLED, actor=Actor.CUSTOMER)
