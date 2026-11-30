"""LP-81: ratings after pickup.

One test class per "Done when" line of the Jira card, plus its "Tests to
write": only Paid orders can be rated, a second rating is refused, and
restaurant accounts cannot rate.
"""

from datetime import timedelta

from django.db import IntegrityError, models, transaction
from django.utils import timezone

from .models import Actor, Order, Rating, Status
from .ratings import MAX_COMMENT_LENGTH, RATING_WINDOW
from .test_lp19_checkout import CUSTOMER_ID
from .test_lp78_my_orders import OTHER_CUSTOMER, MyOrdersApiTestCase, detail_url, make_order

SUMMARY = "/api/ratings/summary"
REVIEWS = "/api/ratings/reviews"
ADMIN_LIST = "/api/admin/ratings"
ADMIN_ID = 99
SHOP_ID = 3  # make_order places orders at shop 3


def paid(customer=CUSTOMER_ID, **kwargs):
    return make_order(customer=customer, status=Status.COLLECTED, actor=Actor.SHOP, **kwargs)


def rating_url(order):
    return detail_url(order) + "/rating"


def rated(stars=5, comment="", customer=CUSTOMER_ID, shop_id=SHOP_ID, first_name="Maya"):
    """A Paid order with a rating, straight in the database."""
    order = paid(customer=customer)
    Order.objects.filter(pk=order.pk).update(shop_id=shop_id, customer_first_name=first_name)
    return Rating.objects.create(order=Order.objects.get(pk=order.pk), customer_user_id=customer,
                                 shop_id=shop_id, stars=stars, comment=comment)


class RatingApiTestCase(MyOrdersApiTestCase):
    def rate(self, order, stars=4, comment="Lovely donuts", client=None, **extra):
        body = {"stars": stars, **({"comment": comment} if comment is not None else {}), **extra}
        return (client or self.client).post(rating_url(order), body, format="json")

    def admin(self):
        return self.as_user(ADMIN_ID, "ADMIN")


class GivingARatingTests(RatingApiTestCase):
    """Done when: after a Paid order, the customer can give 1 to 5 stars and an
    optional short comment, once, within 7 days."""

    def test_a_paid_order_can_be_rated_with_stars_and_a_comment(self):
        order = paid()

        response = self.rate(order, 4, "Lovely donuts")

        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual((response.json()["stars"], response.json()["comment"]), (4, "Lovely donuts"))
        rating = Rating.objects.get()
        self.assertEqual((rating.order_id, rating.customer_user_id, rating.shop_id, rating.stars),
                         (order.pk, CUSTOMER_ID, SHOP_ID, 4))

    def test_the_comment_is_optional_and_trimmed(self):
        self.assertEqual(self.rate(paid(), 5, None).status_code, 201)
        self.assertEqual(self.rate(paid(), 3, "  Fine.  ").status_code, 201)

        self.assertEqual(sorted(Rating.objects.values_list("comment", flat=True)), ["", "Fine."])

    def test_every_star_count_from_one_to_five_works(self):
        for stars in range(1, 6):
            with self.subTest(stars=stars):
                self.assertEqual(self.rate(paid(), stars).status_code, 201)

    def test_anything_else_is_refused_and_nothing_is_saved(self):
        order = paid()
        for stars in (0, 6, -1, "5", 4.5, True, None):
            with self.subTest(stars=stars):
                response = self.rate(order, stars)
                self.assertEqual((response.status_code, response.json()["code"]), (400, "invalid_stars"))
        self.assertEqual(Rating.objects.count(), 0)

    def test_a_comment_that_is_too_long_or_not_text_is_refused(self):
        order = paid()
        self.assertEqual(self.rate(order, 4, "x" * (MAX_COMMENT_LENGTH + 1)).json()["code"], "comment_too_long")
        self.assertEqual(self.rate(order, 4, ["a"]).json()["code"], "invalid_comment")
        self.assertEqual(self.rate(order, 4, "x" * MAX_COMMENT_LENGTH).status_code, 201)

    def test_the_order_says_it_can_be_rated_until_7_days_after_paying(self):
        order = paid()

        data = self.client.get(detail_url(order)).json()

        self.assertTrue(data["can_rate"])
        self.assertIsNone(data["rating"])
        self.assertAlmostEqual(timezone.datetime.fromisoformat(data["rate_until"]).timestamp(),
                               (order.collected_at + RATING_WINDOW).timestamp(), delta=1)

    def test_a_rated_order_shows_the_rating_and_cannot_be_rated_again(self):
        order = paid()
        self.rate(order, 2, "Cold")

        data = self.client.get(detail_url(order)).json()

        self.assertFalse(data["can_rate"])
        self.assertEqual((data["rating"]["stars"], data["rating"]["comment"]), (2, "Cold"))

    def test_the_list_carries_the_same_information(self):
        order = paid()
        self.rate(order, 5)

        listed = self.client.get("/api/reservations").json()["orders"][0]

        self.assertEqual((listed["rating"]["stars"], listed["can_rate"]), (5, False))

    def test_the_seven_days_run_from_the_moment_of_payment(self):
        for age, allowed in ((timedelta(days=6, hours=23, minutes=59), True),
                             (RATING_WINDOW + timedelta(seconds=1), False),
                             (timedelta(days=9), False)):
            with self.subTest(age=age):
                Rating.objects.all().delete()
                order = paid()
                Order.objects.filter(pk=order.pk).update(collected_at=timezone.now() - age)

                response = self.rate(order)

                if allowed:
                    self.assertEqual(response.status_code, 201, response.content)
                else:
                    self.assertEqual((response.status_code, response.json()["code"]), (409, "rating_closed"))

    def test_after_7_days_the_order_no_longer_offers_a_rating(self):
        order = paid()
        Order.objects.filter(pk=order.pk).update(collected_at=timezone.now() - timedelta(days=8))

        self.assertFalse(self.client.get(detail_url(order)).json()["can_rate"])


