"""LP-81: ratings after pickup.

Ratings live in Reservations (faked here). This site shows "★ 4.3 (27)" or
"New" on the restaurant page and the offer cards, filters the home page to
"4★ and up", lets a customer rate a Paid order, and lets the admin hide a
comment. One test class per "Done when" line of the Jira card.
"""

import uuid
from unittest import mock
from urllib.error import URLError

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from .rating_views import RATE_FAILED, RATE_UNSURE, THANKS, UNSURE
from .services import ServiceUnavailable
from .test_accounts import TOKENS, patch_service
from .test_lp39_restaurant_page import ITEM, SHOP
from .test_lp56_login_signup import CUSTOMER, OPERATOR
from .test_lp57_console import ADMIN, ConsoleTestCase
from .test_lp69_home_search import ALL, HAMRA_CROISSANTS, titles
from .test_accounts import WebAuthTestCase
from .test_lp78_my_orders import PAID, OrderPagesTestCase, make_order
from .test_shop_profile import COMPLETE_SHOP


def summaries(**shops):
    """{"summaries": {"1": ...}}: shops given as shop_1=(average, count)."""
    return 200, {"summaries": {name.split("_")[1]: {"average": average, "count": count}
                               for name, (average, count) in shops.items()}}


HOME = reverse("home")
BROWSE = reverse("browse-offers")


class OfferCardRatingTests(TestCase):
    """Done when: the average and count show on the offer cards ("★ 4.3 (27)"),
    or "New" if none."""

    def browse(self, answer, url=BROWSE, **params):
        with patch_service("browse_listings", return_value=(200, ALL)), \
                patch_service("rating_summaries", **answer) as api:
            return self.client.get(url, params), api

    def test_cards_show_the_average_and_count_or_new(self):
        response, api = self.browse({"return_value": summaries(shop_1=(4.3, 27), shop_2=(None, 0))})

        self.assertContains(response, "★ 4.3 (27)")
        self.assertContains(response, ">New<", html=False)
        api.assert_called_once_with([1, 2, 3])  # one call for every restaurant on the page

    def test_the_home_page_shows_them_too(self):
        with mock.patch("frontend.views.urlopen", side_effect=URLError("down")):
            response, _ = self.browse({"return_value": summaries(shop_1=(4.3, 27))}, url=HOME)

        self.assertContains(response, "★ 4.3 (27)")

    def test_a_cards_rating_is_its_own_restaurants(self):
        response, _ = self.browse({"return_value": summaries(shop_1=(4.3, 27), shop_2=(2.0, 3), shop_3=(None, 0))})

        by_title = {item["title"]: item["shop"]["rating"]["text"] for item in response.context["offers"]}
        self.assertEqual(by_title, {"Butter Croissants": "★ 4.3 (27)", "Pizza Slices": "★ 2.0 (3)",
                                    "Evening LastBag": "New", "Mana'eesh": "★ 4.3 (27)"})

    def test_ratings_being_unavailable_never_breaks_the_page(self):
        for answer in ({"side_effect": ServiceUnavailable("reservations")}, {"return_value": (500, {})},
                       {"return_value": (200, {"summaries": "x"})},
                       {"return_value": (200, {"summaries": {"1": {"average": "high", "count": 2}}})}):
            with self.subTest(answer=answer):
                response, _ = self.browse(answer)
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "rating-badge")
                self.assertEqual(len(titles(response)), 4)


