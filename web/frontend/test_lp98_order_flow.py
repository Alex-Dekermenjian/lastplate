"""LP-98 (website): "Order placed!", labels that follow the choices, one
phone for delivery, "Payment declined", and a cancelled delivery's timeline."""

from django.urls import reverse

from .cart import CART_KEY
from .order_views import tracking_for_display
from .test_accounts import patch_service
from .test_lp19_checkout import ORDER, CheckoutTestCase
from .test_lp94_delivery import DELIVERY_ORDER, WHERE, WITH_DELIVERY

REF = ORDER["reservation_ref"]
REFUSED = (409, {"code": "area_not_served", "detail": "No."})


class ChoicesTestCase(CheckoutTestCase):
    def checkout(self, data, answer=REFUSED):
        key = self.key_on_page(self.view(WITH_DELIVERY))
        with patch_service("create_reservation", return_value=answer) as call, \
                patch_service("listing_offer", side_effect=lambda i: (200, WITH_DELIVERY[int(i)])), \
                patch_service("get_order", return_value=(200, answer[1])):
            response = self.client.post(reverse("cart-checkout"), {"request_key": key, **data}, follow=True)
        return response, call


class LabelsFollowTheChoicesTests(ChoicesTestCase):
    """Fix a: the total and the line under Reserve match the choices."""

    def test_pickup_with_cash(self):
        response = self.view(WITH_DELIVERY)
        self.assertContains(response, "<span data-total-label>Total, paid in cash at pickup</span>")
        self.assertContains(response, "We hold the food for you; you pay in cash at pickup.")
        self.assertContains(response, "js/checkout-choice.js")

    def test_delivery_with_cash(self):
        self.checkout({**WHERE, "payment_method": "CASH"})
        response = self.view(WITH_DELIVERY)
        self.assertContains(response, "<span data-total-label>Total, paid in cash on delivery</span>")
        self.assertContains(response, "<strong data-total-amount>$9.50</strong>")
        self.assertContains(response, "you pay in cash on delivery.")
        self.assertNotContains(response, "you pay in cash at pickup")

    def test_paying_online(self):
        self.checkout({"payment_method": "ONLINE"})
        response = self.view(WITH_DELIVERY)
        self.assertContains(response, "<span data-total-label>Total, paid online now</span>")
        self.assertContains(response, "You pay on the next page; nothing to pay when you get your food.")
        self.assertNotContains(response, "in cash at pickup")


class OnePhoneTests(ChoicesTestCase):
    """Fix d: delivery asks for the phone once."""

    def test_the_delivery_phone_is_used_for_the_restaurant_too(self):
        _, call = self.checkout({**WHERE, "customer_phone": "+961 1 111 111"})
        access, key, lines, phone, delivery = call.call_args[0]
        self.assertEqual(phone, delivery["phone"])
        self.assertEqual(phone, WHERE["delivery_phone"])

    def test_the_contact_phone_hides_for_delivery(self):
        response = self.view(WITH_DELIVERY)
        self.assertContains(response, 'class="field" data-contact-phone')
        self.assertContains(response, "Phone (for the driver and the restaurant)")


class OrderPlacedTests(ChoicesTestCase):
    """Flows 1-2: "Order placed!" once the order is placed."""

    def page(self, order, placed=True):
        with patch_service("get_order", return_value=(200, order)):
            return self.client.get(reverse("order-detail", args=[REF]) + ("?placed=1" if placed else ""))

    def test_cash_lands_on_order_placed(self):
        response, _ = self.checkout({"payment_method": "CASH"}, answer=(201, ORDER))
        self.assertEqual(response.redirect_chain[-1][0], reverse("order-detail", args=[REF]) + "?placed=1")
        self.assertContains(response, "<h1>Order placed!</h1>")
        self.assertContains(response, "We sent it to Cedar Bakery.")

    def test_only_right_after_placing(self):
        self.assertNotContains(self.page(ORDER, placed=False), "Order placed!")
        self.assertNotContains(self.page({**ORDER, "status": "CANCELLED", "status_label": "Cancelled"}),
                               "Order placed!")

    def test_restaurant_unreachable_says_so_and_starts_a_new_attempt(self):
        old_key = self.key_on_page(self.view(WITH_DELIVERY))
        response, _ = self.checkout({**WHERE}, answer=(409, {
            "code": "restaurant_unreachable",
            "detail": "We couldn't reach the restaurant, nothing was charged, please try again"}))
        self.assertContains(response, "reach the restaurant, nothing was charged, please try again")
        self.assertNotEqual(self.client.session[CART_KEY].get("request_key"), old_key)
        self.assertNotEqual(self.key_on_page(self.view(WITH_DELIVERY)), old_key)


class PaymentDeclinedTests(ChoicesTestCase):
    """Fix b: a failed card says "Payment declined"."""

    def test_the_order_says_payment_declined(self):
        declined = {**ORDER, "status": "CANCELLED", "status_label": "Payment declined", "cancelled_by": "Customer",
                    "payment_failure": "Card declined"}
        with patch_service("get_order", return_value=(200, declined)):
            response = self.client.get(reverse("order-detail", args=[REF]))
        self.assertContains(response, "Payment declined")
        self.assertNotContains(response, "Cancelled by customer")


class CancelledTimelineTests(ChoicesTestCase):
    """Fix c: a cancelled order shows the steps it reached, then Cancelled."""

    def test_the_timeline_stops_where_it_stopped(self):
        cancelled = {**DELIVERY_ORDER, "status": "CANCELLED", "delivery_step": "ACCEPTED"}
        steps = tracking_for_display(cancelled)["steps"]
        self.assertEqual([step["label"] for step in steps], ["Waiting for the restaurant", "Accepted", "Cancelled"])
        self.assertNotIn("Out for delivery", [step["label"] for step in steps])

    def test_an_open_order_still_shows_every_step(self):
        steps = tracking_for_display({**DELIVERY_ORDER, "delivery_step": "ACCEPTED"})["steps"]
        self.assertEqual(len(steps), 5)
