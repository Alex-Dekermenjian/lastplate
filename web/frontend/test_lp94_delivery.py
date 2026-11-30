"""LP-94 (website): Pickup or Delivery in the cart, the fee on the order
pages, delivery details for the restaurant, and per-branch delivery settings.
Rules (areas, the fee, the job) are checked in Reservations and Marketplace."""

from django.urls import reverse

from .test_accounts import APPROVED_SHOP, patch_service
from .test_lp19_checkout import ORDER, CheckoutTestCase
from .test_lp62_cart import BREAD, CROISSANTS
from .test_lp68_branches import HAMRA, OwnerTestCase

DELIVERS = {"enabled": True, "fee": "2.00", "areas": ["Hamra", "Verdun"]}
WITH_DELIVERY = {42: {**CROISSANTS, "delivery": DELIVERS}, 43: {**BREAD, "delivery": DELIVERS}}
WHERE = {"fulfilment": "DELIVERY", "delivery_address": "Bliss Street, building 4", "delivery_area": "Hamra",
         "delivery_phone": "+961 71 123 456", "delivery_notes": "Ring twice"}
DELIVERY_ORDER = {**ORDER, "fulfilment": "DELIVERY", "delivery_fee": "2.00", "items_total": "7.50",
                  "total_cash": "9.50",
                  "delivery": {"address": "Bliss Street, building 4", "area": "Hamra", "phone": "+961 71 123 456",
                               "notes": "Ring twice"}}


class CartChoiceTests(CheckoutTestCase):
    def post(self, data, answer=(201, DELIVERY_ORDER)):
        key = self.key_on_page(self.view(WITH_DELIVERY))
        with patch_service("create_reservation", return_value=answer) as call, \
                patch_service("listing_offer", side_effect=lambda i: (200, WITH_DELIVERY[int(i)])), \
                patch_service("get_order", return_value=(200, DELIVERY_ORDER)):
            response = self.client.post(reverse("cart-checkout"), {"request_key": key, **data}, follow=True)
        return response, call, key

    def test_a_branch_that_does_not_deliver_shows_the_cart_exactly_as_before(self):
        response = self.view()
        self.assertNotContains(response, "How do you want your food?")
        self.assertNotContains(response, "delivery")
        self.assertContains(response, "Total, paid in cash at pickup")

    def test_a_delivering_branch_offers_pickup_or_delivery_with_the_fee(self):
        response = self.view(WITH_DELIVERY)
        self.assertContains(response, "How do you want your food?")
        self.assertContains(response, 'value="PICKUP" checked')
        self.assertContains(response, "Delivery: $2.00 fee, pay $9.50 in cash on delivery")
        self.assertContains(response, '<option value="Verdun"')
        # LP-98: one total, whose label and amount follow the choice.
        self.assertContains(response, 'data-delivery-total="9.50"')
        self.assertContains(response, "Total, paid in cash at pickup")

    def test_pickup_sends_exactly_what_it_always_did(self):
        _, call, key = self.post({"fulfilment": "PICKUP"})
        self.assertEqual(len(call.call_args[0]), 3)  # access token, key, lines: no delivery
        self.assertEqual(call.call_args[0][1], key)

    def test_delivery_sends_the_details(self):
        response, call, _ = self.post(WHERE)
        delivery = call.call_args[0][-1]
        self.assertEqual(delivery, {"address": "Bliss Street, building 4", "area": "Hamra",
                                    "phone": "+961 71 123 456", "notes": "Ring twice"})
        self.assertContains(response, "Delivery fee")
        self.assertContains(response, "Pay $9.50 in cash on delivery.")

    def test_an_area_not_served_is_explained_and_the_details_are_kept(self):
        refusal = (409, {"code": "area_not_served",
                         "detail": "Cedar Bakery doesn't deliver to Jounieh. Choose another area or pickup."})
        response, _, _ = self.post({**WHERE, "delivery_area": "Jounieh"}, answer=refusal)
        self.assertContains(response, "deliver to Jounieh")
        response = self.view(WITH_DELIVERY)
        self.assertContains(response, 'value="DELIVERY" checked')
        self.assertContains(response, 'value="Bliss Street, building 4"')