class OnlyPaidOrdersTests(RatingApiTestCase):
    """Tests to write: only Paid orders can be rated."""

    def test_reserved_cancelled_and_expired_orders_cannot_be_rated(self):
        orders = (
            make_order(),
            make_order(status=Status.CANCELLED, actor=Actor.CUSTOMER),
            make_order(status=Status.EXPIRED, actor=Actor.SYSTEM),
        )
        for order in orders:
            with self.subTest(status=order.status):
                response = self.rate(order)
                self.assertEqual((response.status_code, response.json()["code"]), (409, "not_paid"))
        self.assertEqual(Rating.objects.count(), 0)

    def test_those_orders_do_not_offer_a_rating(self):
        order = make_order()

        data = self.client.get(detail_url(order)).json()

        self.assertEqual((data["can_rate"], data["rate_until"], data["rating"]), (False, None, None))

    def test_only_the_orders_own_customer_can_rate_it(self):
        order = paid(customer=OTHER_CUSTOMER)

        response = self.rate(order)

        self.assertEqual((response.status_code, response.json()["code"]), (404, "not_found"))
        self.assertEqual(Rating.objects.count(), 0)

    def test_an_unknown_order_is_not_found(self):
        response = self.client.post("/api/reservations/00000000-0000-4000-8000-000000000000/rating",
                                    {"stars": 4}, format="json")

        self.assertEqual(response.status_code, 404)


class OneRatingPerOrderTests(RatingApiTestCase):
    """Tests to write: a second rating is refused."""

    def test_a_second_rating_is_refused_and_the_first_stays(self):
        order = paid()
        self.rate(order, 5, "Great")

        response = self.rate(order, 1, "Changed my mind")

        self.assertEqual((response.status_code, response.json()["code"]), (409, "already_rated"))
        rating = Rating.objects.get()
        self.assertEqual((rating.stars, rating.comment), (5, "Great"))

    def test_the_database_itself_allows_one_rating_per_order(self):
        rating = rated()

        with self.assertRaises(IntegrityError), transaction.atomic():
            Rating.objects.create(order=rating.order, customer_user_id=CUSTOMER_ID, shop_id=SHOP_ID, stars=1)

    def test_the_database_itself_allows_only_one_to_five_stars(self):
        order = paid()

        for stars in (0, 6):
            with self.subTest(stars=stars), self.assertRaises(IntegrityError), transaction.atomic():
                Rating.objects.create(order=order, customer_user_id=CUSTOMER_ID, shop_id=SHOP_ID, stars=stars)


