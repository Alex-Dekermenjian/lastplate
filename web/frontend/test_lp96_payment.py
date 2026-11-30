"""LP-96 (website): Cash or Pay online in the cart, the demo payment page,
what each payment outcome shows, Paid online and Refunded on the order
pages, and Paid online vs Cash for the restaurant. Cash is unchanged."""

from django.urls import reverse

from .cart import CART_KEY
from .services import ServiceUnavailable
from .test_accounts import APPROVED_SHOP, patch_service
from .test_lp19_checkout import ORDER, CheckoutTestCase
from .test_lp68_branches import OwnerTestCase

REF = ORDER["reservation_ref"]
PENDING = {**ORDER, "status": "PAYMENT_PENDING", "status_label": "Awaiting payment", "payment_method": "ONLINE",
           "paid_online": False}
PAID = {**ORDER, "payment_method": "ONLINE", "paid_online": True, "card_last4": "4242"}
REFUNDED = {**PAID, "status": "CANCELLED", "status_label": "Cancelled", "cancelled_by": "Customer",
            "refund_state": "REFUNDED"}
CARD = {"card_number": "4242 4242 4242 4242", "card_expiry": "12/30", "card_cvc": "123"}
PAY_URL = reverse("order-pay", args=[REF])


class CartPaymentChoiceTests(CheckoutTestCase):
    def test_cash_is_the_default_choice(self):
        response = self.view()
        self.assertContains(response, "How do you want to pay?")
        self.assertContains(response, 'value="CASH" checked')
        self.assertContains(response, "Pay online now (demo card, no real money)")

    def test_cash_sends_exactly_what_it_always_did(self):
        key = self.key_on_page(self.view())
        with patch_service("create_reservation", return_value=(201, ORDER)) as call, \
                patch_service("get_order", return_value=(200, ORDER)):
            self.client.post(reverse("cart-checkout"), {"request_key": key, "payment_method": "CASH"})
        self.assertEqual(len(call.call_args[0]), 3)  # access token, key, lines

    def test_pay_online_holds_the_food_and_opens_the_payment_page(self):
        key = self.key_on_page(self.view())
        with patch_service("create_reservation", return_value=(201, PENDING)) as call:
            response = self.client.post(reverse("cart-checkout"), {"request_key": key, "payment_method": "ONLINE"})
        self.assertRedirects(response, PAY_URL, fetch_redirect_response=False)
        self.assertEqual(call.call_args[0][-1], "ONLINE")
        self.assertTrue(self.client.session[CART_KEY]["lines"])  # kept until paid


