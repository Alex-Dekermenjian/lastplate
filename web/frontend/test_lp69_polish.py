"""LP-69 (card 19): customer pages polish.

- a clean home page (the food and the search, no developer table);
- search by restaurant name;
- "No offers match" with a Clear filters button, and sold-out offers last,
  marked "Sold out";
- the offers list refreshes itself every 10 seconds.
"""

from pathlib import Path
from unittest import mock
from urllib.error import URLError

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse

from .browse_search import filter_offers
from .browse_views import offer_for_display
from .test_accounts import patch_service
from .test_browse_offers import offer
from .test_lp56_login_signup import CUSTOMER
from .test_lp62_cart import CartTestCase

CEDAR = offer(id=1, title="Butter Croissants", category="Bakery",
              shop={"id": 1, "name": "Cedar Bakery", "area": "Hamra"})
SLICE = offer(id=2, title="Pizza Slices", category="Pizza",
              shop={"id": 2, "name": "Slice Corner", "area": "Achrafieh"})
ZAHLE = offer(id=3, title="Mezze Box", category="Lebanese",
              shop={"id": 3, "name": "Café Zahlé", "area": "Hamra"})
BRANCH = offer(id=4, title="Mana'eesh", category="Bakery",
               shop={"id": 1, "name": "Cedar Bakery", "area": "Hamra", "branch_count": 2},
               branch={"id": 9, "name": "Gemmayzeh", "area": "Gemmayzeh"})
GONE = offer(id=5, title="Gone Pie", free_quantity=0, category="Bakery",
             shop={"id": 5, "name": "Pie House", "area": "Hamra"})
GONE_TOO = offer(id=6, title="Gone Soup", free_quantity=0, category="Soup",
                 shop={"id": 6, "name": "Soup Spot", "area": "Hamra"})


def titles(response):
    return [item["title"] for item in response.context["offers"]]


class PageTestCase(CartTestCase):
    url = reverse("browse-offers")

    def get(self, data, **params):
        with patch_service("browse_listings", return_value=(200, data)):
            return self.client.get(self.url, params)


class SearchByNameTests(PageTestCase):
    ALL = [CEDAR, SLICE, ZAHLE, BRANCH]

    def test_the_search_bar_has_a_restaurant_name_box(self):
        response = self.get(self.ALL)

        self.assertContains(response, 'name="q"')
        self.assertContains(response, "Search a restaurant")

    def test_a_restaurant_is_found_by_part_of_its_name(self):
        response = self.get(self.ALL, q="cedar")

        self.assertEqual(titles(response), ["Butter Croissants", "Mana'eesh"])
        self.assertContains(response, "“cedar”")

    def test_capitals_accents_and_word_order_do_not_matter(self):
        self.assertEqual(titles(self.get(self.ALL, q="CORNER slice")), ["Pizza Slices"])
        self.assertEqual(titles(self.get(self.ALL, q="cafe zahle")), ["Mezze Box"])

    def test_a_branch_name_is_found_too(self):
        self.assertEqual(titles(self.get(self.ALL, q="gemmayzeh")), ["Mana'eesh"])

    def test_every_word_must_match(self):
        self.assertEqual(titles(self.get(self.ALL, q="cedar corner")), [])

    def test_the_offer_title_is_not_searched(self):
        # The box searches restaurants, so a dish name alone finds nothing.
        self.assertEqual(titles(self.get(self.ALL, q="pizza")), [])

    def test_the_name_combines_with_the_other_filters(self):
        response = self.get(self.ALL, q="cedar", place="Gemmayzeh")

        self.assertEqual(titles(response), ["Mana'eesh"])

    def test_the_home_page_and_the_search_tab_search_by_name_too(self):
        self.sign_in_as(CUSTOMER)  # the Search tab is for signed-in customers
        with mock.patch("frontend.views.urlopen", side_effect=URLError("down")), \
                patch_service("browse_listings", return_value=(200, self.ALL)):
            home = self.client.get(reverse("home"), {"q": "slice"})
            search = self.client.get(reverse("search"), {"q": "slice"})

        self.assertEqual(titles(home), ["Pizza Slices"])
        self.assertEqual(titles(search), ["Pizza Slices"])

    def test_the_name_filter_on_its_own(self):
        shown = [offer_for_display(item) for item in self.ALL]

        self.assertEqual(len(filter_offers(shown, {"q": "cedar"})), 2)
        self.assertEqual(len(filter_offers(shown, {"q": ""})), 4)


class EmptyStateTests(PageTestCase):

    def test_no_match_says_no_offers_match_with_a_clear_filters_button(self):
        response = self.get([CEDAR, SLICE], q="nothing like this")

        self.assertContains(response, "No offers match")
        self.assertContains(response, ">Clear filters</a>")
        self.assertContains(response, 'href="?"')

    def test_the_message_is_not_shown_when_something_matches(self):
        response = self.get([CEDAR, SLICE], q="cedar")

        self.assertNotContains(response, "No offers match")

    def test_no_message_without_a_search(self):
        response = self.get([CEDAR])

        self.assertNotContains(response, "No offers match")

    def test_with_no_offers_at_all_it_says_so_without_a_search(self):
        response = self.get([])

        self.assertContains(response, "There's no food available right now")
        self.assertNotContains(response, "No offers match")

    def test_the_search_tab_shows_it_too(self):
        self.sign_in_as(CUSTOMER)
        with patch_service("browse_listings", return_value=(200, [CEDAR])):
            response = self.client.get(reverse("search"), {"q": "zzz"})

        self.assertContains(response, "No offers match")
        self.assertContains(response, ">Clear filters</a>")