class FourStarFilterTests(TestCase):
    """Done when: customers can filter for 4★ and up."""

    def search(self, **params):
        answer = summaries(shop_1=(4.3, 27), shop_2=(3.9, 10), shop_3=(None, 0))
        with patch_service("browse_listings", return_value=(200, ALL)), \
                patch_service("rating_summaries", return_value=answer):
            return self.client.get(BROWSE, params)

    def test_the_home_page_offers_the_filter(self):
        response = self.search()

        self.assertContains(response, 'name="rating"')
        self.assertContains(response, "4 and up")

    def test_four_stars_and_up_hides_lower_rated_and_new_restaurants(self):
        response = self.search(rating="4")

        self.assertEqual(titles(response), ["Butter Croissants", "Mana'eesh"])
        self.assertContains(response, "rated ★ 4 and up")

    def test_exactly_four_stars_counts(self):
        with patch_service("browse_listings", return_value=(200, [HAMRA_CROISSANTS])), \
                patch_service("rating_summaries", return_value=summaries(shop_1=(4.0, 2))):
            response = self.client.get(BROWSE, {"rating": "4"})

        self.assertEqual(titles(response), ["Butter Croissants"])

    def test_it_works_together_with_the_other_filters(self):
        response = self.search(rating="4", place="region:Beirut", type="Bakery")

        self.assertEqual(titles(response), ["Butter Croissants", "Mana'eesh"])
        self.assertEqual(titles(self.search(rating="4", place="Hamra")), ["Butter Croissants"])
        self.assertEqual(titles(self.search(rating="4", place="Achrafieh")), [])

    def test_without_the_filter_everything_is_shown(self):
        self.assertEqual(len(titles(self.search())), 4)
        self.assertEqual(len(titles(self.search(rating=""))), 4)

    def test_an_unknown_rating_choice_is_ignored(self):
        self.assertEqual(len(titles(self.search(rating="9"))), 4)

    def test_the_home_page_filters_too(self):
        with mock.patch("frontend.views.urlopen", side_effect=URLError("down")), \
                patch_service("browse_listings", return_value=(200, ALL)), \
                patch_service("rating_summaries", return_value=summaries(shop_1=(4.3, 27), shop_2=(3.9, 10))):
            response = self.client.get(HOME, {"rating": "4"})

        self.assertEqual(titles(response), ["Butter Croissants", "Mana'eesh"])


REVIEWS = (200, {"reviews": [
    {"ref": str(uuid.uuid4()), "stars": 4, "comment": "Fresh and cheap", "first_name": "Maya",
     "created_at": "2026-11-19T17:00:00+00:00"},
    {"ref": str(uuid.uuid4()), "stars": 5, "comment": "  ", "first_name": "Omar",
     "created_at": "2026-11-18T17:00:00+00:00"},
]})


class RestaurantPageRatingTests(TestCase):
    """Done when: the average and count show on the restaurant page."""

    url = reverse("restaurant-detail", args=[3])

    def get(self, summary=summaries(shop_3=(4.3, 27)), reviews=REVIEWS):
        with patch_service("restaurant_page", return_value=(200, {"shop": SHOP, "offers": [ITEM]})), \
                patch_service("rating_summaries", **(summary if isinstance(summary, dict) else {"return_value": summary})) as asked, \
                patch_service("shop_reviews", **(reviews if isinstance(reviews, dict) else {"return_value": reviews})):
            return self.client.get(self.url), asked

    def test_shows_the_average_and_count(self):
        response, asked = self.get()

        self.assertContains(response, "★ 4.3 (27)")
        asked.assert_called_once_with([3])

    def test_a_restaurant_without_ratings_is_new(self):
        response, _ = self.get(summaries(shop_3=(None, 0)))

        self.assertContains(response, ">New<", html=False)

    def test_shows_what_customers_wrote_and_skips_empty_comments(self):
        response, _ = self.get()

        self.assertContains(response, "What customers say")
        self.assertContains(response, "Fresh and cheap")
        self.assertContains(response, "Maya")
        self.assertContains(response, "4 out of 5 stars")
        self.assertNotContains(response, "Omar")

    def test_no_reviews_means_no_reviews_section(self):
        response, _ = self.get(reviews=(200, {"reviews": []}))

        self.assertNotContains(response, "What customers say")

    def test_comments_are_escaped(self):
        bad = (200, {"reviews": [{"ref": "x", "stars": 1, "comment": "<script>alert(1)</script>", "first_name": "A",
                                  "created_at": "2026-11-19T17:00:00+00:00"}]})
        response, _ = self.get(reviews=bad)

        self.assertNotContains(response, "<script>alert(1)</script>")
        self.assertContains(response, "&lt;script&gt;")

    def test_the_page_opens_without_ratings_when_reservations_is_down(self):
        response, _ = self.get(summary={"side_effect": ServiceUnavailable("reservations")},
                               reviews={"side_effect": ServiceUnavailable("reservations")})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Cedar Bakery")
        self.assertNotContains(response, "rating-badge")
        self.assertNotContains(response, "What customers say")