class RestaurantsCannotRateTests(RatingApiTestCase):
    """Tests to write: restaurant accounts cannot rate."""

    def test_restaurant_accounts_and_the_admin_are_refused(self):
        order = paid()
        for role in ("SHOP_OPERATOR", "ADMIN"):
            with self.subTest(role=role):
                response = self.rate(order, client=self.as_user(7, role))
                self.assertEqual(response.status_code, 403)
        self.assertEqual(Rating.objects.count(), 0)

    def test_nobody_without_a_token_can_rate(self):
        from rest_framework.test import APIClient

        response = self.rate(paid(), client=APIClient())

        self.assertEqual(response.status_code, 401)


class AverageAndCountTests(RatingApiTestCase):
    """Done when: the average and count are available per restaurant, or "New"
    when it has none (average null, count 0). Public: no token."""

    def summary(self, *shop_ids, client=None):
        from rest_framework.test import APIClient

        return (client or APIClient()).get(SUMMARY, {"shop_ids": ",".join(str(s) for s in shop_ids)})

    def test_the_average_has_one_decimal_and_the_count_is_given(self):
        for stars in (5, 4, 4):
            rated(stars, customer=CUSTOMER_ID)

        response = self.summary(SHOP_ID)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"summaries": {str(SHOP_ID): {"average": 4.3, "count": 3}}})

    def test_halves_round_up(self):
        for stars in (5, 4, 4, 4):  # 17 / 4 = 4.25
            rated(stars)

        self.assertEqual(self.summary(SHOP_ID).json()["summaries"][str(SHOP_ID)]["average"], 4.3)

    def test_a_restaurant_without_ratings_has_no_average_and_a_count_of_zero(self):
        self.assertEqual(self.summary(SHOP_ID).json(), {"summaries": {str(SHOP_ID): {"average": None, "count": 0}}})

    def test_several_restaurants_in_one_call(self):
        rated(5, shop_id=1)
        rated(2, shop_id=2)
        rated(3, shop_id=2)

        data = self.summary(1, 2, 9).json()["summaries"]

        self.assertEqual(data, {"1": {"average": 5.0, "count": 1}, "2": {"average": 2.5, "count": 2},
                                "9": {"average": None, "count": 0}})

    def test_a_payment_that_was_undone_takes_its_rating_out_of_the_numbers(self):
        rating = rated(1)
        rated(5)
        # Past change_status on purpose: the order is simply not Paid any more.
        models.QuerySet.update(Order.objects.filter(pk=rating.order_id), status=Status.CONFIRMED, collected_at=None)

        self.assertEqual(self.summary(SHOP_ID).json()["summaries"][str(SHOP_ID)], {"average": 5.0, "count": 1})

    def test_bad_shop_lists_are_refused(self):
        from rest_framework.test import APIClient

        for query in ({}, {"shop_ids": ""}, {"shop_ids": "x"}, {"shop_ids": "1,,x"}, {"shop_ids": "0"},
                      {"shop_ids": ",".join(str(n) for n in range(1, 202))}):
            with self.subTest(query=query):
                self.assertEqual(APIClient().get(SUMMARY, query).status_code, 400)