class SoldOutTests(PageTestCase):

    def test_sold_out_offers_are_at_the_bottom(self):
        response = self.get([GONE, CEDAR, GONE_TOO, SLICE])

        self.assertEqual(titles(response), ["Butter Croissants", "Pizza Slices", "Gone Pie", "Gone Soup"])

    def test_a_sold_out_offer_is_labelled_and_cannot_be_opened(self):
        response = self.get([CEDAR, GONE])

        self.assertContains(response, "Sold out", count=2)  # the badge and the disabled button
        self.assertContains(response, "offer-card--sold-out")
        self.assertContains(response, reverse("offer-detail", args=[CEDAR["id"]]))
        self.assertNotContains(response, reverse("offer-detail", args=[GONE["id"]]))

    def test_the_count_only_counts_offers_that_can_be_reserved(self):
        response = self.get([CEDAR, SLICE, GONE])

        self.assertContains(response, "2 offers available")

    def test_an_offer_with_units_left_is_not_marked_sold_out(self):
        response = self.get([CEDAR])

        self.assertNotContains(response, "Sold out")
        self.assertContains(response, "3 left")

    def test_when_everything_is_sold_out_it_says_so(self):
        response = self.get([GONE, GONE_TOO])

        self.assertContains(response, "Everything here is sold out")
        self.assertContains(response, "0 offers available")
        self.assertNotContains(response, "No offers match")

    def test_sold_out_offers_follow_the_search_too(self):
        response = self.get([GONE, CEDAR], q="pie")

        self.assertEqual(titles(response), ["Gone Pie"])
        self.assertContains(response, "0 offers")

    def test_a_missing_quantity_is_not_sold_out(self):
        self.assertFalse(offer_for_display(offer(free_quantity=None))["sold_out"])
        self.assertTrue(offer_for_display(offer(free_quantity=0))["sold_out"])


class CleanHomePageTests(CartTestCase):

    def home(self, data=None):
        with mock.patch("frontend.views.urlopen", side_effect=URLError("down")) as urlopen, \
                patch_service("browse_listings", return_value=(200, data or [CEDAR])):
            response = self.client.get(reverse("home"))
        return response, urlopen

    def test_the_home_page_is_the_food_and_the_search(self):
        response, _ = self.home()

        self.assertContains(response, "Food left near you")
        self.assertContains(response, "Butter Croissants")
        self.assertContains(response, 'role="search"')

    def test_the_developer_table_and_the_intro_text_are_gone(self):
        response, _ = self.home()

        self.assertNotContains(response, "Service status")
        self.assertNotContains(response, "Readiness")
        self.assertNotContains(response, "Save food, save money")
        self.assertNotContains(response, "How it works and all available food")

    def test_opening_the_home_page_does_not_call_the_services(self):
        _, urlopen = self.home()

        urlopen.assert_not_called()

    def test_the_status_table_moved_to_its_own_page(self):
        with mock.patch("frontend.views.urlopen", side_effect=URLError("down")):
            response = self.client.get(reverse("service-status"))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Service status")
        # One row per configured service (more get added over time).
        self.assertContains(response, "unreachable", count=len(settings.SERVICE_URLS))


class AutoRefreshTests(PageTestCase):

    def test_the_offers_block_is_marked_for_a_10_second_refresh(self):
        response = self.get([CEDAR])

        self.assertContains(response, 'data-offers-live data-refresh-seconds="10"')

    def test_every_page_with_offers_has_the_block_and_the_script(self):
        self.sign_in_as(CUSTOMER)  # the Search tab is for signed-in customers
        for url in (reverse("home"), reverse("browse-offers"), reverse("search")):
            with self.subTest(url), mock.patch("frontend.views.urlopen", side_effect=URLError("down")), \
                    patch_service("browse_listings", return_value=(200, [CEDAR])):
                response = self.client.get(url)
                self.assertContains(response, "data-offers-live")
                self.assertContains(response, "js/offers-refresh.js")

    def test_a_fresh_request_shows_the_new_stock(self):
        first = self.get([CEDAR])
        second = self.get([{**CEDAR, "free_quantity": 0}])

        self.assertContains(first, "3 left")
        self.assertContains(second, "Sold out")
        self.assertNotContains(second, "3 left")


class RefreshScriptTests(SimpleTestCase):

    def script(self):
        return (Path(settings.BASE_DIR) / "static" / "js" / "offers-refresh.js").read_text(encoding="utf-8")

    def test_it_refreshes_the_block_about_every_10_seconds(self):
        text = self.script()

        self.assertIn("data-offers-live", text)
        self.assertIn("setInterval(refresh, interval)", text)
        self.assertIn(": 10) * 1000", text)

    def test_it_pauses_while_the_tab_is_hidden(self):
        self.assertIn("document.hidden", self.script())