def rated_order(**changes):
    return {**PAID, "reservation_ref": str(uuid.uuid4()), "can_rate": False, "rate_until": None, "rating": None,
            **changes}


class RatingFormTests(OrderPagesTestCase):
    """Done when: after a Paid order, the customer can give 1-5 stars and an
    optional short comment, once, within 7 days."""

    def test_a_paid_order_that_can_be_rated_shows_the_form(self):
        order = rated_order(can_rate=True, rate_until="2026-11-26T17:00:00+00:00")

        response, _ = self.order_page(order)

        self.assertContains(response, reverse("order-rate", args=[order["reservation_ref"]]))
        for n in range(1, 6):
            self.assertContains(response, f'name="stars" value="{n}"')
        self.assertContains(response, 'name="comment"')
        self.assertContains(response, 'maxlength="300"')
        # 17:00 UTC is 19:00 in Beirut.
        self.assertContains(response, "once, until Thu 26 Nov, 19:00")

    def test_a_rated_order_shows_the_rating_and_no_form(self):
        order = rated_order(rating={"ref": "x", "stars": 4, "comment": "Lovely", "created_at": "2026-11-19T17:00:00Z"})

        response, _ = self.order_page(order)

        self.assertContains(response, "Your rating")
        self.assertContains(response, "★★★★☆")
        self.assertContains(response, "Lovely")
        self.assertNotContains(response, 'name="stars"')

    def test_after_seven_days_the_order_says_ratings_are_closed(self):
        response, _ = self.order_page(rated_order())

        self.assertContains(response, "Ratings close 7 days after an order is paid.")
        self.assertNotContains(response, 'name="stars"')

    def test_only_paid_orders_show_anything(self):
        for order in (make_order(), make_order("CANCELLED", "Cancelled", cancelled_by="Customer"),
                      make_order("EXPIRED", "Expired")):
            with self.subTest(status=order["status"]):
                response, _ = self.order_page({**order, "can_rate": False, "rating": None})
                self.assertNotContains(response, 'name="stars"')
                self.assertNotContains(response, "Ratings close")
                self.assertNotContains(response, "Your rating")

    def test_an_older_reservations_answer_without_rating_information_still_works(self):
        response, _ = self.order_page(PAID)

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="stars"')
        self.assertNotContains(response, "Ratings close")


class SendingARatingTests(OrderPagesTestCase):
    def rate(self, data, ref=None, **answer):
        ref = ref or uuid.uuid4()
        # A fresh session each time: messages the redirect never showed would pile up between subtests.
        self.client = self.client_class()
        self.sign_in_as(CUSTOMER)
        with patch_service("rate_order", **(answer or {"return_value": (201, {"stars": 4})})) as api:
            response = self.client.post(reverse("order-rate", args=[ref]), data)
        return response, api, ref

    def messages(self, response):
        return [m.message for m in get_messages(response.wsgi_request)]

    def test_the_stars_and_comment_go_to_reservations_with_the_customers_token(self):
        response, api, ref = self.rate({"stars": "4", "comment": "  Lovely donuts  "})

        api.assert_called_once_with(TOKENS["access"], ref, 4, "Lovely donuts")
        self.assertRedirects(response, reverse("order-detail", args=[ref]), fetch_redirect_response=False)
        self.assertEqual(self.messages(response), [THANKS])

    def test_the_comment_is_optional(self):
        _, api, ref = self.rate({"stars": "5"})

        api.assert_called_once_with(TOKENS["access"], ref, 5, "")

    def test_bad_input_is_refused_before_anything_is_sent(self):
        for data in ({}, {"stars": ""}, {"stars": "0"}, {"stars": "6"}, {"stars": "x"},
                     {"stars": "4", "comment": "x" * 301}):
            with self.subTest(data=data):
                response, api, ref = self.rate(data)
                api.assert_not_called()
                self.assertEqual(response.status_code, 302)
                self.assertEqual(len(self.messages(response)), 1)

    def test_reservations_refusals_are_shown_as_they_are(self):
        for status, detail in ((409, "You already rated this order."), (409, "Only paid orders can be rated."),
                               (409, "Ratings close 7 days after the order was paid."), (404, "No such order.")):
            with self.subTest(detail=detail):
                response, _, _ = self.rate({"stars": "4"}, return_value=(status, {"detail": detail}))
                self.assertEqual(self.messages(response), [detail])

    def test_an_unexpected_answer_says_it_was_not_saved(self):
        response, _, _ = self.rate({"stars": "4"}, return_value=(500, {}))

        self.assertEqual(self.messages(response), [RATE_FAILED])

    def test_an_unknown_outcome_says_so(self):
        response, _, _ = self.rate({"stars": "4"}, side_effect=ServiceUnavailable("reservations"))

        self.assertEqual(self.messages(response), [RATE_UNSURE])

    def test_it_only_accepts_posts(self):
        self.assertEqual(self.client.get(reverse("order-rate", args=[uuid.uuid4()])).status_code, 405)