class PaymentPageTests(CheckoutTestCase):
    def get(self, order=PENDING):
        with patch_service("get_order", return_value=(200, order)):
            return self.client.get(PAY_URL)

    def post(self, data, answer=(200, PAID)):
        with patch_service("get_order", return_value=(200, PENDING)), \
                patch_service("pay_order", return_value=None if isinstance(answer, Exception) else answer,
                              side_effect=answer if isinstance(answer, Exception) else None) as call:
            return self.client.post(PAY_URL, data), call

    def test_the_page_is_clearly_a_demo_with_card_fields_and_test_cards(self):
        response = self.get()
        self.assertContains(response, "Demo payment - no real card is charged")
        for field in ('name="card_number"', 'name="card_expiry"', 'name="card_cvc"'):
            self.assertContains(response, field)
        self.assertContains(response, "<code>4242 4242 4242 4242</code>: Payment succeeds")
        self.assertContains(response, "<code>4000 0000 0000 0002</code>: Card declined")
        self.assertContains(response, "<code>4000 0000 0000 9995</code>: Insufficient funds")
        self.assertContains(response, "Pay $7.50")

    def test_an_order_not_waiting_for_payment_goes_to_its_page(self):
        response = self.get(PAID)
        self.assertRedirects(response, reverse("order-detail", args=[REF]), fetch_redirect_response=False)

    def test_success_reserves_and_empties_the_cart(self):
        response, call = self.post(CARD)
        # LP-98: the "Order placed!" screen.
        self.assertRedirects(response, reverse("order-detail", args=[REF]) + "?placed=1",
                             fetch_redirect_response=False)
        self.assertEqual(call.call_args[0][2], {"number": "4242 4242 4242 4242", "expiry": "12/30", "cvc": "123"})
        self.assertNotIn(CART_KEY, self.client.session)

    def test_declined_goes_back_to_the_cart_with_the_reason(self):
        response, _ = self.post(CARD, answer=(402, {"code": "payment_declined",
                                                   "detail": "Card declined. Nothing was charged."}))
        self.assertRedirects(response, reverse("cart"), fetch_redirect_response=False)
        messages = [str(m) for m in response.wsgi_request._messages]
        self.assertIn("Card declined. Nothing was charged. Try again or choose cash.", messages)
        self.assertTrue(self.client.session[CART_KEY]["lines"])  # can try again or pay cash

    def test_insufficient_funds_shows_its_reason(self):
        response, _ = self.post(CARD, answer=(402, {"code": "payment_declined",
                                                   "detail": "Insufficient funds. Nothing was charged."}))
        self.assertIn("Insufficient funds. Nothing was charged. Try again or choose cash.",
                      [str(m) for m in response.wsgi_request._messages])

    def test_payment_unavailable_says_so(self):
        for answer in ((503, {"code": "payment_unavailable"}), ServiceUnavailable("reservations")):
            with self.subTest(answer=answer):
                response, _ = self.post(CARD, answer=answer)
                self.assertIn("Payment unavailable, try again or pay cash",
                              [str(m) for m in response.wsgi_request._messages])

    def test_another_card_stays_on_the_page_without_showing_the_number_back(self):
        response, _ = self.post({**CARD, "card_number": "5555 5555 5555 4444"},
                                answer=(400, {"code": "use_test_card", "detail": "Use a test card"}))
        self.assertContains(response, "Use a test card", status_code=400)
        self.assertNotContains(response, "5555 5555 5555 4444", status_code=400)

    def test_the_card_is_never_kept_in_the_session(self):
        self.post(CARD)
        session = str(dict(self.client.session))
        self.assertNotIn("4242 4242", session)
        self.assertNotIn("card_cvc", session)

    def test_pay_cash_instead_cancels_the_unpaid_order(self):
        with patch_service("get_order", return_value=(200, PENDING)), \
                patch_service("cancel_order", return_value=(200, {})) as cancel:
            response = self.client.post(PAY_URL, {"action": "cash"})
        self.assertRedirects(response, reverse("cart"), fetch_redirect_response=False)
        cancel.assert_called_once()


class OrderPagesTests(CheckoutTestCase):
    def page(self, order):
        with patch_service("get_order", return_value=(200, order)):
            return self.client.get(reverse("order-detail", args=[REF]))

    def test_paid_online_shows_the_card_and_nothing_to_pay(self):
        response = self.page(PAID)
        self.assertContains(response, "Paid online with your card ending 4242. Nothing to pay at pickup.")
        self.assertNotContains(response, "in cash at pickup")

    def test_refunded_is_shown(self):
        self.assertContains(self.page(REFUNDED), "Refunded: $7.50 went back to your card ending 4242.")

    def test_awaiting_payment_links_to_the_payment_page(self):
        self.assertContains(self.page(PENDING), f'href="{PAY_URL}"')

    def test_my_orders_shows_paid_online_and_refunded(self):
        with patch_service("my_orders", return_value=(200, {"orders": [PAID, REFUNDED], "strikes": None})):
            response = self.client.get(reverse("my-orders"))
        self.assertContains(response, " · Paid online")
        self.assertContains(response, " · Refunded")

    def test_a_cash_order_page_is_unchanged(self):
        response = self.page(ORDER)
        self.assertContains(response, "Pay $7.50 in cash at pickup.")
        self.assertNotContains(response, "Paid online")


class RestaurantTests(OwnerTestCase):
    def today(self, *orders):
        data = {"orders": [{**o, "customer_first_name": "Rana", "collection_version": 0, "can_undo": False}
                           for o in orders], "branches": [{"id": 7, "name": "Hamra"}], "count": len(orders)}
        with patch_service("my_shop", return_value=(200, APPROVED_SHOP)), \
                patch_service("shop_orders", return_value=(200, data)):
            return self.client.get(reverse("today-orders"))

    def test_todays_orders_say_paid_online_or_cash(self):
        response = self.today(PAID, {**ORDER, "reservation_ref": "1b8d1f0e-6c1e-4a59-9a43-6d3f8d2b0c11"})
        self.assertContains(response, '<span class="badge">Paid online</span> Paid:')
        self.assertContains(response, '<span class="badge">Cash</span> Cash to collect:')