class HidingACommentTests(RatingApiTestCase):
    """Done when: the admin can hide an abusive comment."""

    def reviews(self, shop_id=SHOP_ID):
        from rest_framework.test import APIClient

        return APIClient().get(REVIEWS, {"shop_id": shop_id}).json()["reviews"]

    def test_the_public_sees_comments_newest_first_with_the_first_name(self):
        older = rated(5, "Great", first_name="Maya")
        Rating.objects.filter(pk=older.pk).update(created_at=timezone.now() - timedelta(hours=2))
        rated(3, "Okay", first_name="Omar")

        reviews = self.reviews()

        self.assertEqual([(r["first_name"], r["stars"], r["comment"]) for r in reviews],
                         [("Omar", 3, "Okay"), ("Maya", 5, "Great")])

    def test_ratings_without_a_comment_are_not_listed(self):
        rated(5, "")

        self.assertEqual(self.reviews(), [])

    def test_the_admin_hides_a_comment_and_it_disappears_for_everyone_else(self):
        rating = rated(1, "Abusive words")

        response = self.admin().post(f"/api/admin/ratings/{rating.ref}/hide")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(response.json()["hidden"])
        self.assertEqual(self.reviews(), [])
        saved = Rating.objects.get()
        self.assertEqual((saved.comment, saved.comment_hidden_by_user_id), ("Abusive words", ADMIN_ID))
        self.assertIsNotNone(saved.comment_hidden_at)

    def test_the_stars_of_a_hidden_comment_still_count(self):
        rating = rated(1, "Abusive words")
        rated(5)
        self.admin().post(f"/api/admin/ratings/{rating.ref}/hide")

        from rest_framework.test import APIClient

        summary = APIClient().get(SUMMARY, {"shop_ids": str(SHOP_ID)}).json()["summaries"][str(SHOP_ID)]

        self.assertEqual(summary, {"average": 3.0, "count": 2})

    def test_the_customer_still_sees_their_own_comment(self):
        order = paid()
        self.rate(order, 1, "Abusive words")
        self.admin().post(f"/api/admin/ratings/{Rating.objects.get().ref}/hide")

        self.assertEqual(self.client.get(detail_url(order)).json()["rating"]["comment"], "Abusive words")

    def test_hiding_twice_is_harmless_and_it_can_be_shown_again(self):
        rating = rated(1, "Rude")
        admin = self.admin()
        admin.post(f"/api/admin/ratings/{rating.ref}/hide")
        self.assertEqual(admin.post(f"/api/admin/ratings/{rating.ref}/hide").status_code, 200)

        response = admin.post(f"/api/admin/ratings/{rating.ref}/unhide")

        self.assertFalse(response.json()["hidden"])
        self.assertEqual(len(self.reviews()), 1)
        self.assertIsNone(Rating.objects.get().comment_hidden_at)

    def test_the_admin_list_shows_hidden_comments_too(self):
        shown = rated(5, "Lovely")
        hidden = rated(1, "Rude")
        self.admin().post(f"/api/admin/ratings/{hidden.ref}/hide")

        listed = self.admin().get(ADMIN_LIST).json()["ratings"]

        self.assertEqual({r["ref"]: r["hidden"] for r in listed}, {str(shown.ref): False, str(hidden.ref): True})
        self.assertEqual(listed[0]["shop_id"], SHOP_ID)

    def test_only_the_admin_may_hide_or_list(self):
        rating = rated(1, "Rude")
        for role in ("CUSTOMER", "SHOP_OPERATOR"):
            with self.subTest(role=role):
                client = self.as_user(7, role)
                self.assertEqual(client.post(f"/api/admin/ratings/{rating.ref}/hide").status_code, 403)
                self.assertEqual(client.get(ADMIN_LIST).status_code, 403)
        self.assertIsNone(Rating.objects.get().comment_hidden_at)

    def test_a_rating_without_a_comment_has_nothing_to_hide(self):
        rating = rated(4, "")

        response = self.admin().post(f"/api/admin/ratings/{rating.ref}/hide")

        self.assertEqual((response.status_code, response.json()["code"]), (409, "no_comment"))

    def test_an_unknown_rating_is_not_found(self):
        self.assertEqual(self.admin().post("/api/admin/ratings/00000000-0000-4000-8000-000000000000/hide").status_code,
                         404)
