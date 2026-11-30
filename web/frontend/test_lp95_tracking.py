"""LP-95 (website): the customer's delivery timeline (refreshed without a
reload), the restaurant's step buttons, and cancel by step."""

from django.urls import reverse

from .services import ServiceUnavailable
from .test_accounts import APPROVED_SHOP, patch_service
from .test_lp19_checkout import ORDER, CheckoutTestCase
from .test_lp68_branches import OwnerTestCase
from .test_lp94_delivery import DELIVERY_ORDER

REF = ORDER["reservation_ref"]
STEPS = ["REQUESTED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"]


def at(step):
    return {**DELIVERY_ORDER, "delivery_step": step,
            "status": "COLLECTED" if step == "DELIVERED" else "CONFIRMED",
            "status_label": "Paid" if step == "DELIVERED" else "Reserved"}


def tracking(step, courier=True):
    index = STEPS.index(step)
    on_the_way = step in ("OUT_FOR_DELIVERY", "DELIVERED")
    return {"order_ref": REF, "status": step,
            "steps": [{"step": s, "at": f"2026-12-03T1{i}:05:00+02:00" if i <= index else None}
                      for i, s in enumerate(STEPS)],
            "courier_name": "Rami" if courier and on_the_way else "",
            "courier_phone": "+961 3 123 456" if courier and on_the_way else "",
            "estimated_arrival": None if step == "DELIVERED" else "2026-12-03T19:45:00+02:00"}


class CustomerTimelineTests(CheckoutTestCase):
    def page(self, step, track=None):
        with patch_service("get_order", return_value=(200, at(step))), \
                patch_service("delivery_tracking", return_value=(200, track or tracking(step))):
            return self.client.get(reverse("order-detail", args=[REF]))

    def test_the_timeline_shows_each_step_and_its_time(self):
        response = self.page("PREPARING")
        self.assertContains(response, 'data-tracking-url="/orders/')
        self.assertContains(response, "js/delivery-tracking.js")
        for label in ("Waiting for the restaurant", "Accepted", "Preparing", "Out for delivery", "Delivered"):
            self.assertContains(response, label)
        self.assertContains(response, 'tracking-step tracking-step--done tracking-step--current" data-step="PREPARING"')
        self.assertContains(response, "12:05")
        self.assertContains(response, "Estimated arrival: <strong data-eta-time>19:45</strong>")

    def test_the_courier_appears_once_out_for_delivery(self):
        self.assertNotContains(self.page("PREPARING"), "Rami")
        response = self.page("OUT_FOR_DELIVERY")
        self.assertContains(response, "Your courier: <strong data-courier-name>Rami</strong>")
        self.assertContains(response, "+961 3 123 456")

    def test_the_customer_may_cancel_until_preparing(self):
        response = self.page("ACCEPTED")
        self.assertContains(response, '<div class="order-cancel" data-delivery-cancel>')
        response = self.page("PREPARING")
        self.assertContains(response, "data-delivery-cancel hidden")
        self.assertContains(response, "already preparing your order")

    def test_the_timeline_still_shows_when_delivery_cannot_be_reached(self):
        with patch_service("get_order", return_value=(200, at("ACCEPTED"))), \
                patch_service("delivery_tracking", side_effect=ServiceUnavailable("delivery")):
            response = self.client.get(reverse("order-detail", args=[REF]))
        self.assertContains(response, 'data-step="ACCEPTED"')

    def test_a_pickup_order_has_no_timeline(self):
        with patch_service("get_order", return_value=(200, {**ORDER, "fulfilment": "PICKUP", "delivery": None})), \
                patch_service("delivery_tracking") as track:
            response = self.client.get(reverse("order-detail", args=[REF]))
        self.assertNotContains(response, "data-tracking-url")
        self.assertNotContains(response, "delivery-tracking.js")
        track.assert_not_called()


