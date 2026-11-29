"""LP-52: the customer's "Your impact" page, its links and its empty state.

Reservations does the counting (only Paid orders; tested there). These tests
check that the page shows exactly what Reservations answered, has a friendly
empty state, is for customers only, and is linked from Profile and home.
"""

from django.urls import reverse
from django.utils.html import escape

from .impact_views import IMPACT_UNAVAILABLE
from .services import ServiceUnavailable
from .test_accounts import TOKENS, patch_service
from .test_lp56_login_signup import CUSTOMER, OPERATOR
from .test_lp62_cart import CartTestCase

COMMUNITY = {"month": "2026-11", "currency": "USD", "plates_saved": 120, "money_saved": "310.00"}
IMPACT = {"currency": "USD", "plates_saved": 7, "money_saved": "15.25", "community_this_month": COMMUNITY}
URL = reverse("your-impact")


class YourImpactTests(CartTestCase):
    def open(self, result=(200, IMPACT), **kwargs):
        with patch_service("my_impact", return_value=result, **kwargs) as api:
            return self.client.get(URL), api

    def test_the_page_shows_the_customers_totals_and_everyones_month(self):
        self.sign_in_as(CUSTOMER)
        response, api = self.open()
        api.assert_called_once_with(TOKENS["access"])
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your impact")
        self.assertContains(response, '<strong class="stat__value">7</strong>', html=True)
        self.assertContains(response, "USD 15.25")
        self.assertContains(response, "Everyone on LastPlate this month")
        self.assertContains(response, "USD 310.00")

    def test_a_customer_with_no_paid_orders_gets_a_friendly_empty_state(self):
        self.sign_in_as(CUSTOMER)
        response, _ = self.open((200, {**IMPACT, "plates_saved": 0, "money_saved": "0.00"}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Nothing saved yet.")
        self.assertContains(response, reverse("browse-offers"))
        self.assertNotContains(response, "USD 0.00</strong>")

    def test_reservations_down_or_a_strange_answer_shows_a_message(self):
        self.sign_in_as(CUSTOMER)
        response, _ = self.open(side_effect=ServiceUnavailable("reservations"))
        self.assertContains(response, escape(IMPACT_UNAVAILABLE), status_code=503)
        for broken in ((500, {}), (200, {"plates_saved": "7"}), (200, []),
                       (200, {"plates_saved": -1, "money_saved": "1"})):
            response, _ = self.open(broken)
            self.assertContains(response, escape(IMPACT_UNAVAILABLE), status_code=502)

    def test_a_missing_community_total_still_shows_the_customers(self):
        self.sign_in_as(CUSTOMER)
        response, _ = self.open((200, {**IMPACT, "community_this_month": None}))
        self.assertContains(response, "USD 15.25")
        self.assertNotContains(response, "Everyone on LastPlate this month")

    def test_only_customers_can_open_it(self):
        response, api = self.open()
        api.assert_not_called()
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])

        self.sign_in_as(OPERATOR)
        response, api = self.open()
        api.assert_not_called()
        self.assertNotContains(response, "USD 15.25", status_code=response.status_code)

    def test_profile_and_home_link_to_it(self):
        self.sign_in_as(CUSTOMER)
        response = self.client.get(reverse("my-account"))
        self.assertContains(response, f'href="{URL}"')
        with patch_service("browse_listings", return_value=(200, {"results": []})), \
                patch_service("expire_late_orders"):
            response = self.client.get(reverse("home"))
        self.assertContains(response, f'href="{URL}"')

    def test_visitors_do_not_see_the_link_on_home(self):
        with patch_service("browse_listings", return_value=(200, {"results": []})), \
                patch_service("expire_late_orders"):
            response = self.client.get(reverse("home"))
        self.assertNotContains(response, f'href="{URL}"')

    def test_profile_tab_is_marked_current_on_the_page(self):
        self.sign_in_as(CUSTOMER)
        response, _ = self.open()
        self.assertContains(response, f'href="{reverse("my-account")}" aria-current="page"')