class OnlyCustomersRateTests(OrderPagesTestCase):
    """Tests to write: restaurant accounts cannot rate."""

    def post_as(self, account):
        if account is None:
            self.client = self.client_class()
        else:
            self.sign_in_as(account)
        with patch_service("rate_order", side_effect=AssertionError("must not be called")) as api:
            response = self.client.post(reverse("order-rate", args=[uuid.uuid4()]), {"stars": "5"})
        api.assert_not_called()
        return response

    def test_restaurants_the_admin_and_visitors_are_turned_away(self):
        for account in (OPERATOR, ADMIN, None):
            with self.subTest(account=account and account["role"]):
                self.assertEqual(self.post_as(account).status_code, 302)


class AdminRatingsConsoleTests(ConsoleTestCase):
    """Done when: the admin can hide an abusive comment."""

    REF = str(uuid.uuid4())
    HIDDEN_REF = str(uuid.uuid4())
    LIST = (200, {"ratings": [
        {"ref": REF, "stars": 1, "comment": "Abusive words", "first_name": "Maya", "customer_user_id": 501,
         "shop_id": 3, "shop_name": "Cedar Bakery", "hidden": False, "created_at": "2026-11-19T17:00:00+00:00"},
        {"ref": HIDDEN_REF, "stars": 2, "comment": "Rude", "first_name": "Omar", "customer_user_id": 502,
         "shop_id": 3, "shop_name": "Cedar Bakery", "hidden": True, "created_at": "2026-11-18T17:00:00+00:00"},
    ]})

    def setUp(self):
        self.sign_in_as(ADMIN)

    def test_lists_every_comment_with_hide_or_show_again(self):
        with patch_service("admin_ratings", return_value=self.LIST) as api:
            response = self.client.get(reverse("console-ratings"))

        api.assert_called_once_with(TOKENS["access"])
        for text in ("Abusive words", "Rude", "Cedar Bakery", "account #501", "Hidden", "Hide comment",
                     "Show again", reverse("console-hide-rating", args=[self.REF]),
                     reverse("console-show-rating", args=[self.HIDDEN_REF])):
            self.assertContains(response, text)

    def test_the_console_bar_links_to_it(self):
        with patch_service("admin_ratings", return_value=self.LIST):
            response = self.client.get(reverse("console-ratings"))

        self.assertContains(response, f'href="{reverse("console-ratings")}" aria-current="page"')

    def test_an_empty_list_and_a_service_problem(self):
        with patch_service("admin_ratings", return_value=(200, {"ratings": []})):
            self.assertContains(self.client.get(reverse("console-ratings")), "No customer has left a comment yet.")
        for answer in ({"side_effect": ServiceUnavailable("reservations")}, {"return_value": (500, {})}):
            with self.subTest(answer=answer), patch_service("admin_ratings", **answer):
                self.assertContains(self.client.get(reverse("console-ratings")), "can't load the ratings")

    def test_hiding_a_comment_asks_reservations_and_says_the_stars_still_count(self):
        with patch_service("admin_hide_rating", return_value=(200, {})) as api:
            response = self.client.post(reverse("console-hide-rating", args=[self.REF]))

        api.assert_called_once()
        self.assertEqual(api.call_args.args[0], TOKENS["access"])
        self.assertEqual(str(api.call_args.args[1]), self.REF)
        self.assertRedirects(response, reverse("console-ratings"), fetch_redirect_response=False)
        self.assertEqual([m.message for m in get_messages(response.wsgi_request)],
                         ["The comment is hidden. The stars still count."])

    def test_a_hidden_comment_can_be_shown_again(self):
        with patch_service("admin_unhide_rating", return_value=(200, {})) as api:
            response = self.client.post(reverse("console-show-rating", args=[self.HIDDEN_REF]))

        api.assert_called_once()
        self.assertEqual([m.message for m in get_messages(response.wsgi_request)], ["The comment is shown again."])

    def test_unknown_ratings_and_service_problems(self):
        with patch_service("admin_hide_rating", return_value=(404, {})):
            self.assertEqual(self.client.post(reverse("console-hide-rating", args=[self.REF])).status_code, 404)
        with patch_service("admin_hide_rating", side_effect=ServiceUnavailable("reservations")):
            response = self.client.post(reverse("console-hide-rating", args=[self.REF]))
        self.assertEqual([m.message for m in get_messages(response.wsgi_request)], [UNSURE])

    def test_hiding_needs_a_post(self):
        with patch_service("admin_hide_rating", side_effect=AssertionError("not called")):
            self.assertEqual(self.client.get(reverse("console-hide-rating", args=[self.REF])).status_code, 405)

    def test_only_the_admin_may_use_these_pages(self):
        for account in (CUSTOMER, OPERATOR):
            self.sign_in_as(account)
            for name, method in (("console-ratings", "get"), ("console-hide-rating", "post"),
                                 ("console-show-rating", "post")):
                args = [] if name == "console-ratings" else [self.REF]
                with self.subTest(role=account["role"], page=name), \
                        patch_service("admin_ratings", side_effect=AssertionError("no")), \
                        patch_service("admin_hide_rating", side_effect=AssertionError("no")), \
                        patch_service("admin_unhide_rating", side_effect=AssertionError("no")):
                    response = getattr(self.client, method)(reverse(name, args=args))
                self.assertEqual(response.status_code, 302)