class TrackingRefreshTests(CheckoutTestCase):
    """The page refreshes itself from this JSON, without a full reload."""

    def get(self, order, track=None):
        with patch_service("get_order", return_value=order), \
                patch_service("delivery_tracking", return_value=(200, track) if track else (404, {})):
            return self.client.get(reverse("order-tracking", args=[REF]))

    def test_it_answers_the_current_step_times_courier_and_eta(self):
        body = self.get((200, at("OUT_FOR_DELIVERY")), tracking("OUT_FOR_DELIVERY")).json()
        self.assertEqual(body["step"], "OUT_FOR_DELIVERY")
        self.assertEqual([s["current"] for s in body["steps"]], [False, False, False, True, False])
        self.assertEqual(body["steps"][3]["time"], "13:05")
        self.assertEqual((body["courier_name"], body["eta"], body["finished"]), ("Rami", "19:45", False))

    def test_it_says_when_to_stop(self):
        body = self.get((200, at("DELIVERED")), tracking("DELIVERED")).json()
        self.assertEqual((body["finished"], body["eta"], body["status_label"]), (True, "", "Paid"))

    def test_without_delivery_the_steps_still_come_from_the_order(self):
        body = self.get((200, at("ACCEPTED"))).json()
        self.assertEqual(body["step"], "ACCEPTED")
        self.assertEqual(body["steps"][1]["time"], "")

    def test_someone_elses_or_a_pickup_order_is_not_found(self):
        self.assertEqual(self.get((404, {})).status_code, 404)
        self.assertEqual(self.get((200, {**ORDER, "fulfilment": "PICKUP"})).status_code, 404)


class RestaurantStepsTests(OwnerTestCase):
    def today(self, *orders):
        data = {"orders": [{**o, "customer_first_name": "Rana", "collection_version": 0, "can_undo": False}
                           for o in orders], "branches": [{"id": 7, "name": "Hamra"}], "count": len(orders)}
        with patch_service("my_shop", return_value=(200, APPROVED_SHOP)), \
                patch_service("shop_orders", return_value=(200, data)):
            return self.client.get(reverse("today-orders"))

    def test_each_step_offers_only_the_next_one(self):
        expected = {"REQUESTED": "Accept order", "ACCEPTED": "Start preparing",
                    "PREPARING": "Out for delivery</button>", "OUT_FOR_DELIVERY": "Delivered, cash received"}
        for step, button in expected.items():
            with self.subTest(step=step):
                self.assertContains(self.today(at(step)), button)

    def test_out_for_delivery_asks_for_the_courier(self):
        self.assertContains(self.today(at("PREPARING")), 'name="courier_name"')
        self.assertNotContains(self.today(at("ACCEPTED")), 'name="courier_name"')

    def test_the_restaurant_may_cancel_until_out_for_delivery(self):
        self.assertContains(self.today(at("PREPARING")), "Yes, cancel order")
        self.assertNotContains(self.today(at("OUT_FOR_DELIVERY")), "Yes, cancel order")

    def test_delivery_orders_have_no_pickup_code_entry_but_pickup_orders_do(self):
        link = f'?branch_id={ORDER["branch_id"]}">Enter pickup code</a>'
        self.assertNotContains(self.today(at("ACCEPTED")), link)
        response = self.today({**ORDER, "pick_up_by": "2999-01-01T00:00:00+00:00"})
        self.assertContains(response, link)
        self.assertContains(response, "Yes, cancel order")

    def post_step(self, data, answer=(200, {**at("ACCEPTED"), "delivery_step_label": "Accepted"})):
        with patch_service("shop_delivery_step", return_value=answer) as call:
            response = self.client.post(reverse("shop-delivery-step", args=[REF]), data)
        return response, call

    def test_a_step_is_sent_to_reservations(self):
        response, call = self.post_step({"step": "ACCEPTED", "courier_name": "ignored"})
        self.assertRedirects(response, reverse("today-orders"), fetch_redirect_response=False)
        self.assertEqual((str(call.call_args[0][1]), call.call_args[0][2]), (REF, {"step": "ACCEPTED"}))

    def test_out_for_delivery_sends_the_courier(self):
        _, call = self.post_step({"step": "OUT_FOR_DELIVERY", "courier_name": " Rami ",
                                  "courier_phone": "+961 3 123 456"})
        self.assertEqual(call.call_args[0][2], {"step": "OUT_FOR_DELIVERY", "courier_name": "Rami",
                                                "courier_phone": "+961 3 123 456"})

    def test_a_refusal_is_shown(self):
        response, _ = self.post_step({"step": "PREPARING"}, answer=(409, {
            "code": "steps_only_forward", "detail": "This order is accepted; the next step is preparing."}))
        messages = [str(m) for m in response.wsgi_request._messages]
        self.assertIn("This order is accepted; the next step is preparing.", messages)