class OrderPagesTests(CheckoutTestCase):
    def test_the_order_page_shows_the_fee_and_where_to(self):
        with patch_service("get_order", return_value=(200, DELIVERY_ORDER)):
            response = self.client.get(reverse("order-detail", args=[ORDER["reservation_ref"]]))
        self.assertContains(response, "Delivery fee")
        self.assertContains(response, "$2.00")
        self.assertContains(response, "Deliver to")
        self.assertContains(response, "Bliss Street, building 4, Hamra")
        self.assertContains(response, "Pay $9.50 in cash on delivery.")
        self.assertNotContains(response, "Pick up by")

    def test_a_pickup_order_page_is_unchanged(self):
        with patch_service("get_order", return_value=(200, {**ORDER, "fulfilment": "PICKUP", "delivery": None})):
            response = self.client.get(reverse("order-detail", args=[ORDER["reservation_ref"]]))
        self.assertContains(response, "Show this code at the counter")
        self.assertContains(response, "in cash at pickup.")
        self.assertNotContains(response, "Delivery fee")

    def test_my_orders_shows_the_fee(self):
        with patch_service("my_orders", return_value=(200, {"orders": [DELIVERY_ORDER], "strikes": None})):
            response = self.client.get(reverse("my-orders"))
        self.assertContains(response, "$9.50 incl. $2.00 delivery")


class TodaysOrdersTests(OwnerTestCase):
    def test_the_restaurant_sees_where_to_deliver(self):
        orders = {"orders": [{**DELIVERY_ORDER, "customer_first_name": "Rana", "collection_version": 0,
                              "can_undo": False}],
                  "branches": [{"id": 7, "name": "Hamra"}], "count": 1}
        with patch_service("my_shop", return_value=(200, APPROVED_SHOP)), \
                patch_service("shop_orders", return_value=(200, orders)):
            response = self.client.get(reverse("today-orders"))
        self.assertContains(response, "Delivery</span> to Hamra: Bliss Street, building 4")
        self.assertContains(response, "Phone for the driver: +961 71 123 456")
        self.assertContains(response, "incl. $2.00 delivery fee")


class BranchDeliverySettingsTests(OwnerTestCase):
    URL = reverse("branch-delivery", args=[HAMRA["id"]])
    PREFIX = f"delivery-{HAMRA['id']}"

    def test_each_branch_shows_its_delivery_setting(self):
        delivering = {**HAMRA, "delivery_enabled": True, "delivery_fee": "2.00", "delivery_areas": ["Hamra"]}
        with patch_service("my_branches", return_value=(200, [delivering, {**HAMRA, "id": 12, "name": "Verdun"}])):
            response = self.client.get(reverse("branches"))
        self.assertContains(response, "Delivery: Delivers to Hamra · $2.00 fee")
        self.assertContains(response, "Delivery: Pickup only")

    def test_the_owner_turns_delivery_on(self):
        data = {f"{self.PREFIX}-delivery_enabled": "on", f"{self.PREFIX}-delivery_fee": "2.5",
                f"{self.PREFIX}-delivery_areas": ["Hamra", "Verdun"]}
        with patch_service("my_branches", return_value=(200, [HAMRA])), \
                patch_service("update_branch", return_value=(200, HAMRA)) as update:
            response = self.client.post(self.URL, data)
        self.assertRedirects(response, reverse("branches"), fetch_redirect_response=False)
        self.assertEqual(update.call_args[0][1:], (HAMRA["id"], {
            "delivery_enabled": True, "delivery_fee": "2.50", "delivery_areas": ["Hamra", "Verdun"]}))

    def test_delivery_needs_a_fee_and_an_area(self):
        with patch_service("my_branches", return_value=(200, [HAMRA])), patch_service("update_branch") as update:
            response = self.client.post(self.URL, {f"{self.PREFIX}-delivery_enabled": "on"})
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "Set a delivery fee", status_code=400)
        self.assertContains(response, "Choose at least one area", status_code=400)
        update.assert_not_called()

    def test_only_places_from_the_list_can_be_chosen(self):
        data = {f"{self.PREFIX}-delivery_enabled": "on", f"{self.PREFIX}-delivery_fee": "1",
                f"{self.PREFIX}-delivery_areas": ["Atlantis"]}
        with patch_service("my_branches", return_value=(200, [HAMRA])), patch_service("update_branch") as update:
            self.assertEqual(self.client.post(self.URL, data).status_code, 400)
        update.assert_not_called()

    def test_turning_delivery_off(self):
        with patch_service("my_branches", return_value=(200, [HAMRA])), \
                patch_service("update_branch", return_value=(200, HAMRA)) as update:
            self.client.post(self.URL, {})
        self.assertEqual(update.call_args[0][2]["delivery_enabled"], False)