class WorkspaceRatingTests(WebAuthTestCase):
    """The restaurant sees its own rating and comments in its workspace, not only on the public page."""

    def setUp(self):
        self.sign_in_session()

    def workspace(self, summary=summaries(shop_3=(4.3, 27)), reviews=REVIEWS, shop=COMPLETE_SHOP):
        with patch_service("my_shop", return_value=(200, shop)), patch_service("my_listings", return_value=(200, [])), \
                patch_service("rating_summaries", **(summary if isinstance(summary, dict) else {"return_value": summary})) as asked, \
                patch_service("shop_reviews", **(reviews if isinstance(reviews, dict) else {"return_value": reviews})):
            return self.client.get(reverse("workspace")), asked

    def test_the_workspace_shows_the_average_and_count_of_this_restaurant(self):
        response, asked = self.workspace()

        self.assertContains(response, "Your rating")
        self.assertContains(response, "★ 4.3 (27)")
        asked.assert_called_once_with([COMPLETE_SHOP["id"]])

    def test_it_lists_what_customers_wrote(self):
        response, _ = self.workspace()

        self.assertContains(response, "What customers wrote (1)")
        self.assertContains(response, "Fresh and cheap")
        self.assertContains(response, "Maya")

    def test_a_restaurant_without_ratings_is_new_and_told_how_ratings_arrive(self):
        response, _ = self.workspace(summaries(shop_3=(None, 0)), reviews=(200, {"reviews": []}))

        self.assertContains(response, ">New<", html=False)
        self.assertContains(response, "Your first rating will show here.")
        self.assertNotContains(response, "What customers wrote")

    def test_the_workspace_opens_without_ratings_when_reservations_is_down(self):
        response, _ = self.workspace(summary={"side_effect": ServiceUnavailable("reservations")},
                                     reviews={"side_effect": ServiceUnavailable("reservations")})

        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Your rating")
